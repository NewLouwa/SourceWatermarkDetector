"use strict";
// Source Watermark Detector - Stash UI plugin (review page).
//
// A top-bar page to drive the OCR watermark -> Studio/Performer workflow:
//   - Scan the library (runs as a native Stash Task, tracked in the Job Queue).
//   - Review each pending detection with sample thumbnails.
//   - Apply / reject / rename each detection, or apply them all.
// Nothing is written to Studio/Performer until you apply.
(function () {
  const api = window.PluginApi;
  if (!api) { console.error("[srcwm] PluginApi not available"); return; }
  const React = api.React;
  const e = React.createElement;
  const { Button, Badge, Spinner, Form } = api.libraries.Bootstrap;
  const { gql, useApolloClient } = api.libraries.Apollo;
  const { Icon } = api.components;
  const FA = api.libraries.FontAwesomeSolid;

  const PLUGIN_ID = "source_watermark_detector";
  const ROUTE = "/source-watermarks";
  const LOG = "[srcwm]";
  // Must match the task `name:` strings in source_watermark_detector.yml exactly.
  const TASK_SCAN = "Scan for source watermarks (dry-run)";
  const TASK_APPLY = "Apply detected sources";
  const NAV_ICON = FA.faStamp || FA.faIdBadge || FA.faCopyright || FA.faTag;

  // ---- GraphQL ----------------------------------------------------------- //
  const RUN_OP = gql`
    mutation SrcWm_RunOp($id: ID!, $args: Map!) {
      runPluginOperation(plugin_id: $id, args: $args)
    }`;
  const RUN_TASK = gql`
    mutation SrcWm_RunTask($id: ID!, $name: String!) {
      runPluginTask(plugin_id: $id, task_name: $name)
    }`;
  const STOP_JOB = gql`
    mutation SrcWm_StopJob($jobId: ID!) { stopJob(job_id: $jobId) }`;
  const JOB_QUEUE = gql`
    query SrcWm_JobQueue { jobQueue { id status description progress } }`;
  const CONFIGURATION = gql`
    query SrcWm_Config { configuration { plugins } }`;
  const CONFIGURE_PLUGIN = gql`
    mutation SrcWm_Configure($id: ID!, $input: Map!) {
      configurePlugin(plugin_id: $id, input: $input)
    }`;

  // Backend settings surfaced in the in-page panel (mirror Settings > Plugins).
  const CFG_FIELDS = [
    { k: "min_confidence", label: "Match confidence threshold", type: "number",
      min: 0, max: 1, step: 0.01, def: 0.72,
      help: "fuzzy ratio to accept an OCR'd word as a known source keyword" },
    { k: "detect_performers", label: "Detect performers", type: "bool", def: true,
      help: "resolve creator handles to Performers (local + configured stash-boxes)" },
    { k: "performer_confidence", label: "Performer match confidence", type: "number",
      min: 0, max: 1, step: 0.01, def: 0.85,
      help: "fuzzy ratio for handle-to-performer matching" },
    { k: "force_rescan", label: "Force rescan", type: "bool", def: false,
      help: "ignore 'Source Scan: Checked' and re-OCR everything without a Studio" },
    { k: "max_items_per_run", label: "Max items per scan run", type: "int",
      min: 0, def: 0, help: "0 = unlimited; cap for a first trial batch" },
  ];

  const HELP = [
    ["How it works", "OCR reads the bottom-right corner of every scene/image that has no " +
      "Studio, matches known sources (OnlyFans, ManyVids, Fansly, ...) and extracts the " +
      "creator handle. Nothing is written until you apply - detections are staged as tags."],
    ["Scan", "Runs as a Stash Task (also in Settings > Tasks), tracked in the Job Queue and " +
      "cancellable. Re-running only scans new files (already-scanned items carry a " +
      "'Source Scan: Checked' tag)."],
    ["Review & apply", "Each card is one detected Studio (or Performer). Apply assigns it - " +
      "Studios only to items that still have none, Performers are added, never replacing. " +
      "Reject drops the detection. Rename fixes a misread handle/name before applying."],
    ["Files are never modified", "Scanning only reads your media (in-memory crops + temporary " +
      "video frames that are deleted immediately). Only Stash's database is written."],
  ];

  const navigateTo = (p) => {
    if (api.utils && typeof api.utils.navigate === "function") api.utils.navigate(p);
    else window.location.assign(p);
  };
  const sThumb = (id) => e("a", { key: "s" + id, href: `/scenes/${id}`, target: "_blank", rel: "noreferrer" },
    e("img", { className: "swd-thumb", loading: "lazy", src: `/scene/${id}/screenshot`, alt: `Scene ${id}` }));
  const iThumb = (id) => e("a", { key: "i" + id, href: `/images/${id}`, target: "_blank", rel: "noreferrer" },
    e("img", { className: "swd-thumb", loading: "lazy", src: `/image/${id}/thumbnail`, alt: `Image ${id}` }));

  // ---- one detection card ------------------------------------------------ //
  const DetectionCard = ({ d, busy, onApply, onReject, onRename }) => {
    const [editing, setEditing] = React.useState(false);
    const [val, setVal] = React.useState(d.label);
    const total = d.scene_count + d.image_count;
    const thumbs = (d.scene_ids || []).map(sThumb).concat((d.image_ids || []).map(iThumb)).slice(0, 6);
    const isPerf = d.kind === "performer";
    return e("div", { className: "swd-card" + (isPerf ? " swd-card-perf" : "") },
      e("div", { className: "swd-card-head" },
        e(Badge, { variant: isPerf ? "info" : "primary", bg: isPerf ? "info" : "primary" },
          isPerf ? "Performer" : "Studio"),
        editing
          ? e(Form.Control, { size: "sm", className: "swd-edit", value: val, autoFocus: true,
              onChange: (ev) => setVal(ev.target.value),
              onKeyDown: (ev) => { if (ev.key === "Enter") { onRename(d.tag_id, val); setEditing(false); }
                                   if (ev.key === "Escape") { setVal(d.label); setEditing(false); } } })
          : e("span", { className: "swd-card-title", title: d.label }, d.label)),
      e("div", { className: "swd-card-count" },
        `${total} item${total === 1 ? "" : "s"}`,
        d.scene_count ? e("span", { className: "swd-sub" }, ` · ${d.scene_count} scene${d.scene_count === 1 ? "" : "s"}`) : null,
        d.image_count ? e("span", { className: "swd-sub" }, ` · ${d.image_count} image${d.image_count === 1 ? "" : "s"}`) : null),
      thumbs.length ? e("div", { className: "swd-thumbs" }, thumbs) : null,
      e("div", { className: "swd-card-actions" },
        e(Button, { size: "sm", variant: "success", disabled: busy,
          onClick: () => onApply(d) }, isPerf ? "Add performer" : "Set studio"),
        editing
          ? e(Button, { size: "sm", variant: "outline-primary",
              onClick: () => { onRename(d.tag_id, val); setEditing(false); } }, "Save")
          : e(Button, { size: "sm", variant: "outline-secondary",
              onClick: () => { setVal(d.label); setEditing(true); } }, "Rename"),
        e(Button, { size: "sm", variant: "outline-danger", disabled: busy,
          onClick: () => onReject(d) }, "Reject")));
  };

  // ---- main page --------------------------------------------------------- //
  const SourceWatermarkPage = () => {
    const client = useApolloClient();
    const [stats, setStats] = React.useState(null);
    const [pending, setPending] = React.useState([]);
    const [err, setErr] = React.useState(null);
    const [busy, setBusy] = React.useState(false);
    const [job, setJob] = React.useState(null);       // {id, progress} of a running scan
    const [jobId, setJobId] = React.useState(null);
    const [showHelp, setShowHelp] = React.useState(false);
    const [showSettings, setShowSettings] = React.useState(false);
    const [cfg, setCfg] = React.useState(null);       // saved plugin settings
    const [draft, setDraft] = React.useState({});
    const [cfgMsg, setCfgMsg] = React.useState(null);
    const [minItems, setMinItems] = React.useState(1); // hide detections below this
    const aliveRef = React.useRef(true);

    const runOp = React.useCallback(async (action, extra) => {
      const resp = await client.mutate({ mutation: RUN_OP,
        variables: { id: PLUGIN_ID, args: Object.assign({ action }, extra || {}) } });
      return resp && resp.data && resp.data.runPluginOperation;
    }, [client]);

    const reload = React.useCallback(async () => {
      try {
        const [s, p] = await Promise.all([runOp("stats"), runOp("pending")]);
        if (!aliveRef.current) return;
        setStats(s || null);
        setPending((p && p.pending) || []);
      } catch (ex) { if (aliveRef.current) setErr(ex.message || String(ex)); }
    }, [runOp]);

    const loadConfig = React.useCallback(async () => {
      try {
        const r = await client.query({ query: CONFIGURATION, fetchPolicy: "no-cache" });
        const all = r.data && r.data.configuration && r.data.configuration.plugins;
        if (aliveRef.current) setCfg((all && all[PLUGIN_ID]) || {});
      } catch (ex) { /* non-fatal */ }
    }, [client]);

    // Poll Stash's Job Queue: reflect a running scan's progress and reload
    // stats/detections when it finishes.
    React.useEffect(() => {
      aliveRef.current = true;
      let prevRunning = false;
      const poll = async () => {
        if (!aliveRef.current) return;
        try {
          const r = await client.query({ query: JOB_QUEUE, fetchPolicy: "no-cache" });
          const jobs = (r.data && r.data.jobQueue) || [];
          const j = jobs.find((x) => (x.description || "").includes(TASK_SCAN)
            && (x.status === "RUNNING" || x.status === "READY"));
          if (aliveRef.current) setJob(j ? { id: j.id, progress: j.progress || 0 } : null);
          if (j && j.id) setJobId(j.id);
          const running = !!j;
          if (prevRunning && !running) await reload();
          prevRunning = running;
        } catch (ex) { /* transient */ }
        if (aliveRef.current) setTimeout(poll, 3000);
      };
      reload(); loadConfig(); poll();
      return () => { aliveRef.current = false; };
    }, [client, reload, loadConfig]);

    const scan = async () => {
      setErr(null);
      try {
        const resp = await client.mutate({ mutation: RUN_TASK, variables: { id: PLUGIN_ID, name: TASK_SCAN } });
        const jid = resp && resp.data && resp.data.runPluginTask;
        setJobId(jid || null);
        setJob({ id: jid, progress: 0 });
      } catch (ex) { setErr(ex.message || String(ex)); }
    };
    const cancelScan = async () => {
      if (!window.confirm("Cancel the running scan? Files already scanned are kept (rerun resumes).")) return;
      try {
        let jid = jobId || (job && job.id);
        if (!jid) {
          const r = await client.query({ query: JOB_QUEUE, fetchPolicy: "no-cache" });
          const j = ((r.data && r.data.jobQueue) || []).find((x) =>
            x.status === "RUNNING" && (x.description || "").includes(TASK_SCAN));
          jid = j && j.id;
        }
        if (!jid) { setErr("No running scan job found - stop it from Stash's Job Queue."); return; }
        await client.mutate({ mutation: STOP_JOB, variables: { jobId: jid } });
        setJob(null);
      } catch (ex) { setErr(ex.message || String(ex)); }
    };

    const applyOne = async (d) => {
      setBusy(true); setErr(null);
      try { await runOp("apply_one", { tag_id: d.tag_id }); await reload(); }
      catch (ex) { setErr(ex.message || String(ex)); } finally { setBusy(false); }
    };
    const rejectOne = async (d) => {
      if (!window.confirm(`Reject "${d.label}"? The detection is discarded (nothing is assigned).`)) return;
      setBusy(true); setErr(null);
      try { await runOp("reject", { tag_id: d.tag_id }); await reload(); }
      catch (ex) { setErr(ex.message || String(ex)); } finally { setBusy(false); }
    };
    const renameOne = async (tagId, label) => {
      label = (label || "").trim();
      if (!label) return;
      setBusy(true); setErr(null);
      try { await runOp("rename", { tag_id: tagId, label }); await reload(); }
      catch (ex) { setErr(ex.message || String(ex)); } finally { setBusy(false); }
    };
    const applyAll = async () => {
      if (!pending.length) return;
      if (!window.confirm(
        `Apply all ${pending.length} pending detection(s)?\n` +
        "Studios are set on items that still have none; Performers are added. " +
        "Each detection tag is then removed.")) return;
      setBusy(true); setErr(null);
      try { await runOp("task_apply"); await reload(); }
      catch (ex) { setErr(ex.message || String(ex)); } finally { setBusy(false); }
    };
    const rejectBelow = async (n) => {
      if (!window.confirm(
        `Reject every detection with fewer than ${n} item(s)?\n` +
        "These are mostly OCR-noise (garbled 1-item handles). This discards the " +
        "detection tags; nothing is assigned and no media is touched.")) return;
      setBusy(true); setErr(null);
      try { await runOp("reject_below", { min_items: n }); await reload(); }
      catch (ex) { setErr(ex.message || String(ex)); } finally { setBusy(false); }
    };

    const cfgVal = (f) => f.k in draft ? draft[f.k]
      : (cfg && cfg[f.k] != null ? cfg[f.k] : f.def);
    const setField = (k, v) => { setDraft((d) => Object.assign({}, d, { [k]: v })); setCfgMsg(null); };
    const saveSettings = async () => {
      const input = {};
      for (const f of CFG_FIELDS) {
        if (!(f.k in draft)) continue;
        let v = draft[f.k];
        if (f.type === "number") { v = parseFloat(v); if (isNaN(v)) continue; }
        else if (f.type === "int") { v = parseInt(v, 10); if (isNaN(v)) continue; }
        if (f.min != null && typeof v === "number" && v < f.min) v = f.min;
        if (f.max != null && typeof v === "number" && v > f.max) v = f.max;
        input[f.k] = v;
      }
      if (!Object.keys(input).length) { setCfgMsg("Nothing to save"); return; }
      setErr(null);
      try {
        await client.mutate({ mutation: CONFIGURE_PLUGIN, variables: { id: PLUGIN_ID, input } });
        await loadConfig(); setDraft({}); setCfgMsg("Saved");
      } catch (ex) { setErr(ex.message || String(ex)); }
    };

    const running = !!job;
    const total = (d) => d.scene_count + d.image_count;
    const shown = pending.filter((d) => total(d) >= minItems);
    const belowCount = pending.length - shown.length;
    const sources = shown.filter((d) => d.kind === "source");
    const performers = shown.filter((d) => d.kind === "performer");
    const st = stats || {};
    const remaining = (st.unscanned_scenes || 0) + (st.unscanned_images || 0);

    const statCard = (label, value, sub) => e("div", { className: "swd-stat" },
      e("div", { className: "swd-stat-val" }, value),
      e("div", { className: "swd-stat-lbl" }, label),
      sub ? e("div", { className: "swd-stat-sub" }, sub) : null);

    return e("div", { className: "swd-page" },
      e("div", { className: "swd-header" },
        e("h3", null, e(Icon, { icon: NAV_ICON }), " Source Watermark Detector"),
        e("p", { className: "swd-sub" },
          "OCR the bottom-right watermark into a Studio - and the Performer behind the handle. " +
          "Review detections below, then apply.")),

      st.tesseract === false
        ? e("div", { className: "swd-warn" },
            "tesseract isn't installed in this Stash - scanning won't work. Add ",
            e("code", null, "tesseract-ocr tesseract-ocr-data-eng"), " + ",
            e("code", null, "pytesseract"), " to the image and rebuild.") : null,

      e("div", { className: "swd-toolbar" },
        e(Button, { variant: "primary", disabled: running, onClick: scan },
          running ? "Scanning..." : "Scan library"),
        running ? e("span", { className: "swd-progress" },
          e(Spinner, { animation: "border", size: "sm" }),
          ` ${Math.round((job.progress || 0) * 100)}%`) : null,
        running ? e(Button, { size: "sm", variant: "outline-danger", onClick: cancelScan }, "Cancel") : null,
        e(Button, { size: "sm", variant: "outline-secondary", onClick: reload, disabled: busy }, "Refresh"),
        pending.length ? e(Button, { variant: "success", size: "sm", disabled: busy, onClick: applyAll },
          busy ? "Working..." : `Apply all (${pending.length})`) : null,
        pending.length ? e("span", { className: "swd-minfilter", title: "Hide detections with fewer than N items (mostly OCR noise)" },
          "Min items ",
          e(Form.Control, { type: "number", size: "sm", min: 1, className: "swd-min-input",
            value: minItems, onChange: (ev) => setMinItems(Math.max(1, parseInt(ev.target.value, 10) || 1)) })) : null,
        (minItems > 1 && belowCount > 0)
          ? e(Button, { size: "sm", variant: "outline-danger", disabled: busy,
              onClick: () => rejectBelow(minItems) },
              `Reject ${belowCount} below ${minItems}`) : null,
        e("span", { className: "swd-spacer" }),
        e(Button, { size: "sm", variant: showSettings ? "secondary" : "outline-secondary",
          onClick: () => setShowSettings((v) => !v) }, e(Icon, { icon: FA.faCog || FA.faGear }), " Settings"),
        e(Button, { size: "sm", variant: showHelp ? "info" : "outline-info",
          onClick: () => setShowHelp((v) => !v) }, showHelp ? "Hide help" : "Help")),

      err ? e("div", { className: "swd-error" }, `Error: ${err}`) : null,

      showHelp ? e("div", { className: "swd-panel" },
        HELP.map((h, i) => e("section", { key: i, className: "swd-help-sec" },
          e("h4", null, h[0]), e("p", null, h[1]))),
        e("p", { className: "swd-note" }, "More knobs on ",
          e("a", { href: "/settings?tab=plugins" }, "Settings > Plugins"), ".")) : null,

      showSettings ? e("div", { className: "swd-panel swd-settings" },
        e("div", { className: "swd-panel-head" },
          e("strong", null, "Plugin settings"),
          e("div", { className: "swd-set-actions" },
            cfgMsg ? e("span", { className: "swd-set-msg" }, cfgMsg) : null,
            e(Button, { size: "sm", variant: "success", disabled: !Object.keys(draft).length,
              onClick: saveSettings }, "Save"),
            e(Button, { size: "sm", variant: "outline-secondary", onClick: () => setShowSettings(false) }, "Close"))),
        e("div", { className: "swd-set-grid" },
          CFG_FIELDS.map((f) => e("label", { key: f.k, className: "swd-set-field", title: f.help || "" },
            f.type === "bool"
              ? e(Form.Check, { type: "switch", id: "swd-" + f.k, checked: !!cfgVal(f),
                  onChange: (ev) => setField(f.k, ev.target.checked), label: f.label })
              : e(React.Fragment, null,
                  e("span", { className: "swd-set-lbl" }, f.label),
                  e(Form.Control, { type: "number", size: "sm", value: cfgVal(f),
                    min: f.min, max: f.max, step: f.step != null ? f.step : (f.type === "int" ? 1 : undefined),
                    onChange: (ev) => setField(f.k, ev.target.value) })),
            f.help ? e("span", { className: "swd-set-help" }, f.help) : null))),
        e("p", { className: "swd-note" }, "Applies to the next scan.")) : null,

      stats ? e("div", { className: "swd-stats" },
        statCard("without studio", (st.studioless_scenes || 0) + (st.studioless_images || 0),
          `${st.studioless_scenes || 0} scenes · ${st.studioless_images || 0} images`),
        statCard("left to scan", remaining, remaining ? "run a scan" : "all scanned"),
        statCard("scanned", st.checked || 0, null),
        statCard("pending", pending.length,
          `${st.pending_sources || 0} studios · ${st.pending_performers || 0} performers`)) : null,

      pending.length === 0
        ? e("div", { className: "swd-empty" }, running
            ? "Scanning... detections will appear here."
            : "No pending detections. Run a scan to find source watermarks.")
        : shown.length === 0
        ? e("div", { className: "swd-empty" },
            `All ${pending.length} detection(s) are below the Min items filter (${minItems}). Lower it to review them.`)
        : e(React.Fragment, null,
            sources.length ? e("div", { className: "swd-section" },
              e("h4", null, `Studios (${sources.length})`),
              e("div", { className: "swd-grid" },
                sources.map((d) => e(DetectionCard, { key: d.tag_id, d, busy,
                  onApply: applyOne, onReject: rejectOne, onRename: renameOne })))) : null,
            performers.length ? e("div", { className: "swd-section" },
              e("h4", null, `Performers (${performers.length})`),
              e("div", { className: "swd-grid" },
                performers.map((d) => e(DetectionCard, { key: d.tag_id, d, busy,
                  onApply: applyOne, onReject: rejectOne, onRename: renameOne })))) : null));
  };

  // ---- nav entries ------------------------------------------------------- //
  const NavButton = () => e(Button, { className: "nav-utility minimal",
    title: "Source Watermark Detector", variant: "secondary",
    onClick: () => navigateTo(ROUTE) }, e(Icon, { icon: NAV_ICON }));

  try { api.register.route(ROUTE, SourceWatermarkPage); }
  catch (ex) { console.error(`${LOG} register.route failed`, ex); }
  try {
    api.patch.before("MainNavBar.UtilityItems", function (props) {
      return [{ children: e(React.Fragment, null, props.children, e(NavButton, null)) }];
    });
  } catch (ex) { console.error(`${LOG} navbar patch failed`, ex); }
  try {
    api.patch.before("MainNavBar.MenuItems", function (props) {
      const link = e("div", { key: "swd-menu", className: "nav-link swd-menu-link", role: "button",
        onClick: () => navigateTo(ROUTE), title: "Source Watermark Detector" },
        e(Icon, { icon: NAV_ICON }), e("span", { className: "swd-menu-label" }, "Watermarks"));
      return [{ children: e(React.Fragment, null, props.children, link) }];
    });
  } catch (ex) { console.error(`${LOG} menu patch failed`, ex); }

  console.log(`${LOG} plugin loaded (v0.3.1)`);
})();
