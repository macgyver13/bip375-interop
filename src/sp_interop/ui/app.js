/* BIP-375 Interop web frontend (vanilla JS, zero external dependencies). */

(function () {
  "use strict";

  const VECTOR_ROLES = new Set(["create", "contribute", "resolve", "sign", "finalize", "extract"]);
  const SIGNER_ROLES = new Set(["contribute", "resolve", "sign"]);

  const state = {
    activeTab: "vectors",
    allowDirty: localStorage.getItem("sp_interop_allow_dirty") === "1",
    projects: {},
    bipsRevisions: [],
    genRevisions: [],
    runs: [],
    interopCases: [],
    activeJob: null,
    eventSource: null,
    jobLogLines: [],

    // Vectors state
    vecReport: null,
    vecStandaloneDiff: null,
    vecPreset: "all",
    vecStatusFilter: "all",
    vecSectionFilter: "all",
    vecSearch: "",
    inspectorContext: null,

    // Interop state
    interopMode: "gate",
    gateChain: "offline",
    caseChain: "offline",
    customChain: "offline",
    customSigners: [],
    interopReport: null,
    selectedCaseId: null,
    selectedHopN: null,

    // Switch revision modal
    switchProjectId: null,

    // Per-project latest test results in this session
    projectTests: {},
    // Per-project latest internal test (the project's own suite) results; kept apart from the vector score
    projectInternalTests: {},
  };

  // ---------------------------------------------------------------------------
  // Utilities
  // ---------------------------------------------------------------------------

  const $ = (id) => document.getElementById(id);

  function escapeHtml(val) {
    if (val === null || val === undefined) return "";
    return String(val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function shortRev(rev) {
    if (!rev) return "n/a";
    return String(rev).slice(0, 10);
  }

  function formatTime(iso) {
    if (!iso) return "";
    return String(iso).replace("T", " ").replace("Z", " UTC");
  }

  let toastTimer = null;
  function showToast(message, kind) {
    const el = $("toast-banner");
    el.textContent = message;
    el.className = "toast" + (kind ? " " + kind : "");
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      el.classList.add("hidden");
    }, 3600);
  }

  async function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      try {
        await navigator.clipboard.writeText(text);
        return true;
      } catch (_err) {
        // Fall through to execCommand fallback for WKWebView.
      }
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.top = "-9999px";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.focus();
    ta.select();
    let ok = false;
    try {
      ok = document.execCommand("copy");
    } catch (_err) {
      ok = false;
    }
    document.body.removeChild(ta);
    return ok;
  }

  function downloadText(filename, text, mime) {
    const blob = new Blob([text], { type: mime || "text/plain;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  }

  async function apiGet(url) {
    const res = await fetch(url, { cache: "no-store" });
    const ct = res.headers.get("Content-Type") || "";
    const payload = ct.includes("application/json") ? await res.json() : await res.text();
    if (!res.ok) {
      const msg = (payload && payload.error) ? payload.error : ("HTTP " + res.status);
      const err = new Error(msg);
      err.status = res.status;
      err.payload = payload;
      throw err;
    }
    return payload;
  }

  async function apiPost(url, body) {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    const ct = res.headers.get("Content-Type") || "";
    const payload = ct.includes("application/json") ? await res.json() : await res.text();
    if (!res.ok) {
      const msg = (payload && payload.error) ? payload.error : ("HTTP " + res.status);
      const err = new Error(msg);
      err.status = res.status;
      err.payload = payload;
      throw err;
    }
    return { status: res.status, data: payload };
  }

  // ---------------------------------------------------------------------------
  // Job runner & SSE progress streaming
  // ---------------------------------------------------------------------------

  function appendJobLog(line) {
    state.jobLogLines.push(line);
    if (state.jobLogLines.length > 500) {
      state.jobLogLines = state.jobLogLines.slice(-500);
    }
    const out = $("job-log-output");
    out.textContent = state.jobLogLines.join("\n");
    out.scrollTop = out.scrollHeight;
  }

  function setActionButtonsDisabled(disabled) {
    const ids = [
      "vec-run-btn",
      "gate-preview-btn",
      "gate-run-btn",
      "interop-run-case-btn",
      "interop-run-custom-btn",
      "projects-external-all-btn",
      "projects-internal-all-btn",
    ];
    ids.forEach((id) => {
      const el = $(id);
      if (el) el.disabled = disabled;
    });
    document.querySelectorAll(".js-job-btn").forEach((btn) => {
      btn.disabled = disabled;
    });
  }

  function updateJobUI(job, note) {
    const pill = $("job-pill");
    const text = $("job-pill-text");
    const cancelBtn = $("job-cancel-btn");
    const meta = $("job-log-meta");

    if (!job) {
      pill.className = "job-pill idle";
      text.textContent = "Idle";
      cancelBtn.classList.add("hidden");
      meta.textContent = "";
      setActionButtonsDisabled(false);
      return;
    }

    meta.textContent = " " + job.kind + " (" + job.job_id + ")";
    if (job.status === "running") {
      pill.className = "job-pill running";
      text.textContent = note || ("Running " + job.kind + "...");
      cancelBtn.classList.remove("hidden");
      cancelBtn.disabled = false;
      setActionButtonsDisabled(true);
    } else if (job.status === "completed") {
      pill.className = "job-pill ok";
      text.textContent = job.kind + " done (exit " + job.exit_code + ")";
      cancelBtn.classList.add("hidden");
      setActionButtonsDisabled(false);
    } else if (job.status === "cancelled") {
      pill.className = "job-pill error";
      text.textContent = job.kind + " cancelled";
      cancelBtn.classList.add("hidden");
      setActionButtonsDisabled(false);
    } else {
      pill.className = "job-pill error";
      text.textContent = job.kind + " failed (exit " + job.exit_code + ")";
      cancelBtn.classList.add("hidden");
      setActionButtonsDisabled(false);
    }
  }

  function formatProgressEvent(ev) {
    if (!ev || typeof ev !== "object") return String(ev);
    const kind = ev.event || "event";
    if (kind === "run_start") {
      return "[start] " + (ev.workflow || "run") + (ev.total ? " (" + ev.total + " items)" : "");
    }
    if (kind === "cell_done") {
      return "[cell] " + ev.vector_id + " " + ev.project + ":" + ev.role + " -> " + ev.status;
    }
    if (kind === "hop_done" || kind === "hop") {
      return "[hop] " + (ev.case_id || ev.case || "") + " #" + (ev.hop || ev.n || "") + " " + (ev.provider || "") + " (" + (ev.role || "") + ") -> " + (ev.status || "ok");
    }
    if (kind === "build_log") {
      return "[" + (ev.project || "build") + "] " + (ev.line || "");
    }
    if (kind === "run_done") {
      return "[done] run_id=" + ev.run_id + " exit=" + ev.exit_code;
    }
    if (kind === "log") {
      return ev.line || "";
    }
    return JSON.stringify(ev);
  }

  function attachJobStream(job, onComplete) {
    if (state.eventSource) {
      state.eventSource.close();
      state.eventSource = null;
    }
    state.activeJob = job;
    state.jobLogLines = [];
    appendJobLog("$ " + (job.command || []).join(" "));
    updateJobUI(job);
    if (job.kind === "build" || job.kind === "switch" || job.kind === "check" || job.kind === "internal-test") {
      $("job-log-drawer").classList.remove("hidden");
    }

    const es = new EventSource("/api/jobs/" + encodeURIComponent(job.job_id) + "/events");
    state.eventSource = es;

    es.addEventListener("progress", (e) => {
      try {
        const ev = JSON.parse(e.data);
        const line = formatProgressEvent(ev);
        appendJobLog(line);
        if (state.activeJob && state.activeJob.status === "running") {
          updateJobUI(state.activeJob, line.slice(0, 48));
        }
      } catch (_err) {
        appendJobLog(e.data);
      }
    });

    es.addEventListener("log", (e) => {
      try {
        const ev = JSON.parse(e.data);
        appendJobLog(ev.line || "");
      } catch (_err) {
        appendJobLog(e.data);
      }
    });

    es.addEventListener("job_done", async (e) => {
      es.close();
      state.eventSource = null;
      let done = null;
      try {
        done = JSON.parse(e.data);
      } catch (_err) {
        done = { job_id: job.job_id, kind: job.kind, status: "failed", exit_code: 2 };
      }
      state.activeJob = Object.assign({}, job, done);
      updateJobUI(state.activeJob);
      if (done.status === "failed" && done.stderr) {
        appendJobLog("--- stderr ---\n" + done.stderr.trim());
        $("job-log-drawer").classList.remove("hidden");
        showToast(done.kind + " failed (exit " + done.exit_code + ")", "error");
      } else if (done.cancelled) {
        showToast("Job cancelled", "error");
      } else {
        showToast(done.kind + " finished (exit " + done.exit_code + ")", done.exit_code === 0 ? "success" : "");
      }
      if (typeof onComplete === "function") {
        await onComplete(done);
      }
    });

    es.onerror = () => {
      if (state.eventSource === es) {
        es.close();
        state.eventSource = null;
      }
      pollCurrentJobFallback(onComplete);
    };
  }

  async function pollCurrentJobFallback(onComplete) {
    try {
      const data = await apiGet("/api/jobs/current");
      if (data.job) {
        state.activeJob = data.job;
        updateJobUI(data.job);
        if (data.job.status !== "running" && typeof onComplete === "function") {
          await onComplete(data.job);
        }
      }
    } catch (_err) {
      updateJobUI(null);
    }
  }

  async function cancelActiveJob() {
    if (!state.activeJob || state.activeJob.status !== "running") return;
    $("job-cancel-btn").disabled = true;
    try {
      await apiPost("/api/jobs/" + encodeURIComponent(state.activeJob.job_id) + "/cancel", {});
      showToast("Cancelling active job...");
    } catch (err) {
      showToast("Cancel failed: " + err.message, "error");
      $("job-cancel-btn").disabled = false;
    }
  }

  // ---------------------------------------------------------------------------
  // Tab switching
  // ---------------------------------------------------------------------------

  function switchTab(tabName) {
    state.activeTab = tabName;
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", active ? "true" : "false");
    });
    document.querySelectorAll(".tab-panel").forEach((panel) => {
      panel.classList.toggle("active", panel.id === "tab-" + tabName);
    });
  }

  // ---------------------------------------------------------------------------
  // Data loaders
  // ---------------------------------------------------------------------------

  async function loadHealth() {
    try {
      const data = await apiGet("/api/health");
      $("app-version").textContent = "v" + (data.version || "0.2.1");
    } catch (_err) {
      // Ignore
    }
  }

  async function loadProjects(runHello, remote) {
    try {
      const params = [];
      if (runHello) params.push("hello=1");
      if (remote) params.push("remote=1");
      const url = "/api/projects" + (params.length ? "?" + params.join("&") : "");
      const data = await apiGet(url);
      state.projects = data.projects || {};
      renderProjectsTable();
      populateProjectSelectors();
    } catch (err) {
      showToast("Failed to load projects: " + err.message, "error");
    }
  }

  async function loadVectorRevisions() {
    const [bipsRes, genRes] = await Promise.allSettled([
      apiGet("/api/projects/bips/revisions?limit=30"),
      apiGet("/api/projects/bip375-test-generator/revisions?limit=30"),
    ]);
    state.bipsRevisions = bipsRes.status === "fulfilled" ? (bipsRes.value.revisions || []) : [];
    state.genRevisions = genRes.status === "fulfilled" ? (genRes.value.revisions || []) : [];
    populateVectorSourceDropdowns();
  }

  async function loadRuns(autoOpen) {
    try {
      const data = await apiGet("/api/runs");
      state.runs = data.runs || [];
      populateRunSelectors();
      if (autoOpen) {
        const vecRuns = vectorRunsList();
        if (vecRuns.length && !state.vecReport) {
          const preferred = vecRuns.find((r) => r.schema === "sp-interop.vector-matrix/1") || vecRuns[0];
          await openVectorRun(preferred.run_id);
        }
        const iRuns = interopRunsList();
        if (iRuns.length && !state.interopReport) {
          await openInteropRun(iRuns[0].run_id);
        }
      }
    } catch (err) {
      showToast("Failed to load runs: " + err.message, "error");
    }
  }

  async function loadInteropCases() {
    try {
      const data = await apiGet("/api/interop/cases");
      state.interopCases = data.cases || [];
      populateInteropCaseSelect();
    } catch (err) {
      showToast("Failed to load interop cases: " + err.message, "error");
    }
  }

  function vectorRunsList() {
    return state.runs.filter((r) => r.kind === "vectors");
  }

  function interopRunsList() {
    return state.runs.filter((r) => r.kind === "interop");
  }

  // ---------------------------------------------------------------------------
  // Populate selectors
  // ---------------------------------------------------------------------------

  function populateVectorSourceDropdowns() {
    const srcSel = $("vec-source-select");
    const specSel = $("vec-spec-select");
    const prevSrc = srcSel.value;
    const prevSpec = specSel.value;

    const revLabel = (prefix, r) => {
      const subj = r.subject ? (" | " + r.subject.slice(0, 48)) : "";
      return prefix + "@" + r.ref + " (" + shortRev(r.commit) + ")" + subj;
    };

    let srcHtml = '<option value="">Working checkout (default bips)</option>';
    if (state.bipsRevisions.length) {
      srcHtml += '<optgroup label="bips revisions">';
      state.bipsRevisions.forEach((r) => {
        const val = "bips@" + r.ref;
        srcHtml += '<option value="' + escapeHtml(val) + '">' + escapeHtml(revLabel("bips", r)) + "</option>";
      });
      srcHtml += "</optgroup>";
    }
    if (state.genRevisions.length) {
      srcHtml += '<optgroup label="bip375-test-generator revisions">';
      state.genRevisions.forEach((r) => {
        const val = "bip375-test-generator@" + r.ref;
        srcHtml += '<option value="' + escapeHtml(val) + '">' + escapeHtml(revLabel("generator", r)) + "</option>";
      });
      srcHtml += "</optgroup>";
    }
    srcSel.innerHTML = srcHtml;
    if (prevSrc) srcSel.value = prevSrc;

    let specHtml = '<option value="">Default (match source or bips@master@origin)</option>';
    state.bipsRevisions.forEach((r) => {
      const val = "bips@" + r.ref;
      specHtml += '<option value="' + escapeHtml(val) + '">' + escapeHtml(revLabel("bips", r)) + "</option>";
    });
    specSel.innerHTML = specHtml;
    if (prevSpec) specSel.value = prevSpec;

    populateCompareDropdown();
  }

  function populateCompareDropdown() {
    const cmpSel = $("vec-compare-select");
    const prev = cmpSel.value;
    const vRuns = vectorRunsList().filter((r) => r.schema === "sp-interop.vector-matrix/1");

    let html = '<option value="">None</option>';
    if (vRuns.length) {
      html += '<optgroup label="Saved Vector Runs">';
      vRuns.slice(0, 30).forEach((r) => {
        html += '<option value="' + escapeHtml(r.run_id) + '">' + escapeHtml(formatRunOptionLabel(r)) + "</option>";
      });
      html += "</optgroup>";
    }
    if (state.bipsRevisions.length) {
      html += '<optgroup label="bips revisions">';
      state.bipsRevisions.slice(0, 20).forEach((r) => {
        const val = "bips@" + r.ref;
        html += '<option value="' + escapeHtml(val) + '">' + escapeHtml(val + " (" + shortRev(r.commit) + ")") + "</option>";
      });
      html += "</optgroup>";
    }
    if (state.genRevisions.length) {
      html += '<optgroup label="bip375-test-generator revisions">';
      state.genRevisions.slice(0, 20).forEach((r) => {
        const val = "bip375-test-generator@" + r.ref;
        html += '<option value="' + escapeHtml(val) + '">' + escapeHtml(val + " (" + shortRev(r.commit) + ")") + "</option>";
      });
      html += "</optgroup>";
    }
    cmpSel.innerHTML = html;
    if (prev) cmpSel.value = prev;
  }

  function formatRunOptionLabel(r) {
    const parts = [r.run_id];
    if (r.kind === "vectors") {
      const src = r.source && (r.source.target || r.source.version);
      if (src) parts.push(src);
      if (r.summary && r.summary.total_vectors !== undefined) {
        parts.push(r.summary.total_vectors + " vecs");
      }
      if (r.has_comparison) parts.push("diff");
    } else {
      parts.push(r.mode_label || r.mode || "interop");
      if (r.summary && r.summary.cases !== undefined) {
        parts.push(r.summary.cases + " cases");
      }
      if (r.overview_verdict) parts.push(r.overview_verdict);
    }
    if (r.exit_code !== null && r.exit_code !== undefined) {
      parts.push("exit " + r.exit_code);
    }
    return parts.join(" | ");
  }

  function populateRunSelectors() {
    const vRuns = vectorRunsList();
    const vecSel = $("vec-run-select");
    const prevVec = vecSel.value || (state.vecReport ? state.vecReport.run_id : "");

    if (!vRuns.length) {
      vecSel.innerHTML = '<option value="">No vector runs</option>';
    } else {
      vecSel.innerHTML = vRuns
        .map((r) => '<option value="' + escapeHtml(r.run_id) + '">' + escapeHtml(formatRunOptionLabel(r)) + "</option>")
        .join("");
      if (prevVec && vRuns.some((r) => r.run_id === prevVec)) {
        vecSel.value = prevVec;
      }
    }

    // Instant diff selectors (matrix schema runs)
    const matrixRuns = vRuns.filter((r) => r.schema === "sp-interop.vector-matrix/1");
    const beforeSel = $("vec-diff-before");
    const afterSel = $("vec-diff-after");
    const prevB = beforeSel.value;
    const prevA = afterSel.value;
    const diffOpts = matrixRuns.length
      ? matrixRuns.map((r) => '<option value="' + escapeHtml(r.run_id) + '">' + escapeHtml(r.run_id + (r.source && r.source.target ? " (" + r.source.target + ")" : "")) + "</option>").join("")
      : '<option value="">Need 2 vector runs</option>';
    beforeSel.innerHTML = diffOpts;
    afterSel.innerHTML = diffOpts;
    if (prevB && matrixRuns.some((r) => r.run_id === prevB)) beforeSel.value = prevB;
    else if (matrixRuns.length >= 2) beforeSel.value = matrixRuns[1].run_id;
    if (prevA && matrixRuns.some((r) => r.run_id === prevA)) afterSel.value = prevA;
    else if (matrixRuns.length >= 1) afterSel.value = matrixRuns[0].run_id;
    $("vec-diff-now-btn").disabled = matrixRuns.length < 2;

    populateCompareDropdown();

    // Interop runs
    const iRuns = interopRunsList();
    const iSel = $("interop-run-select");
    const prevI = iSel.value || (state.interopReport ? state.interopReport.run_id : "");
    if (!iRuns.length) {
      iSel.innerHTML = '<option value="">No interop runs</option>';
    } else {
      iSel.innerHTML = iRuns
        .map((r) => '<option value="' + escapeHtml(r.run_id) + '">' + escapeHtml(formatRunOptionLabel(r)) + "</option>")
        .join("");
      if (prevI && iRuns.some((r) => r.run_id === prevI)) {
        iSel.value = prevI;
      }
    }
  }

  function populateProjectSelectors() {
    const entries = Object.values(state.projects);

    // 1. Vectors project checkboxes
    const box = $("vec-project-checkboxes");
    const prevChecked = new Set(
      Array.from(box.querySelectorAll("input:checked")).map((i) => i.value)
    );
    const hasPrev = box.querySelectorAll("input").length > 0;
    const vecApplicable = entries.filter((p) => (p.roles || []).some((r) => VECTOR_ROLES.has(r)));
    box.innerHTML = vecApplicable.map((p) => {
      const checked = hasPrev ? prevChecked.has(p.id) : p.installed;
      const cls = p.installed ? "check-pill" : "check-pill disabled";
      return (
        '<label class="' + cls + '" title="' + escapeHtml((p.roles || []).join(", ") + (p.installed ? "" : " (not installed)")) + '">' +
        '<input type="checkbox" value="' + escapeHtml(p.id) + '" ' +
        (checked && p.installed ? "checked " : "") +
        (p.installed ? "" : "disabled ") +
        "/>" +
        "<span>" + escapeHtml(p.id) + "</span>" +
        "</label>"
      );
    }).join("");

    // 2. Gate project dropdown
    const gateSel = $("gate-project-select");
    const prevGate = gateSel.value;
    const installed = entries.filter((p) => p.installed && p.id !== "tx-verify" && p.id !== "bip375-reference");
    gateSel.innerHTML = installed.length
      ? installed.map((p) => '<option value="' + escapeHtml(p.id) + '">' + escapeHtml(p.id + " (" + (p.roles || []).join(", ") + ")") + "</option>").join("")
      : '<option value="">No installed projects</option>';
    if (prevGate && installed.some((p) => p.id === prevGate)) gateSel.value = prevGate;

    // 3. Custom chain role selectors
    const withRole = (role) => entries.filter((p) => p.installed && (p.roles || []).includes(role));
    const fillSelect = (selId, list, includeEmpty) => {
      const sel = $(selId);
      const prev = sel.value;
      let html = includeEmpty ? '<option value="">None</option>' : "";
      html += list.map((p) => '<option value="' + escapeHtml(p.id) + '">' + escapeHtml(p.id) + "</option>").join("");
      sel.innerHTML = html || '<option value="">None installed</option>';
      if (prev && list.some((p) => p.id === prev)) sel.value = prev;
    };

    fillSelect("chain-coordinator", withRole("create"), false);
    fillSelect("chain-finalizer", withRole("finalize"), false);
    fillSelect("chain-extractor", withRole("extract"), false);
    fillSelect("chain-spend", withRole("spend"), true);

    const signers = entries.filter((p) => p.installed && (p.roles || []).some((r) => SIGNER_ROLES.has(r)));
    fillSelect("chain-signer-add-select", signers, false);
    if (!state.customSigners.length && signers.length) {
      const preferred = signers.find((p) => p.id === "coldcard") || signers.find((p) => p.id === "btclib") || signers[0];
      state.customSigners = [preferred.id];
      renderCustomSigners();
    }

    const receivers = withRole("receive");
    const rcptBox = $("chain-receivers-list");
    rcptBox.innerHTML = receivers.map((p) => (
      '<label class="check-pill">' +
      '<input type="checkbox" value="' + escapeHtml(p.id) + '" checked />' +
      "<span>" + escapeHtml(p.id) + "</span>" +
      "</label>"
    )).join("") || '<span class="muted">No receiver providers installed</span>';
  }

  function renderCustomSigners() {
    const names = ["alice", "bob", "carol", "dave", "erin"];
    const box = $("chain-signers-list");
    if (!state.customSigners.length) {
      box.innerHTML = '<span class="muted">Add at least one signer</span>';
      return;
    }
    box.innerHTML = state.customSigners.map((pid, idx) => (
      '<span class="signer-tag">' +
      "<span>" + escapeHtml((names[idx] || ("s" + (idx + 1))) + ": " + pid) + "</span>" +
      '<button type="button" data-remove-signer="' + idx + '" title="Remove signer">x</button>' +
      "</span>"
    )).join("");
  }

  function populateInteropCaseSelect() {
    const sel = $("interop-case-select");
    const prev = sel.value;
    const named = state.interopCases.filter((c) => !c.pinned);
    const pinned = state.interopCases.filter((c) => c.pinned);
    let html = "";
    if (named.length) {
      html += '<optgroup label="cases/*.yaml">';
      named.forEach((c) => {
        html += '<option value="' + escapeHtml(c.path) + '">' + escapeHtml(c.id) + "</option>";
      });
      html += "</optgroup>";
    }
    if (pinned.length) {
      html += '<optgroup label="cases/pinned/*.yaml">';
      pinned.forEach((c) => {
        html += '<option value="' + escapeHtml(c.path) + '">' + escapeHtml(c.id) + "</option>";
      });
      html += "</optgroup>";
    }
    sel.innerHTML = html || '<option value="">No case YAML files found</option>';
    if (prev) sel.value = prev;
    renderSelectedCasePreview();
  }

  function renderSelectedCasePreview() {
    const path = $("interop-case-select").value;
    const item = state.interopCases.find((c) => c.path === path);
    const box = $("interop-case-preview");
    if (!item) {
      box.textContent = "Select a case to inspect its participants and roles.";
      return;
    }
    const parts = (item.participants || []).map((p) => {
      if (typeof p === "string") return p;
      return (p.name || "signer") + "=" + (p.provider || "?");
    });
    const lines = [
      "path:        " + item.path,
      "coordinator: " + (item.coordinator || "n/a"),
      "signers:     " + (parts.join(", ") || "none"),
      "resolver:    " + (item.resolver || "n/a"),
      "finalizer:   " + (item.finalizer || "n/a") + " | extractor: " + (item.extractor || "n/a"),
      "receivers:   " + ((item.receivers || []).join(", ") || "none"),
    ];
    if (item.spend && item.spend.provider) {
      lines.push("spend:       " + item.spend.provider + " (BIP-376)");
    }
    box.textContent = lines.join("\n");
  }

  // ---------------------------------------------------------------------------
  // TAB 1: VECTORS
  // ---------------------------------------------------------------------------

  function applyVectorPreset(preset) {
    state.vecPreset = preset;
    document.querySelectorAll("[data-vec-preset]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.vecPreset === preset);
    });
    const box = $("vec-project-checkboxes");
    box.querySelectorAll("input[type=checkbox]").forEach((cb) => {
      if (cb.disabled) return;
      const p = state.projects[cb.value];
      const roles = (p && p.roles) || [];
      if (preset === "all") cb.checked = true;
      else if (preset === "signers") cb.checked = roles.some((r) => SIGNER_ROLES.has(r));
    });
  }

  async function runVectorsAction() {
    const customTarget = $("vec-source-custom").value.trim();
    const sourceTarget = customTarget || $("vec-source-select").value;
    const specTarget = $("vec-spec-select").value;
    const compareTarget = $("vec-compare-select").value;
    const compareProvider = $("vec-compare-provider").value.trim();

    const checkboxes = Array.from($("vec-project-checkboxes").querySelectorAll("input[type=checkbox]:not(:disabled)"));
    const selectedProviders = checkboxes.filter((c) => c.checked).map((c) => c.value);
    const allSelected = selectedProviders.length === checkboxes.length;

    const payload = {
      allow_dirty: state.allowDirty,
    };
    if (sourceTarget) payload.vectors = sourceTarget;
    if (specTarget) payload.spec = specTarget;
    if (compareTarget) payload.compare = compareTarget;
    if (compareProvider) payload.compare_provider = compareProvider;
    if (!allSelected && selectedProviders.length > 0) {
      payload.providers = selectedProviders;
    }
    if (state.vecPreset === "signers") {
      payload.roles = ["contribute", "resolve", "sign"];
    }

    try {
      const { data: job } = await apiPost("/api/vectors/run", payload);
      state.vecStandaloneDiff = null;
      attachJobStream(job, async (done) => {
        await loadRuns(false);
        if (done.report_run_id) {
          await openVectorRun(done.report_run_id);
        } else {
          const vRuns = vectorRunsList();
          if (vRuns.length) await openVectorRun(vRuns[0].run_id);
        }
      });
    } catch (err) {
      showToast("Failed to start vectors run: " + err.message, "error");
    }
  }

  async function diffSavedRunsAction() {
    const beforeId = $("vec-diff-before").value;
    const afterId = $("vec-diff-after").value;
    if (!beforeId || !afterId) {
      showToast("Select two saved vector runs to diff", "error");
      return;
    }
    try {
      const { data } = await apiPost("/api/vectors/diff", {
        before_run_id: beforeId,
        after_run_id: afterId,
      });
      state.vecStandaloneDiff = data;
      // Also open the "after" run so clicking changes can inspect its cells directly.
      if (!state.vecReport || state.vecReport.run_id !== afterId) {
        await openVectorRun(afterId, true);
      }
      renderComparisonPanel();
      showToast("Computed diff: " + beforeId + " -> " + afterId, "success");
    } catch (err) {
      showToast("Diff failed: " + err.message, "error");
    }
  }

  async function openVectorRun(runId, keepStandaloneDiff) {
    if (!runId) return;
    try {
      const report = await apiGet("/api/runs/" + encodeURIComponent(runId));
      state.vecReport = report;
      if (!keepStandaloneDiff) state.vecStandaloneDiff = null;
      const sel = $("vec-run-select");
      if (sel.value !== runId) sel.value = runId;
      renderVectorReport();
    } catch (err) {
      showToast("Failed to open run " + runId + ": " + err.message, "error");
    }
  }

  function renderVectorReport() {
    const report = state.vecReport;
    const emptyEl = $("vec-empty-state");
    const summaryEl = $("vec-summary-bar");
    const matrixCard = $("vec-matrix-card");

    if (!report) {
      emptyEl.classList.remove("hidden");
      summaryEl.classList.add("hidden");
      matrixCard.classList.add("hidden");
      $("vec-comparison-panel").classList.add("hidden");
      $("vec-copy-md-btn").disabled = true;
      $("vec-download-md-btn").disabled = true;
      return;
    }

    emptyEl.classList.add("hidden");
    const isMatrix = report.schema === "sp-interop.vector-matrix/1";
    $("vec-copy-md-btn").disabled = !isMatrix;
    $("vec-download-md-btn").disabled = !isMatrix;

    // Summary Bar
    summaryEl.classList.remove("hidden");
    const src = report.source || {};
    const spec = report.spec || {};
    const summary = report.summary || {};
    const byProject = summary.by_project || {};
    const exitBadge = report.exit_code === 0
      ? '<span class="badge badge-pass">Exit 0</span>'
      : '<span class="badge badge-fail">Exit ' + escapeHtml(report.exit_code) + "</span>";

    let sourceText = src.target || src.path || "working checkout";
    if (src.commit) sourceText += " (" + shortRev(src.commit) + ")";
    if (src.version) sourceText += " v" + src.version;

    let specHtml = "";
    if (spec && spec.target) {
      specHtml = '<span class="muted">Spec:</span> <span class="mono">' +
        escapeHtml(spec.target + (spec.commit ? " (" + shortRev(spec.commit) + ")" : "")) + "</span>";
    }

    const pillsHtml = Object.entries(byProject).map(([pid, c]) => (
      '<div class="project-stat-pill">' +
      "<strong>" + escapeHtml(pid) + "</strong>" +
      '<span class="stat-pass" title="Pass">P:' + (c.pass || 0) + "</span>" +
      '<span class="stat-fail" title="Fail">F:' + (c.fail || 0) + "</span>" +
      '<span class="stat-differs" title="Differs">D:' + (c.differs || 0) + "</span>" +
      '<span class="stat-unsupported" title="Unsupported">U:' + (c.unsupported || 0) + "</span>" +
      ((c.error || 0) > 0 ? ('<span class="stat-error" title="Error">E:' + c.error + "</span>") : "") +
      "</div>"
    )).join("");

    const warnings = (src.warnings || []);
    const warningsHtml = warnings.length
      ? '<div class="warnings-list">' + warnings.map((w) => '<div class="warning-line">' + escapeHtml(w) + "</div>").join("") + "</div>"
      : "";

    const legacyNote = !isMatrix
      ? '<div class="warning-line mt-xs">Legacy report schema (' + escapeHtml(report.schema) + '). Run a new vector evaluation to inspect the unified Vector x Project matrix.</div>'
      : "";

    summaryEl.innerHTML =
      '<div class="summary-top">' +
      '<div class="summary-meta">' +
      exitBadge +
      '<span class="mono">' + escapeHtml(report.run_id) + "</span>" +
      '<span class="muted">Source:</span> <span class="mono">' + escapeHtml(sourceText) + "</span>" +
      specHtml +
      '<span class="muted">Started:</span> <span>' + escapeHtml(formatTime(report.started)) + "</span>" +
      "</div>" +
      "</div>" +
      '<div class="project-pills">' + (pillsHtml || '<span class="muted">No project summaries</span>') + "</div>" +
      warningsHtml +
      legacyNote;

    renderComparisonPanel();

    if (!isMatrix) {
      matrixCard.classList.add("hidden");
      return;
    }

    matrixCard.classList.remove("hidden");
    renderVectorMatrixTable();
  }

  function renderComparisonPanel() {
    const panel = $("vec-comparison-panel");
    const standalone = state.vecStandaloneDiff;
    const comp = standalone ? standalone.comparison : (state.vecReport && state.vecReport.comparison);
    if (!comp) {
      panel.classList.add("hidden");
      return;
    }
    panel.classList.remove("hidden");

    const totals = comp.totals || {};
    const before = comp.before || {};
    const after = comp.after || {};
    const beforeLabel = (before.source && before.source.target) || before.run_id || "before";
    const afterLabel = (after.source && after.source.target) || after.run_id || "after";

    const changes = comp.cell_changes || [];
    const added = comp.vectors_added || [];
    const removed = comp.vectors_removed || [];
    const persisting = comp.persisting_failures || [];

    const metric = (label, val, cls) => (
      '<div class="comp-metric">' +
      '<span class="num ' + (val > 0 ? cls : "muted") + '">' + escapeHtml(val || 0) + "</span>" +
      '<span class="muted">' + escapeHtml(label) + "</span>" +
      "</div>"
    );

    let listHtml = "";
    if (changes.length) {
      listHtml += changes.map((c, idx) => {
        const cls = c.classification === "regression" ? "badge-regression"
          : c.classification === "improvement" ? "badge-improvement" : "badge-shift";
        return (
          '<button type="button" class="change-row" data-change-idx="' + idx + '">' +
          '<span class="badge ' + cls + '">' + escapeHtml(c.classification) + "</span>" +
          '<span class="mono">' + escapeHtml(c.project + ":" + c.role) + "</span>" +
          '<span class="mono">' + escapeHtml(c.before_status + " -> " + c.after_status) + "</span>" +
          '<span class="change-desc" title="' + escapeHtml(c.description) + '">[' + escapeHtml(c.section) + "] " + escapeHtml(c.description) + "</span>" +
          "</button>"
        );
      }).join("");
    }
    if (added.length) {
      listHtml += added.map((a) => (
        '<div class="change-row" style="cursor:default">' +
        '<span class="badge badge-info">added</span>' +
        '<span class="mono">' + escapeHtml(a.section) + "</span>" +
        '<span class="mono">new vector</span>' +
        '<span class="change-desc">' + escapeHtml(a.description) + "</span>" +
        "</div>"
      )).join("");
    }
    if (removed.length) {
      listHtml += removed.map((r) => (
        '<div class="change-row" style="cursor:default">' +
        '<span class="badge badge-unsupported">removed</span>' +
        '<span class="mono">' + escapeHtml(r.section) + "</span>" +
        '<span class="mono">removed</span>' +
        '<span class="change-desc">' + escapeHtml(r.description) + "</span>" +
        "</div>"
      )).join("");
    }
    if (!listHtml && persisting.length) {
      listHtml = persisting.slice(0, 30).map((p) => (
        '<div class="change-row" style="cursor:default">' +
        '<span class="badge badge-fail">persisting</span>' +
        '<span class="mono">' + escapeHtml(p.project + ":" + p.role) + "</span>" +
        '<span class="mono">' + escapeHtml(p.status) + "</span>" +
        '<span class="change-desc">[' + escapeHtml(p.section) + "] " + escapeHtml(p.description) + "</span>" +
        "</div>"
      )).join("");
    }
    if (!listHtml) {
      listHtml = '<div class="muted">No status changes between these two runs.</div>';
    }

    panel.innerHTML =
      '<div class="card-header">' +
      '<div class="card-title-group">' +
      "<h3>Comparison (" + escapeHtml(comp.dimension || "vectors") + ")</h3>" +
      '<span class="mono muted">' + escapeHtml(beforeLabel + " -> " + afterLabel) + "</span>" +
      "</div>" +
      '<div class="row-actions">' +
      (standalone ? '<button type="button" id="comp-copy-md" class="btn btn-secondary btn-xs">Copy Diff Markdown</button>' : "") +
      (standalone ? '<button type="button" id="comp-dismiss" class="btn btn-ghost btn-xs">Close Diff</button>' : "") +
      "</div>" +
      "</div>" +
      '<div class="comparison-totals">' +
      metric("Regressions", totals.regressions, "stat-fail") +
      metric("Improvements", totals.improvements, "stat-pass") +
      metric("Shifts", totals.shifts, "stat-differs") +
      metric("Added", totals.added, "stat-pass") +
      metric("Removed", totals.removed, "stat-differs") +
      metric("Persisting Failures", totals.persisting_failures, "stat-fail") +
      "</div>" +
      '<div class="change-list">' + listHtml + "</div>";

    const copyBtn = $("comp-copy-md");
    if (copyBtn && standalone) {
      copyBtn.onclick = async () => {
        const ok = await copyText(standalone.markdown || "");
        showToast(ok ? "Copied comparison Markdown" : "Clipboard copy failed", ok ? "success" : "error");
      };
    }
    const dismissBtn = $("comp-dismiss");
    if (dismissBtn) {
      dismissBtn.onclick = () => {
        state.vecStandaloneDiff = null;
        renderComparisonPanel();
      };
    }

    panel.querySelectorAll("[data-change-idx]").forEach((row) => {
      row.onclick = () => {
        const c = changes[Number(row.dataset.changeIdx)];
        if (!c) return;
        inspectComparisonChange(c);
      };
    });
  }

  function inspectComparisonChange(change) {
    const report = state.vecReport;
    if (report && Array.isArray(report.vectors)) {
      const vec = report.vectors.find((v) => v.key === change.vector_key || v.description === change.description);
      if (vec) {
        const cells = vec.cells || {};
        const exactKey = cells[change.project + ":" + change.role]
          ? (change.project + ":" + change.role)
          : (cells[change.project] ? change.project : Object.keys(cells)[0]);
        if (exactKey) {
          openCellInspector(vec, exactKey, cells[exactKey], change);
          return;
        }
      }
    }
    // Fallback: inspect comparison change directly
    openCellInspector({
      id: change.vector_key,
      key: change.vector_key,
      section: change.section,
      description: change.description,
      task: "",
      expected: "",
    }, change.project + ":" + change.role, {
      role: change.role,
      operation: "",
      status: change.after_status,
      reason: change.after_reason || change.before_reason || "",
      differences: [],
      votes: [],
      rule_ids: [],
    }, change);
  }

  function collectMatrixColumns(vectors) {
    const cols = [];
    const seen = new Set();
    vectors.forEach((v) => {
      Object.keys(v.cells || {}).forEach((colKey) => {
        if (!seen.has(colKey)) {
          seen.add(colKey);
          cols.push(colKey);
        }
      });
    });
    return cols;
  }

  function rowMatchesFilters(vec) {
    if (state.vecSectionFilter !== "all" && vec.section !== state.vecSectionFilter) {
      return false;
    }
    const cells = Object.values(vec.cells || {});
    if (state.vecStatusFilter === "failures") {
      if (!cells.some((c) => c.status === "fail" || c.status === "error")) return false;
    } else if (state.vecStatusFilter === "disagreements") {
      const active = cells.filter((c) => c.status !== "unsupported");
      const statuses = new Set(active.map((c) => c.status));
      if (statuses.size <= 1 && !statuses.has("differs")) return false;
    }
    if (state.vecSearch) {
      const q = state.vecSearch.toLowerCase();
      const hay = [
        vec.id,
        vec.key,
        vec.description,
        vec.task,
        vec.section,
        ...cells.map((c) => (c.reason || "") + " " + (c.finding_rule || "")),
      ].join(" ").toLowerCase();
      if (!hay.includes(q)) return false;
    }
    return true;
  }

  function renderVectorMatrixTable() {
    const report = state.vecReport;
    const table = $("vec-matrix-table");
    const vectors = (report && report.vectors) || [];
    const cols = collectMatrixColumns(vectors);
    const filtered = vectors.filter(rowMatchesFilters);

    $("vec-row-count").textContent = filtered.length + " / " + vectors.length + " vectors";

    if (!cols.length) {
      table.innerHTML = '<tbody><tr><td class="muted" style="padding:18px">No project cells recorded in this report.</td></tr></tbody>';
      return;
    }

    let thead = '<thead><tr><th class="col-vector">Vector</th>';
    cols.forEach((col) => {
      thead += "<th>" + escapeHtml(col) + "</th>";
    });
    thead += "</tr></thead>";

    let tbody = "<tbody>";
    if (!filtered.length) {
      tbody += '<tr><td colspan="' + (cols.length + 1) + '" class="muted" style="padding:20px;text-align:center">No vectors match the current filters.</td></tr>';
    } else {
      filtered.forEach((vec) => {
        const subParts = [vec.section];
        if (vec.task) subParts.push("task:" + vec.task);
        if (vec.expected) subParts.push("expect:" + vec.expected);
        tbody += "<tr>";
        tbody +=
          '<td class="col-vector">' +
          '<div class="vec-cell-head">' +
          '<span class="vec-id">' + escapeHtml(vec.id) + "</span>" +
          '<span class="vec-desc" title="' + escapeHtml(vec.description) + '">' + escapeHtml(vec.description) + "</span>" +
          "</div>" +
          '<div class="vec-sub">' + escapeHtml(subParts.join(" | ")) + "</div>" +
          "</td>";

        cols.forEach((col) => {
          const cell = (vec.cells || {})[col];
          if (!cell) {
            tbody += '<td class="matrix-cell"><span class="muted">-</span></td>';
            return;
          }
          const st = cell.status || "unsupported";
          const title = (cell.reason || st);
          tbody +=
            '<td class="matrix-cell">' +
            '<button type="button" class="status-pill-btn st-' + escapeHtml(st) + '" ' +
            'data-vec-id="' + escapeHtml(vec.id) + '" data-col="' + escapeHtml(col) + '" ' +
            'title="' + escapeHtml(title) + '">' +
            escapeHtml(st) +
            "</button></td>";
        });
        tbody += "</tr>";
      });
    }
    tbody += "</tbody>";
    table.innerHTML = thead + tbody;

    table.querySelectorAll(".status-pill-btn").forEach((btn) => {
      btn.onclick = () => {
        const vid = btn.dataset.vecId;
        const col = btn.dataset.col;
        const vec = vectors.find((v) => v.id === vid);
        if (!vec) return;
        openCellInspector(vec, col, (vec.cells || {})[col], null);
      };
    });
  }

  function renderPsbtInspectorHtml(data) {
    if (data.kind === "tx") {
      return (
        '<div class="preview-box">' +
        '<div class="card-header">' +
        '<span class="mono muted">Transaction: ' + escapeHtml(data.source || "") + " (" + escapeHtml(data.bytes) + " bytes)</span>" +
        '<button type="button" class="btn btn-secondary btn-xs js-copy-raw">Copy Hex</button>' +
        "</div>" +
        '<pre class="code-block mt-xs">' + escapeHtml(data.hex || "") + "</pre>" +
        "</div>"
      );
    }

    const renderMapTable = (title, entries) => {
      if (!entries || !entries.length) {
        return '<div class="mt-xs"><strong>' + escapeHtml(title) + '</strong> <span class="muted">(empty)</span></div>';
      }
      return (
        '<details class="mt-xs" open>' +
        "<summary><strong>" + escapeHtml(title) + "</strong> (" + entries.length + " fields)</summary>" +
        '<table class="data-table mt-xs"><thead><tr><th>Field</th><th>Type</th><th>Key Data</th><th>Value</th></tr></thead><tbody>' +
        entries.map((e) => (
          "<tr>" +
          '<td class="mono">' + escapeHtml(e.field) + "</td>" +
          '<td class="mono">' + escapeHtml(e.key_type) + "</td>" +
          '<td class="mono">' + escapeHtml(e.key_data || "-") + "</td>" +
          '<td class="mono" style="word-break:break-all">' + escapeHtml(e.value_hex || "") + "</td>" +
          "</tr>"
        )).join("") +
        "</tbody></table></details>"
      );
    };

    let html =
      '<div class="preview-box">' +
      '<div class="card-header">' +
      '<span class="mono muted">' + escapeHtml(data.source || "PSBT") + " (" + escapeHtml(data.bytes) + " bytes)</span>" +
      '<div class="row-actions">' +
      '<button type="button" class="btn btn-secondary btn-xs js-copy-raw">Copy Base64</button>' +
      "</div>" +
      "</div>" +
      '<pre class="code-block mt-xs" style="max-height:110px;overflow:auto;word-break:break-all">' + escapeHtml(data.base64 || "") + "</pre>";

    if (!data.parsed) {
      html += '<div class="error-box mt-xs">PSBTv2 parse error: ' + escapeHtml(data.parse_error || "invalid PSBT") + "</div>";
    } else {
      html += renderMapTable("Global Map", data.globals || []);
      (data.inputs || []).forEach((inp, idx) => {
        html += renderMapTable("Input [" + idx + "]", inp);
      });
      (data.outputs || []).forEach((out, idx) => {
        html += renderMapTable("Output [" + idx + "]", out);
      });
    }
    html += "</div>";
    return html;
  }

  async function loadPsbtInto(container, url) {
    container.classList.remove("hidden");
    container.innerHTML = '<div class="muted mt-xs">Loading PSBT...</div>';
    try {
      const data = await apiGet(url);
      container.innerHTML = renderPsbtInspectorHtml(data);
      const copyBtn = container.querySelector(".js-copy-raw");
      if (copyBtn) {
        copyBtn.onclick = async () => {
          const text = data.kind === "tx" ? (data.hex || "") : (data.base64 || "");
          const ok = await copyText(text);
          showToast(ok ? (data.kind === "tx" ? "Copied tx hex" : "Copied PSBT base64") : "Copy failed", ok ? "success" : "error");
        };
      }
    } catch (err) {
      container.innerHTML = '<div class="error-box mt-xs">' + escapeHtml(err.message) + "</div>";
    }
  }

  function openCellInspector(vec, colKey, cell, compChange) {
    state.inspectorContext = { vec, colKey, cell };
    $("inspector-title").textContent = (vec.id || "Vector") + " | " + colKey;
    $("inspector-subtitle").textContent = (cell && cell.role ? "role: " + cell.role : "") +
      (cell && cell.operation ? " | op: " + cell.operation : "");

    const body = $("inspector-body");
    const st = (cell && cell.status) || "unknown";
    const allRules = [
      ...((vec && vec.rule_ids) || []),
      ...((cell && cell.rule_ids) || []),
    ];
    const uniqueRules = Array.from(new Set(allRules));

    let html =
      '<div class="kv-grid">' +
      '<div class="kv-k">Status</div><div class="kv-v"><span class="badge badge-' + escapeHtml(st) + '">' + escapeHtml(st) + "</span>" +
      (cell && cell.finding_rule ? (' <span class="badge badge-known">rule: ' + escapeHtml(cell.finding_rule) + "</span>") : "") +
      "</div>" +
      '<div class="kv-k">Description</div><div class="kv-v">' + escapeHtml(vec.description || "") + "</div>" +
      '<div class="kv-k">Section / Task</div><div class="kv-v mono">' + escapeHtml((vec.section || "") + (vec.task ? " / " + vec.task : "")) + "</div>" +
      '<div class="kv-k">Expected</div><div class="kv-v mono">' + escapeHtml(vec.expected || "n/a") + "</div>" +
      '<div class="kv-k">Key</div><div class="kv-v mono">' + escapeHtml(vec.key || "") + "</div>" +
      (vec.psbt_sha256 ? ('<div class="kv-k">PSBT SHA-256</div><div class="kv-v mono">' + escapeHtml(vec.psbt_sha256) + "</div>") : "") +
      (uniqueRules.length ? ('<div class="kv-k">Rule IDs</div><div class="kv-v">' + uniqueRules.map((r) => '<span class="badge badge-info">' + escapeHtml(r) + "</span> ").join("") + "</div>") : "") +
      (cell && cell.artifact ? ('<div class="kv-k">Artifact</div><div class="kv-v mono">' + escapeHtml(cell.artifact) + "</div>") : "") +
      "</div>";

    if (compChange) {
      html +=
        '<div><h4>Comparison Transition</h4>' +
        '<pre class="code-block">' +
        escapeHtml(
          "classification: " + compChange.classification + "\n" +
          "transition:     " + compChange.before_status + " -> " + compChange.after_status + "\n" +
          "before_reason:  " + (compChange.before_reason || "(none)") + "\n" +
          "after_reason:   " + (compChange.after_reason || "(none)")
        ) +
        "</pre></div>";
    }

    html +=
      '<div><h4>Reason</h4><pre class="code-block">' +
      escapeHtml((cell && cell.reason) || "(no reason recorded)") +
      "</pre></div>";

    const diffs = (cell && cell.differences) || [];
    if (diffs.length) {
      html +=
        '<div><h4>Differences (' + diffs.length + ')</h4><pre class="code-block">' +
        escapeHtml(diffs.join("\n")) +
        "</pre></div>";
    }

    const votes = (cell && cell.votes) || [];
    if (votes.length) {
      html +=
        '<div><h4>Judge Votes</h4>' +
        '<table class="data-table"><thead><tr><th>Judge</th><th>Verdict</th><th>Rule IDs</th><th>Reason</th></tr></thead><tbody>' +
        votes.map((v) => {
          const rids = (v.rule_ids || []).map((r) => '<span class="badge badge-info">' + escapeHtml(r) + "</span>").join(" ") || "-";
          return (
            "<tr>" +
            '<td class="mono">' + escapeHtml(v.judge) + "</td>" +
            '<td><span class="badge badge-' + escapeHtml(v.verdict === "accept" ? "pass" : v.verdict === "reject" ? "fail" : "unsupported") + '">' + escapeHtml(v.verdict) + "</span></td>" +
            "<td>" + rids + "</td>" +
            '<td class="mono">' + escapeHtml(v.reason || "") + "</td>" +
            "</tr>"
          );
        }).join("") +
        "</tbody></table></div>";
    }

    const runId = state.vecReport && state.vecReport.run_id;
    if (runId && (vec.id || (cell && cell.artifact))) {
      html +=
        '<div class="mt-sm">' +
        '<div class="card-header"><h4>PSBT Inspector</h4><div class="row-actions">' +
        (vec.id ? '<button type="button" id="cell-inspect-input-psbt" class="btn btn-secondary btn-xs">Inspect Input PSBT</button>' : "") +
        (cell && cell.artifact ? '<button type="button" id="cell-inspect-artifact-psbt" class="btn btn-secondary btn-xs">Inspect Output Artifact</button>' : "") +
        '</div></div>' +
        '<div id="cell-psbt-container" class="hidden"></div>' +
        "</div>";
    }

    body.innerHTML = html;
    const psbtBox = $("cell-psbt-container");
    if (runId && psbtBox) {
      const inBtn = $("cell-inspect-input-psbt");
      if (inBtn) {
        inBtn.onclick = () => loadPsbtInto(
          psbtBox,
          "/api/runs/" + encodeURIComponent(runId) + "/psbt?vector_id=" + encodeURIComponent(vec.id)
        );
      }
      const outBtn = $("cell-inspect-artifact-psbt");
      if (outBtn) {
        outBtn.onclick = () => loadPsbtInto(
          psbtBox,
          "/api/runs/" + encodeURIComponent(runId) + "/psbt?path=" + encodeURIComponent(cell.artifact)
        );
      }
    }

    $("inspector-copy-md").disabled = !(state.vecReport && state.vecReport.schema === "sp-interop.vector-matrix/1" && vec.id);
    $("inspector-backdrop").classList.remove("hidden");
    $("cell-inspector").classList.remove("hidden");
  }

  function closeCellInspector() {
    $("inspector-backdrop").classList.add("hidden");
    $("cell-inspector").classList.add("hidden");
    state.inspectorContext = null;
  }

  async function fetchReportMarkdown(vectorId) {
    if (!state.vecReport) throw new Error("No vector report selected");
    let url = "/api/runs/" + encodeURIComponent(state.vecReport.run_id) + "/markdown";
    if (vectorId) url += "?vector=" + encodeURIComponent(vectorId);
    return await apiGet(url);
  }

  // ---------------------------------------------------------------------------
  // TAB 2: INTEROP
  // ---------------------------------------------------------------------------

  function setInteropMode(mode) {
    state.interopMode = mode;
    document.querySelectorAll("[data-interop-mode]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.interopMode === mode);
    });
    $("interop-gate-form").classList.toggle("hidden", mode !== "gate");
    $("interop-custom-form").classList.toggle("hidden", mode !== "custom");
  }

  function bindChainSegmented(containerId, stateKey) {
    const el = $(containerId);
    el.querySelectorAll(".seg-btn").forEach((btn) => {
      btn.onclick = () => {
        state[stateKey] = btn.dataset.chain;
        el.querySelectorAll(".seg-btn").forEach((b) => b.classList.toggle("active", b === btn));
      };
    });
  }

  async function runGateAction(dryRun) {
    const project = $("gate-project-select").value;
    if (!project) {
      showToast("Select a project first", "error");
      return;
    }
    const payload = {
      project,
      budget: $("gate-budget-input").value.trim() || "10m",
      chain: state.gateChain,
      spend: $("gate-spend-toggle").checked,
      dry_run: Boolean(dryRun),
      allow_dirty: state.allowDirty,
    };
    try {
      const { data: job } = await apiPost("/api/interop/gate", payload);
      attachJobStream(job, async (done) => {
        if (dryRun) {
          renderGatePreview(done.result, done.stderr);
          return;
        }
        await loadRuns(false);
        if (done.report_run_id) {
          await openInteropRun(done.report_run_id);
        } else {
          const iRuns = interopRunsList();
          if (iRuns.length) await openInteropRun(iRuns[0].run_id);
        }
      });
    } catch (err) {
      showToast("Gate launch failed: " + err.message, "error");
    }
  }

  function renderGatePreview(result, stderr) {
    const box = $("gate-preview-box");
    box.classList.remove("hidden");
    if (!result || !Array.isArray(result.cases)) {
      box.innerHTML = '<div class="error-box">' + escapeHtml(stderr || "No preview output returned.") + "</div>";
      return;
    }
    const cases = result.cases;
    const gaps = result.gaps || [];
    let html = "<strong>Preview for " + escapeHtml(result.project) + ": " + cases.length + " pairwise cases</strong>";
    if (cases.length) {
      html += '<ul class="diff-list mt-xs">' + cases.map((c) => {
        const parts = (c.participants || []).map((p) => p.provider).join(", ");
        return "<li>" + escapeHtml(c.id + " (coord=" + c.coordinator + ", signers=" + parts + ", fin=" + c.finalizer + (c.spend ? ", spend=" + c.spend.provider : "") + ")") + "</li>";
      }).join("") + "</ul>";
    }
    if (gaps.length) {
      html += '<div class="muted mt-xs">Coverage gaps: ' + gaps.map((g) => escapeHtml(g.provider + " (" + (g.reason || "missing") + ")")).join(", ") + "</div>";
    }
    box.innerHTML = html;
  }

  async function runSelectedCaseAction() {
    const casePath = $("interop-case-select").value;
    if (!casePath) {
      showToast("Select a case YAML first", "error");
      return;
    }
    try {
      const { data: job } = await apiPost("/api/interop/run", {
        case_path: casePath,
        chain: state.caseChain,
        allow_dirty: state.allowDirty,
      });
      attachJobStream(job, async (done) => {
        await loadRuns(false);
        if (done.report_run_id) await openInteropRun(done.report_run_id);
      });
    } catch (err) {
      showToast("Failed to run case: " + err.message, "error");
    }
  }

  async function runCustomChainAction() {
    const coordinator = $("chain-coordinator").value;
    if (!coordinator) {
      showToast("Select a coordinator", "error");
      return;
    }
    if (!state.customSigners.length) {
      showToast("Add at least one signer", "error");
      return;
    }
    const receivers = Array.from($("chain-receivers-list").querySelectorAll("input:checked")).map((i) => i.value);
    const payload = {
      coordinator,
      signers: state.customSigners.slice(),
      resolver: $("chain-resolver").value || undefined,
      finalizer: $("chain-finalizer").value || undefined,
      extractor: $("chain-extractor").value || undefined,
      receivers,
      spend: $("chain-spend").value || undefined,
      input_type: $("chain-input-type").value,
      mode: $("chain-mode").value,
      chain: state.customChain,
      allow_dirty: state.allowDirty,
    };
    try {
      const { data: job } = await apiPost("/api/interop/run", payload);
      attachJobStream(job, async (done) => {
        await loadRuns(false);
        if (done.report_run_id) await openInteropRun(done.report_run_id);
      });
    } catch (err) {
      showToast("Failed to run custom chain: " + err.message, "error");
    }
  }

  async function openInteropRun(runId) {
    if (!runId) return;
    try {
      const report = await apiGet("/api/runs/" + encodeURIComponent(runId));
      state.interopReport = report;
      const cases = report.cases || [];
      state.selectedCaseId = cases.length ? cases[0].id : null;
      state.selectedHopN = null;
      const sel = $("interop-run-select");
      if (sel.value !== runId) sel.value = runId;
      renderInteropReport();
    } catch (err) {
      showToast("Failed to load interop run: " + err.message, "error");
    }
  }

  function renderInteropReport() {
    const report = state.interopReport;
    const emptyEl = $("interop-empty-state");
    const overviewEl = $("interop-overview-card");
    const wsEl = $("interop-workspace");

    if (!report) {
      emptyEl.classList.remove("hidden");
      overviewEl.classList.add("hidden");
      wsEl.classList.add("hidden");
      return;
    }

    emptyEl.classList.add("hidden");
    overviewEl.classList.remove("hidden");
    wsEl.classList.remove("hidden");

    const ov = report.overview || {};
    const buckets = ov.cases || {};
    const gt = ov.ground_truth || {};
    const verdict = ov.verdict || (report.exit_code === 0 ? "explained" : "new");
    const verdictBadge = verdict === "explained"
      ? '<span class="badge badge-pass">All findings explained</span>'
      : '<span class="badge badge-fail">New findings need review</span>';
    const exitBadge = report.exit_code === 0
      ? '<span class="badge badge-pass">Exit 0</span>'
      : '<span class="badge badge-fail">Exit ' + escapeHtml(report.exit_code) + "</span>";

    const causes = ov.causes || [];
    const causesHtml = causes.length
      ? '<div class="mt-sm"><strong>Root Causes (' + causes.length + ')</strong><div class="change-list mt-xs">' +
        causes.map((c) => {
          const bCls = c.status === "new" ? "badge-fail" : "badge-known";
          return (
            '<div class="change-row" style="grid-template-columns:84px 120px minmax(0,1fr);cursor:default">' +
            '<span class="badge ' + bCls + '">' + escapeHtml(c.status || "finding") + "</span>" +
            '<span class="mono">' + escapeHtml((c.cases || []).length + " case(s)") + "</span>" +
            '<span class="change-desc" title="' + escapeHtml(c.detail || c.title) + '">' + escapeHtml(c.title || c.detail) + "</span>" +
            "</div>"
          );
        }).join("") +
        "</div></div>"
      : "";

    overviewEl.innerHTML =
      '<div class="summary-top">' +
      '<div class="summary-meta">' +
      verdictBadge +
      exitBadge +
      '<span class="mono">' + escapeHtml(report.run_id) + "</span>" +
      '<span class="badge badge-info">' + escapeHtml(report.mode_label || report.mode || "interop") + "</span>" +
      '<span class="badge badge-unsupported">backend: ' + escapeHtml(report.backend || "offline") + "</span>" +
      '<span class="muted">' + escapeHtml(formatTime(report.started)) + "</span>" +
      "</div>" +
      '<div class="project-pills">' +
      '<span class="badge badge-clean">clean: ' + (buckets.clean || 0) + "</span>" +
      '<span class="badge badge-known">known: ' + (buckets.known || 0) + "</span>" +
      '<span class="badge badge-stopped">stopped: ' + (buckets.stopped || 0) + "</span>" +
      '<span class="badge badge-new">new: ' + (buckets.new || 0) + "</span>" +
      "</div>" +
      "</div>" +
      '<div class="ground-truth-grid">' +
      '<div class="gt-box"><div class="gt-label">Script Valid (tx-verify)</div><div class="gt-val">' + (gt.script_valid || 0) + " / " + (gt.script_total || 0) + "</div></div>" +
      '<div class="gt-box"><div class="gt-label">Receivers Found</div><div class="gt-val">' + (gt.found || 0) + " / " + (gt.found_expected || 0) + "</div></div>" +
      '<div class="gt-box"><div class="gt-label">BIP-376 Spend</div><div class="gt-val">' + (gt.spend_attempted ? ((gt.spent || 0) + " / " + gt.spend_attempted) : "not in run") + "</div></div>" +
      '<div class="gt-box"><div class="gt-label">Mempool / Mined</div><div class="gt-val">' + (gt.regtest_cases ? ((gt.mempool || 0) + " mempool / " + (gt.mined || 0) + " mined") : "offline") + "</div></div>" +
      "</div>" +
      causesHtml;

    renderInteropCaseList();
    renderSelectedInteropCase();
  }

  function renderInteropCaseList() {
    const cases = (state.interopReport && state.interopReport.cases) || [];
    $("interop-case-count").textContent = cases.length + " total";
    const listEl = $("interop-case-list");
    listEl.innerHTML = cases.map((c) => {
      const active = c.id === state.selectedCaseId;
      const stCls = c.status === "clean" ? "badge-clean" : c.status === "error" ? "badge-error" : "badge-known";
      const findingCount = (c.findings || []).length;
      return (
        '<button type="button" class="case-item' + (active ? " active" : "") + '" data-case-id="' + escapeHtml(c.id) + '">' +
        '<div class="case-item-top">' +
        '<span class="case-item-id" title="' + escapeHtml(c.id) + '">' + escapeHtml(c.id) + "</span>" +
        '<span class="badge ' + stCls + '">' + escapeHtml(c.status) + (findingCount ? (" (" + findingCount + ")") : "") + "</span>" +
        "</div>" +
        '<div class="case-item-label" title="' + escapeHtml(c.label || "") + '">' + escapeHtml(c.label || "") + "</div>" +
        "</button>"
      );
    }).join("");

    listEl.querySelectorAll(".case-item").forEach((btn) => {
      btn.onclick = () => {
        state.selectedCaseId = btn.dataset.caseId;
        state.selectedHopN = null;
        renderInteropCaseList();
        renderSelectedInteropCase();
      };
    });
  }

  function renderSelectedInteropCase() {
    const report = state.interopReport;
    const cases = (report && report.cases) || [];
    const c = cases.find((item) => item.id === state.selectedCaseId) || cases[0];
    const detailEl = $("interop-case-detail");
    const hopEl = $("interop-hop-inspector");

    if (!c) {
      detailEl.innerHTML = '<div class="muted">No cases in this report.</div>';
      hopEl.classList.add("hidden");
      return;
    }

    const hops = c.hops || [];
    if (state.selectedHopN === null && hops.length) {
      const failing = hops.find((h) => h.status !== "ok" || (h.invariants && !h.invariants.ok) || (h.votes || []).some((v) => v.verdict === "reject" || v.verdict === "error"));
      state.selectedHopN = failing ? failing.n : hops[0].n;
    }

    const gt = c.ground_truth || c.final || {};
    const script = gt.script || {};
    const receivers = gt.receivers || [];
    const spend = gt.spend;
    const stCls = c.status === "clean" ? "badge-clean" : c.status === "error" ? "badge-error" : "badge-known";

    const rcptSummary = receivers.length
      ? receivers.map((r) => r.provider + ": " + r.verdict + " (" + (r.found || 0) + "/" + (r.expected || 0) + ")").join(", ")
      : "none";

    const hasFindings = Array.isArray(c.findings) && c.findings.length > 0;
    let html =
      '<div class="card-header">' +
      '<div>' +
      '<div class="card-title-group">' +
      '<h3 class="mono">' + escapeHtml(c.id) + "</h3>" +
      '<span class="badge ' + stCls + '">' + escapeHtml(c.status) + "</span>" +
      '<span class="badge badge-unsupported">' + escapeHtml(c.backend || report.backend || "offline") + "</span>" +
      "</div>" +
      '<div class="muted mt-xs">' + escapeHtml(c.label || "") + "</div>" +
      "</div>" +
      '<div class="row-actions">' +
      '<button type="button" id="case-replay-btn" class="btn btn-secondary btn-xs js-job-btn">Replay</button>' +
      '<button type="button" id="case-replay-regtest-btn" class="btn btn-ghost btn-xs js-job-btn">Replay (Regtest)</button>' +
      '<button type="button" id="case-export-finding-btn" class="btn btn-secondary btn-xs"' +
      (hasFindings ? "" : ' disabled title="No findings to export"') +
      ">Export Finding (BIP Vector)</button>" +
      '<div class="promote-inline">' +
      '<input type="text" id="case-promote-name" class="mono" value="' + escapeHtml(c.id) + '" placeholder="pinned name">' +
      '<button type="button" id="case-promote-btn" class="btn btn-secondary btn-xs">Promote</button>' +
      "</div>" +
      "</div>" +
      "</div>" +
      '<div id="case-export-preview" class="hidden mt-sm"></div>';

    html +=
      '<div class="ground-truth-grid">' +
      '<div class="gt-box"><div class="gt-label">Script Verification</div><div class="gt-val">' +
      '<span class="badge badge-' + escapeHtml(script.verdict === "valid" ? "valid" : script.verdict === "invalid" ? "invalid" : "skipped") + '">' +
      escapeHtml(script.verdict || "n/a") + "</span>" +
      (script.reason ? (' <span class="muted">' + escapeHtml(script.reason) + "</span>") : "") +
      "</div></div>" +
      '<div class="gt-box"><div class="gt-label">Receivers</div><div class="gt-val">' + escapeHtml(rcptSummary) + "</div></div>" +
      '<div class="gt-box"><div class="gt-label">BIP-376 Spend</div><div class="gt-val">' +
      escapeHtml(spend ? (spend.verdict + (spend.reason ? " (" + spend.reason + ")" : "")) : "not configured") +
      "</div></div>" +
      '<div class="gt-box"><div class="gt-label">Txid / Chain</div><div class="gt-val">' +
      escapeHtml(gt.txid ? shortRev(gt.txid) : "none") +
      (gt.mempool !== null && gt.mempool !== undefined ? (" | mempool:" + gt.mempool + " mined:" + gt.mined) : "") +
      "</div></div>" +
      "</div>";

    // Hop table
    html +=
      '<div class="table-scroll mt-sm">' +
      '<table class="data-table">' +
      '<thead><tr><th>#</th><th>Role</th><th>Provider</th><th>Status</th><th>Invariants</th><th>Judge Votes</th></tr></thead>' +
      "<tbody>" +
      hops.map((h) => {
        const selected = h.n === state.selectedHopN;
        const hCls = h.status === "ok" ? "badge-ok" : h.status === "skipped" ? "badge-skipped" : "badge-fail";
        const invOk = !h.invariants || h.invariants.ok;
        const invText = invOk ? "ok" : ((h.invariants.failures || []).length + " fail");
        const votes = h.votes || [];
        const voteBadges = votes.length
          ? votes.map((v) => {
              const vc = v.verdict === "accept" ? "badge-pass" : v.verdict === "reject" ? "badge-fail" : v.verdict === "error" ? "badge-error" : "badge-unsupported";
              return '<span class="badge ' + vc + '">' + escapeHtml(v.judge + ":" + v.verdict) + "</span>";
            }).join(" ")
          : '<span class="muted">-</span>';
        const spendTag = h.phase === "spend" ? ' <span class="badge badge-info">spend</span>' : "";
        return (
          '<tr class="clickable' + (selected ? " selected" : "") + '" data-hop-n="' + escapeHtml(h.n) + '">' +
          '<td class="mono">' + escapeHtml(h.n) + "</td>" +
          '<td class="mono">' + escapeHtml(h.role) + spendTag + "</td>" +
          '<td class="mono">' + escapeHtml(h.provider) + "</td>" +
          '<td><span class="badge ' + hCls + '">' + escapeHtml(h.status) + "</span></td>" +
          '<td><span class="badge ' + (invOk ? "badge-ok" : "badge-fail") + '">' + escapeHtml(invText) + "</span></td>" +
          '<td><div class="role-list">' + voteBadges + "</div></td>" +
          "</tr>"
        );
      }).join("") +
      "</tbody></table></div>";

    detailEl.innerHTML = html;

    const replayFn = async (chainOverride) => {
      try {
        const { data: job } = await apiPost("/api/interop/replay", {
          run_id: report.run_id,
          case_id: c.id,
          chain: chainOverride || undefined,
          allow_dirty: state.allowDirty,
        });
        attachJobStream(job, async (done) => {
          await loadRuns(false);
          if (done.report_run_id) await openInteropRun(done.report_run_id);
        });
      } catch (err) {
        showToast("Replay failed: " + err.message, "error");
      }
    };

    $("case-replay-btn").onclick = () => replayFn(null);
    $("case-replay-regtest-btn").onclick = () => replayFn("regtest");
    $("case-export-finding-btn").onclick = async () => {
      const box = $("case-export-preview");
      try {
        const { data } = await apiPost("/api/interop/export-finding", {
          run_id: report.run_id,
          case_id: c.id,
          format: "bip-vector",
        });
        const rendered = data.json || (JSON.stringify(data.entry, null, 2) + "\n");
        box.classList.remove("hidden");
        box.innerHTML =
          '<div class="preview-box">' +
          '<div class="card-header">' +
          '<span class="mono muted">BIP-375 Candidate Vector (' + escapeHtml(c.id) + ")</span>" +
          '<div class="row-actions">' +
          '<button type="button" id="case-export-copy-btn" class="btn btn-secondary btn-xs">Copy JSON</button>' +
          '<button type="button" id="case-export-dl-btn" class="btn btn-primary btn-xs">Download JSON</button>' +
          '<button type="button" id="case-export-close-btn" class="btn btn-ghost btn-xs">Close</button>' +
          "</div>" +
          "</div>" +
          '<pre class="code-block mt-xs" style="max-height:240px;overflow:auto">' + escapeHtml(rendered) + "</pre>" +
          "</div>";
        $("case-export-copy-btn").onclick = async () => {
          const ok = await copyText(rendered);
          showToast(ok ? "Copied BIP vector JSON" : "Copy failed", ok ? "success" : "error");
        };
        $("case-export-dl-btn").onclick = () => {
          downloadText(c.id + ".bip375-vector.json", rendered, "application/json;charset=utf-8");
          showToast("Downloaded " + c.id + ".bip375-vector.json", "success");
        };
        $("case-export-close-btn").onclick = () => {
          box.classList.add("hidden");
          box.innerHTML = "";
        };
      } catch (err) {
        showToast("Export failed: " + err.message, "error");
      }
    };
    $("case-promote-btn").onclick = async () => {
      const name = $("case-promote-name").value.trim();
      try {
        const { data } = await apiPost("/api/interop/promote", {
          run_id: report.run_id,
          case_id: c.id,
          name: name || undefined,
        });
        showToast("Promoted case to " + (data.path || name), "success");
        await loadInteropCases();
      } catch (err) {
        showToast("Promote failed: " + err.message, "error");
      }
    };

    detailEl.querySelectorAll("[data-hop-n]").forEach((row) => {
      row.onclick = () => {
        state.selectedHopN = Number(row.dataset.hopN);
        renderSelectedInteropCase();
      };
    });

    const selectedHop = hops.find((h) => h.n === state.selectedHopN);
    renderHopInspector(selectedHop, report.run_id, c.id);
  }

  function formatDiffEntry(item) {
    if (typeof item === "string") return item;
    if (!item || typeof item !== "object") return String(item);
    const scope = item.scope || "map";
    const idx = (item.index !== null && item.index !== undefined) ? ("[" + item.index + "]") : "";
    const field = item.field || item.key_hex || "";
    let extra = "";
    if (item.before_hex && item.after_hex) {
      extra = " (" + shortRev(item.before_hex) + " -> " + shortRev(item.after_hex) + ")";
    } else if (item.after_hex) {
      extra = " (" + shortRev(item.after_hex) + ")";
    } else if (item.before_hex) {
      extra = " (" + shortRev(item.before_hex) + ")";
    }
    return scope + idx + " " + field + extra;
  }

  function renderHopInspector(hop, runId, caseId) {
    const el = $("interop-hop-inspector");
    if (!hop) {
      el.classList.add("hidden");
      return;
    }
    el.classList.remove("hidden");

    const diff = hop.psbt_diff || { added: [], removed: [], modified: [] };
    const added = diff.added || [];
    const removed = diff.removed || [];
    const modified = diff.modified || [];
    const invFailures = (hop.invariants && hop.invariants.failures) || [];
    const votes = hop.votes || [];

    const renderDiffList = (items) => {
      if (!items.length) return '<div class="muted">None</div>';
      return '<ul class="diff-list">' + items.map((i) => "<li>" + escapeHtml(formatDiffEntry(i)) + "</li>").join("") + "</ul>";
    };

    const inspectLabel = hop.artifact && hop.artifact.endsWith(".tx") ? "Inspect Tx" : "Inspect PSBT";
    let html =
      '<div class="card-header">' +
      '<div class="card-title-group">' +
      '<h3>Hop #' + escapeHtml(hop.n) + ": " + escapeHtml(hop.role) + " (" + escapeHtml(hop.provider) + ")</h3>" +
      '<span class="mono muted">' + escapeHtml((hop.operation || "") + (hop.stage ? " | stage:" + hop.stage : "")) + "</span>" +
      "</div>" +
      '<div class="row-actions">' +
      (hop.artifact ? ('<span class="mono muted">' + escapeHtml(hop.artifact) + "</span>") : "") +
      (hop.artifact && runId && caseId
        ? ('<button type="button" id="hop-inspect-psbt-btn" class="btn btn-secondary btn-xs">' + inspectLabel + "</button>")
        : "") +
      "</div>" +
      "</div>" +
      '<div id="hop-psbt-container" class="hidden mt-sm"></div>';

    if (hop.reason) {
      html += '<div class="error-box mt-sm">' + escapeHtml(hop.reason) + "</div>";
    }
    if (invFailures.length) {
      html += '<div class="error-box mt-sm">Invariant failures:\n' + escapeHtml(invFailures.join("\n")) + "</div>";
    }

    html +=
      '<div class="diff-columns">' +
      '<div class="diff-col"><h4>PSBT Added (' + added.length + ")</h4>" + renderDiffList(added) + "</div>" +
      '<div class="diff-col"><h4>PSBT Removed (' + removed.length + ")</h4>" + renderDiffList(removed) + "</div>" +
      '<div class="diff-col"><h4>PSBT Modified (' + modified.length + ")</h4>" + renderDiffList(modified) + "</div>" +
      "</div>";

    html += '<div class="mt-sm"><h4>Judge Votes (' + votes.length + ")</h4>";
    if (!votes.length) {
      html += '<div class="muted mt-xs">No judge votes recorded on this hop.</div>';
    } else {
      html +=
        '<table class="data-table mt-xs"><thead><tr><th>Judge</th><th>Verdict</th><th>Rule IDs</th><th>Reason</th></tr></thead><tbody>' +
        votes.map((v) => {
          const vc = v.verdict === "accept" ? "badge-pass" : v.verdict === "reject" ? "badge-fail" : v.verdict === "error" ? "badge-error" : "badge-unsupported";
          const rids = (v.rule_ids || []).map((r) => '<span class="badge badge-info">' + escapeHtml(r) + "</span>").join(" ") || "-";
          return (
            "<tr>" +
            '<td class="mono">' + escapeHtml(v.judge) + "</td>" +
            '<td><span class="badge ' + vc + '">' + escapeHtml(v.verdict) + "</span></td>" +
            "<td>" + rids + "</td>" +
            '<td class="mono">' + escapeHtml(v.reason || "") + "</td>" +
            "</tr>"
          );
        }).join("") +
        "</tbody></table>";
    }
    html += "</div>";

    el.innerHTML = html;
    const hopInspectBtn = $("hop-inspect-psbt-btn");
    const hopPsbtBox = $("hop-psbt-container");
    if (hopInspectBtn && hopPsbtBox && runId && caseId && hop.artifact) {
      hopInspectBtn.onclick = () => loadPsbtInto(
        hopPsbtBox,
        "/api/runs/" + encodeURIComponent(runId) + "/psbt?case=" + encodeURIComponent(caseId) + "&artifact=" + encodeURIComponent(hop.artifact)
      );
    }
  }

  // ---------------------------------------------------------------------------
  // TAB 3: PROJECTS
  // ---------------------------------------------------------------------------

  function formatScoreSpans(counts, opts) {
    const o = opts || {};
    const c = counts || {};
    const p = c.pass || 0;
    const f = c.fail || 0;
    const d = c.differs || 0;
    const u = c.unsupported || 0;
    const e = c.error || 0;
    return (
      '<span class="stat-pass" title="Pass">P:' + p + "</span>" +
      '<span class="stat-fail" title="Fail">F:' + f + "</span>" +
      '<span class="stat-differs" title="Differs">D:' + d + "</span>" +
      (o.omitUnsupportedZero && u === 0 ? "" : ('<span class="stat-unsupported" title="Unsupported">U:' + u + "</span>")) +
      (e > 0 ? ('<span class="stat-error" title="Error">E:' + e + "</span>") : "")
    );
  }

  function renderProjectTestPillHtml(projectId, record) {
    if (!record || !record.done) {
      return '<span class="muted">-</span>';
    }
    const done = record.done;
    const res = done.result;
    const counts = res && res.vectors && res.vectors.summary && res.vectors.summary.by_project
      ? res.vectors.summary.by_project[projectId]
      : null;
    if (counts) {
      return (
        '<button type="button" class="project-stat-pill project-stat-pill-btn" data-proj-view-test="' +
        escapeHtml(projectId) +
        '" title="Click to view itemized test results">' +
        formatScoreSpans(counts) +
        "</button>"
      );
    }
    const ok = res ? Boolean(res.ok) : done.exit_code === 0;
    return (
      '<button type="button" class="project-stat-pill project-stat-pill-btn" data-proj-view-test="' +
      escapeHtml(projectId) +
      '" title="Click to view test details">' +
      '<span class="badge ' + (ok ? "badge-pass" : "badge-fail") + '">' +
      (ok ? "Passed" : "Failed") +
      "</span></button>"
    );
  }

  // Mirrors the CLI's _relation in provenance.py.
  function provenanceRelation(block) {
    if (block.matches_local) return "matches local";
    if (block.ahead == null) {
      return block.matches_local === false ? "differs from local; not fetched" : "no local revision";
    }
    return "local " + block.ahead + " ahead, " + block.behind + " behind";
  }

  function provenanceRelationBadge(block) {
    return '<span class="badge ' + (block.matches_local ? "badge-ok" : "badge-differs") + '">' +
      escapeHtml(provenanceRelation(block)) + "</span>";
  }

  function renderProvenanceHtml(prov) {
    if (!prov) return "";
    const local = prov.local || {};
    const lines = [
      '<div class="mono"><span class="muted">local</span> ' + escapeHtml(local.ref || "detached") +
      " @ " + escapeHtml((local.revision || "-").slice(0, 8)) + "</div>",
    ];

    const br = prov.branch;
    let brHtml;
    if (!br) {
      brHtml = '<span class="muted">none (set track.branch in interop.yaml)</span>';
    } else if (br.error) {
      brHtml = escapeHtml(br.spec) + ' <span class="badge badge-error" title="' + escapeHtml(br.error) + '">error</span>' +
        '<div class="muted">' + escapeHtml(br.error) + "</div>";
    } else if (!br.exists) {
      brHtml = escapeHtml(br.spec) + ' <span class="badge badge-fail">NOT PUSHED</span>';
    } else {
      brHtml = escapeHtml(br.spec) + " @ " + escapeHtml(br.revision.slice(0, 8)) + " " + provenanceRelationBadge(br);
    }
    lines.push('<div class="mono"><span class="muted">tracked</span> ' + brHtml + "</div>");

    const pr = prov.pr;
    if (pr) {
      const prLabel = pr.url
        ? '<a href="' + escapeHtml(pr.url) + '" target="_blank" rel="noopener">' + escapeHtml(pr.spec) + "</a>"
        : escapeHtml(pr.spec);
      let prHtml;
      if (pr.error) {
        prHtml = prLabel + ' <span class="badge badge-error" title="' + escapeHtml(pr.error) + '">error</span>' +
          '<div class="muted">' + escapeHtml(pr.error) + "</div>";
      } else {
        prHtml = prLabel + ' <span class="badge badge-info">' + escapeHtml(pr.state || "?") + "</span> " +
          escapeHtml(pr.head_ref || "") + " @ " + escapeHtml((pr.revision || "-").slice(0, 8)) +
          '<div><span class="muted">updated ' + escapeHtml((pr.updated_at || "").slice(0, 10)) + "</span> " +
          provenanceRelationBadge(pr) + "</div>";
      }
      lines.push('<div class="mono"><span class="muted">pr</span> ' + prHtml + "</div>");
    }
    return '<div class="prov-block mt-xs">' + lines.join("") + "</div>";
  }

  function renderProjectsTable() {
    const entries = Object.values(state.projects);
    const installedCount = entries.filter((p) => p.installed).length;
    $("projects-summary-count").textContent = installedCount + " / " + entries.length + " installed";

    const tbody = $("projects-tbody");
    tbody.innerHTML = entries.map((p) => {
      const ck = p.checkout || {};
      const tested = p.tested || {};
      const bld = p.build || {};
      const hello = p.hello;

      const installedHtml = p.installed
        ? '<span class="badge badge-pass">Installed</span>' +
          (hello ? ('<div class="mt-xs"><span class="badge ' + (hello.status === "ok" ? "badge-ok" : "badge-fail") + '">hello: ' + escapeHtml(hello.status) + "</span></div>") : "")
        : '<span class="badge badge-fail">Missing</span><div class="muted mt-xs" style="font-size:11px">' + escapeHtml(p.missing_reason || "") + "</div>";

      const rolesHtml = '<div class="role-list">' +
        (p.roles || []).map((r) => '<span class="badge badge-unsupported">' + escapeHtml(r) + "</span>").join("") +
        "</div>";

      let vcsHtml = '<span class="muted">No external checkout</span>';
      if (ck && ck.path) {
        const uncommitted = ck.uncommitted_files || [];
        vcsHtml =
          '<div class="mono">' +
          '<span class="badge badge-info">' + escapeHtml(ck.vcs || "git") + "</span> " +
          escapeHtml(ck.branch || "detached") +
          "</div>" +
          '<div class="mono muted mt-xs">' + escapeHtml(shortRev(ck.head_revision)) +
          (ck.dirty ? (' <span class="badge badge-dirty" title="' + escapeHtml(uncommitted.join("\n")) + '">dirty (' + uncommitted.length + ")</span>") : "") +
          "</div>" +
          renderProvenanceHtml(p.provenance);
      }

      const mismatch = tested.revision_matches_checkout === false;
      const stale = Boolean(bld.stale);
      let testedHtml = '<div class="mono">' + escapeHtml(tested.runs_version || shortRev(tested.runs_revision)) + "</div>";
      if (mismatch) {
        testedHtml += '<div class="mt-xs"><span class="badge badge-mismatch" title="' + escapeHtml(tested.mismatch_reason || "Tested revision differs from checkout HEAD") + '">MISMATCH</span></div>';
      }
      if (stale) {
        const changed = (bld.changed_since_build || []).length;
        testedHtml += '<div class="mt-xs"><span class="badge badge-stale" title="' + escapeHtml(bld.stale_reason || (changed + " file(s) changed since build")) + '">STALE</span></div>';
      }
      if (!mismatch && !stale && tested.runs_revision) {
        testedHtml += '<div class="muted mt-xs" style="font-size:11px">matches checkout</div>';
      }

      const lastTestHtml = renderProjectTestPillHtml(p.id, state.projectTests[p.id]) +
        renderProjectInternalTestPillHtml(p.id, state.projectInternalTests[p.id]);

      const canBuild = Boolean(bld.buildable);
      const canSwitch = Boolean(ck && ck.path);
      const isRunning = state.activeJob && state.activeJob.status === "running";
      // A judge-only project plays no role the vectors score, so it has nothing to test.
      const canTest = (p.roles || []).some((r) => r !== "judge");

      return (
        "<tr>" +
        "<td>" +
        "<div><strong>" + escapeHtml(p.name || p.id) + "</strong></div>" +
        '<div class="mono muted" style="font-size:11px">' + escapeHtml(p.id) + " | " + escapeHtml(p.kind || "") +
        (p.kit ? ' <span class="badge badge-kit">kit</span>' : "") + "</div>" +
        "</td>" +
        "<td>" + installedHtml + "</td>" +
        "<td>" + rolesHtml + "</td>" +
        "<td>" + vcsHtml + "</td>" +
        "<td>" + testedHtml + "</td>" +
        "<td>" + lastTestHtml + "</td>" +
        "<td>" +
        '<div class="row-actions">' +
        (canTest ? ('<button type="button" class="btn btn-primary btn-xs js-job-btn" data-proj-check="' + escapeHtml(p.id) + '"' +
        ' title="External test: drive the BIP-375 vectors through this project\'s provider shim, testing the current branch/commit including dirty edits"' +
        (isRunning ? " disabled" : "") + ">External test</button>") : "") +
        (p.internal_test ? ('<button type="button" class="btn btn-secondary btn-xs js-job-btn" data-proj-internal-test="' + escapeHtml(p.id) + '"' +
          ' title="Internal test: run the project\'s own silent payment tests (Coldcard and Jade against a private simulator)"' +
          (isRunning ? " disabled" : "") + ">Internal test</button>") : "") +
        (canBuild ? ('<button type="button" class="btn btn-secondary btn-xs js-job-btn" data-proj-build="' + escapeHtml(p.id) + '"' + (isRunning ? " disabled" : "") + ">Rebuild</button>") : "") +
        (canSwitch ? ('<button type="button" class="btn btn-ghost btn-xs js-job-btn" data-proj-switch="' + escapeHtml(p.id) + '"' + (isRunning ? " disabled" : "") + ">Switch Rev</button>") : "") +
        "</div>" +
        "</td>" +
        "</tr>"
      );
    }).join("");

    tbody.querySelectorAll("[data-proj-build]").forEach((btn) => {
      btn.onclick = () => triggerProjectBuild(btn.dataset.projBuild);
    });
    tbody.querySelectorAll("[data-proj-switch]").forEach((btn) => {
      btn.onclick = () => openSwitchModal(btn.dataset.projSwitch);
    });
    tbody.querySelectorAll("[data-proj-check]").forEach((btn) => {
      btn.onclick = () => triggerProjectCheck(btn.dataset.projCheck);
    });
    tbody.querySelectorAll("[data-proj-internal-test]").forEach((btn) => {
      btn.onclick = () => triggerProjectInternalTest(btn.dataset.projInternalTest);
    });
    tbody.querySelectorAll("[data-proj-view-internal-test]").forEach((btn) => {
      btn.onclick = () => {
        const pid = btn.dataset.projViewInternalTest;
        const done = state.projectInternalTests[pid];
        if (done) renderProjectInternalTestResult(pid, done);
      };
    });
    tbody.querySelectorAll("[data-proj-view-test]").forEach((btn) => {
      btn.onclick = () => {
        const pid = btn.dataset.projViewTest;
        const rec = state.projectTests[pid];
        if (rec) renderProjectCheckResult(pid, rec.done);
      };
    });
  }

  async function triggerProjectBuild(projectId, onComplete) {
    try {
      const { data: job } = await apiPost("/api/projects/" + encodeURIComponent(projectId) + "/build", {
        allow_dirty: true,
      });
      attachJobStream(job, async (done) => {
        await loadProjects(false);
        if (typeof onComplete === "function") {
          await onComplete(done);
        }
      });
    } catch (err) {
      showToast("Build failed to start: " + err.message, "error");
    }
  }

  async function triggerProjectCheck(projectId) {
    try {
      const { data: job } = await apiPost("/api/projects/" + encodeURIComponent(projectId) + "/check", {
        allow_dirty: true,
      });
      attachJobStream(job, async (done) => {
        const runId = done.report_run_id || (done.result && done.result.vectors && done.result.vectors.run_id) || null;
        state.projectTests[projectId] = { done, runId };
        renderProjectCheckResult(projectId, done);
        await loadProjects(false);
        await loadRuns(false);
      });
    } catch (err) {
      showToast("Project test failed to start: " + err.message, "error");
    }
  }

  // Runs one --all job and files each project's result where its row's own test button would.
  async function triggerProjectsAll(kind, label, record) {
    try {
      const { data: job } = await apiPost("/api/projects/" + kind + "-all", { allow_dirty: true });
      attachJobStream(job, async (done) => {
        const projects = (done.result && done.result.projects) || {};
        const ids = Object.keys(projects);
        ids.forEach((pid) => record(pid, projects[pid], done));
        const failed = ids.filter((pid) => projects[pid].code !== 0);
        if (done.cancelled) showToast(label + " cancelled", "error");
        else if (!ids.length) showToast(label + " produced no results (exit " + done.exit_code + ")", "error");
        else showToast(label + ": " + (ids.length - failed.length) + " of " + ids.length + " passed" +
          (failed.length ? "; failed: " + failed.join(", ") : ""), failed.length ? "error" : "success");
        await loadProjects(false);
        if (kind === "check") await loadRuns(false);
      });
    } catch (err) {
      showToast(label + " failed to start: " + err.message, "error");
    }
  }

  async function triggerProjectInternalTest(projectId) {
    try {
      const { data: job } = await apiPost("/api/projects/" + encodeURIComponent(projectId) + "/internal-test", {
        allow_dirty: true,
      });
      attachJobStream(job, async (done) => {
        state.projectInternalTests[projectId] = done;
        renderProjectInternalTestResult(projectId, done);
        await loadProjects(false);
      });
    } catch (err) {
      showToast("Internal test failed to start: " + err.message, "error");
    }
  }

  function renderProjectInternalTestPillHtml(projectId, done) {
    if (!done) return "";
    const counts = done.result && done.result.counts;
    const label = counts
      ? "internal " + counts.pass + " / " + (counts.pass + counts.fail + counts.error)
      : "internal exit " + done.exit_code;
    return (
      '<div class="mt-xs"><button type="button" class="project-stat-pill project-stat-pill-btn" data-proj-view-internal-test="' +
      escapeHtml(projectId) + '" title="Click to view internal test results">' +
      '<span class="badge ' + (done.exit_code === 0 ? "badge-pass" : "badge-fail") + '">' + escapeHtml(label) + "</span>" +
      "</button></div>"
    );
  }

  function renderProjectInternalTestResult(projectId, done) {
    const box = $("projects-check-result");
    box.classList.remove("hidden");
    const res = done.result || null;
    const displayName = (state.projects[projectId] && state.projects[projectId].name) || projectId;
    const passed = done.exit_code === 0;
    const verdictBadge = done.cancelled
      ? '<span class="badge badge-fail">Cancelled</span>'
      : passed
        ? '<span class="badge badge-pass">Passed</span>'
        : '<span class="badge badge-fail">Failed (exit ' + escapeHtml(done.exit_code) + ")</span>";

    const ck = (res && res.checkout) || {};
    let revisionHtml = "";
    if (ck.head_revision) {
      const uncommitted = ck.uncommitted_files || [];
      revisionHtml =
        '<span class="mono muted" style="font-size:11.5px">' +
        escapeHtml(ck.branch || "detached") + " @ " + escapeHtml(shortRev(ck.head_revision)) +
        (ck.dirty ? (' <span class="badge badge-dirty" title="' + escapeHtml(uncommitted.join("\n")) + '">dirty (' + uncommitted.length + ")</span>") : "") +
        "</span>";
    }

    let bodyHtml = "";
    const problem = (res && res.error) || (!res && !done.cancelled ? (done.stderr || "").trim() : "");
    if (problem) {
      bodyHtml += '<div class="check-warning-banner"><div>' + escapeHtml(problem) + "</div></div>";
    }
    const counts = res && res.counts;
    if (counts) {
      bodyHtml +=
        '<div class="check-score-strip"><span class="check-pass-summary mono">' +
        "passed " + counts.pass + ", failed " + counts.fail + ", errors " + counts.error + ", skipped " + counts.skip +
        "</span></div>";
    }
    const failures = (res && res.failures) || [];
    if (failures.length) {
      bodyHtml +=
        '<div class="check-findings-section">' +
        '<div class="check-findings-header"><h4>Failures <span class="badge badge-fail">' + failures.length + "</span></h4></div>" +
        '<div class="table-scroll"><table class="data-table">' +
        "<thead><tr><th>Test</th><th>Outcome</th><th>Reason</th></tr></thead><tbody>" +
        failures.map((f) =>
          '<tr><td class="mono">' + escapeHtml(f.test) + "</td>" +
          '<td><span class="badge badge-' + escapeHtml(f.outcome) + '">' + escapeHtml(f.outcome) + "</span></td>" +
          '<td><div class="check-finding-reason mono">' + escapeHtml(f.reason || "(no reason recorded)") + "</div></td></tr>"
        ).join("") +
        "</tbody></table></div></div>";
    }

    const rawText = res ? JSON.stringify(res, null, 2) : (done.stderr || done.stdout || "No output");
    const isRunning = state.activeJob && state.activeJob.status === "running";
    box.innerHTML =
      '<div class="card-header">' +
      '<div class="card-title-group">' +
      "<h3>Internal Test: " + escapeHtml(displayName) + "</h3>" +
      verdictBadge +
      revisionHtml +
      "</div>" +
      '<div class="row-actions">' +
      '<button type="button" id="internal-retest-btn" class="btn btn-secondary btn-xs js-job-btn"' + (isRunning ? " disabled" : "") + ">Re-run</button>" +
      '<button type="button" id="internal-toggle-details" class="btn btn-ghost btn-xs">Details</button>' +
      '<button type="button" id="internal-result-close" class="btn btn-ghost btn-xs">Dismiss</button>' +
      "</div>" +
      "</div>" +
      bodyHtml +
      '<pre id="internal-raw-json" class="code-block mt-sm hidden">' + escapeHtml(rawText) + "</pre>";

    $("internal-result-close").onclick = () => box.classList.add("hidden");
    $("internal-retest-btn").onclick = () => triggerProjectInternalTest(projectId);
    const toggleBtn = $("internal-toggle-details");
    const rawBox = $("internal-raw-json");
    toggleBtn.onclick = () => {
      const hidden = rawBox.classList.toggle("hidden");
      toggleBtn.textContent = hidden ? "Details" : "Hide Details";
    };
  }

  async function inspectProjectTestFinding(runId, projectId, vectorId) {
    if (!runId || !vectorId) return;
    try {
      let report = state.vecReport && state.vecReport.run_id === runId ? state.vecReport : null;
      if (!report) {
        report = await apiGet("/api/runs/" + encodeURIComponent(runId));
        state.vecReport = report;
      }
      const vec = (report.vectors || []).find((row) => row.id === vectorId);
      if (!vec) {
        showToast("Vector " + vectorId + " not found in report " + runId, "error");
        return;
      }
      const cell = (vec.cells || {})[projectId] || {};
      openCellInspector(vec, projectId, cell, null);
    } catch (err) {
      showToast("Could not inspect vector: " + err.message, "error");
    }
  }

  function renderProjectFindingsTableHtml(title, badgeClass, items, runId) {
    if (!items.length) return "";
    return (
      '<div class="check-findings-section">' +
      '<div class="check-findings-header">' +
      '<h4>' + escapeHtml(title) + ' <span class="badge ' + badgeClass + '">' + items.length + "</span></h4>" +
      '<span class="muted" style="font-size:11px">Click any item to inspect PSBT &amp; judge votes</span>' +
      "</div>" +
      '<div class="table-scroll">' +
      '<table class="data-table">' +
      "<thead><tr>" +
      "<th>Vector</th><th>Status</th><th>Role / Task</th><th>Finding</th><th></th>" +
      "</tr></thead>" +
      "<tbody>" +
      items.map((item) => {
        const st = item.status || "fail";
        const rids = (item.rule_ids || []).map((r) => '<span class="badge badge-info">' + escapeHtml(r) + "</span>").join("");
        const known = item.finding_rule
          ? '<span class="badge badge-known">known: ' + escapeHtml(item.finding_rule) + "</span>"
          : "";
        const diffs = (item.differences || []).length
          ? '<span class="badge badge-differs">' + item.differences.length + " field diff(s)</span>"
          : "";
        const tags = (rids || known || diffs) ? ('<div class="check-finding-tags">' + rids + known + diffs + "</div>") : "";
        return (
          '<tr class="check-finding-row" data-finding-vec="' + escapeHtml(item.id || "") + '">' +
          '<td class="mono"><strong>' + escapeHtml(item.id || "") + "</strong></td>" +
          '<td><span class="badge badge-' + escapeHtml(st) + '">' + escapeHtml(st) + "</span></td>" +
          '<td class="mono">' + escapeHtml((item.role || "-") + (item.task ? " / " + item.task : "")) + "</td>" +
          "<td>" +
          (item.description ? ('<div class="check-finding-desc">' + escapeHtml(item.description) + "</div>") : "") +
          '<div class="check-finding-reason mono">' + escapeHtml(item.reason || "(no reason recorded)") + "</div>" +
          tags +
          "</td>" +
          "<td>" +
          (runId
            ? '<button type="button" class="btn btn-ghost btn-xs" data-finding-inspect="' + escapeHtml(item.id || "") + '">Inspect</button>'
            : "") +
          "</td>" +
          "</tr>"
        );
      }).join("") +
      "</tbody></table></div></div>"
    );
  }

  function renderProjectCheckResult(projectId, done) {
    const box = $("projects-check-result");
    box.classList.remove("hidden");
    const res = done.result;
    const projMeta = (res && res.status) || state.projects[projectId] || {};
    const displayName = projMeta.name || projectId;
    const ck = projMeta.checkout || null;
    const bld = projMeta.build || {};
    const revCheck = (res && res.revision_check) || {};
    const vectors = (res && res.vectors) || null;
    const runId = done.report_run_id || (vectors && vectors.run_id) || null;
    const summary = (vectors && vectors.summary) || {};
    const projCounts = (summary.by_project && summary.by_project[projectId]) || null;
    const roleCounts = (summary.by_project_role && summary.by_project_role[projectId]) || {};
    const roleVerdicts = (res && res.roles) || {};
    const findings = (vectors && vectors.findings) || [];
    const failures = findings.filter((f) => f.status === "fail" || f.status === "error");
    const differs = findings.filter((f) => f.status === "differs");

    const passed = res ? Boolean(res.ok) : done.exit_code === 0;
    const verdictBadge = passed
      ? '<span class="badge badge-pass">Passed</span>'
      : '<span class="badge badge-fail">Failed' + (done.exit_code !== null && done.exit_code !== undefined ? " (exit " + escapeHtml(done.exit_code) + ")" : "") + "</span>";

    let checkoutPill = "";
    if (ck && ck.path) {
      const uncommitted = ck.uncommitted_files || [];
      checkoutPill =
        '<span class="mono muted" style="font-size:11.5px">' +
        '<span class="badge badge-info">' + escapeHtml(ck.vcs || "git") + "</span> " +
        escapeHtml(ck.branch || "detached") + " @ " + escapeHtml(shortRev(ck.head_revision)) +
        (ck.dirty ? (' <span class="badge badge-dirty">dirty (' + uncommitted.length + ")</span>") : "") +
        "</span>";
    }

    const needsRebuild = Boolean(bld.buildable) && (Boolean(bld.stale) || revCheck.matches_checkout === false);
    const isRunning = state.activeJob && state.activeJob.status === "running";

    // Warnings (install / hello / revision mismatch / stale build)
    const warnings = [];
    if (res && res.installed === false) {
      warnings.push("Project is not installed: " + (res.missing_reason || "missing prerequisites"));
    }
    if (res && res.hello && res.hello.status !== "ok") {
      warnings.push("Provider hello failed: " + (res.hello.error || res.hello.status));
    }
    if (res && res.hello && (res.hello.missing_roles || []).length) {
      warnings.push("Declared roles missing from hello: " + res.hello.missing_roles.join(", "));
    }
    if (revCheck.matches_checkout === false) {
      warnings.push("Revision mismatch: " + (revCheck.mismatch_reason || "tested binary does not match checkout HEAD"));
    }
    if (bld.stale) {
      warnings.push("Stale build: " + (bld.stale_reason || "files changed since last build — rebuild to test your latest edits"));
    }
    if (!res && done.exit_code !== 0) {
      warnings.push("Test exited with code " + done.exit_code + ". Click Details to view raw output.");
    }

    // Score strip (matching the compact P / F / D / U scoring pills)
    let scoreHtml = "";
    if (projCounts) {
      const testedTotal = (projCounts.pass || 0) + (projCounts.fail || 0) + (projCounts.differs || 0) + (projCounts.error || 0);
      const roleOrder = Array.from(new Set([...Object.keys(roleVerdicts), ...Object.keys(roleCounts)]));
      const rolePills = roleOrder.map((roleName) => {
        const rc = roleCounts[roleName];
        const verdict = roleVerdicts[roleName];
        const hasActivity = rc && ((rc.pass || 0) + (rc.fail || 0) + (rc.differs || 0) + (rc.error || 0) > 0);
        if (!hasActivity && !verdict) return "";
        const vBadge = verdict === "holds"
          ? '<span class="badge badge-pass">holds</span>'
          : verdict === "fails"
            ? '<span class="badge badge-fail">fails</span>'
            : verdict
              ? '<span class="badge badge-unsupported">' + escapeHtml(verdict) + "</span>"
              : "";
        return (
          '<div class="project-stat-pill">' +
          "<strong>" + escapeHtml(roleName) + "</strong>" +
          (rc ? formatScoreSpans(rc, { omitUnsupportedZero: true }) : "") +
          vBadge +
          "</div>"
        );
      }).filter(Boolean).join("");

      scoreHtml =
        '<div class="check-score-strip">' +
        '<div class="project-stat-pill project-stat-pill-lg">' +
        "<strong>" + escapeHtml(projectId) + "</strong>" +
        formatScoreSpans(projCounts) +
        "</div>" +
        '<span class="check-pass-summary mono">' +
        (projCounts.pass || 0) + " / " + testedTotal + " tested passed" +
        "</span>" +
        "</div>" +
        (rolePills ? ('<div class="check-score-strip">' + rolePills + "</div>") : "");
    }

    let bodyHtml = "";
    if (warnings.length) {
      bodyHtml +=
        '<div class="check-warning-banner">' +
        warnings.map((w) => "<div>" + escapeHtml(w) + "</div>").join("") +
        "</div>";
    }
    bodyHtml += scoreHtml;

    if (failures.length) {
      bodyHtml += renderProjectFindingsTableHtml("Failures", "badge-fail", failures, runId);
    }
    if (differs.length) {
      bodyHtml += renderProjectFindingsTableHtml("Differs / Policy Refusals", "badge-differs", differs, runId);
    }
    if (passed && !failures.length && !differs.length && projCounts) {
      bodyHtml +=
        '<div class="check-all-pass">' +
        "All " + (projCounts.pass || 0) + " tested vectors passed with 0 failures and 0 differs." +
        "</div>";
    }

    const rawText = res ? JSON.stringify(res, null, 2) : (done.stderr || done.stdout || "No output");

    box.innerHTML =
      '<div class="card-header">' +
      '<div class="card-title-group">' +
      "<h3>Project Test: " + escapeHtml(displayName) + "</h3>" +
      verdictBadge +
      checkoutPill +
      "</div>" +
      '<div class="row-actions">' +
      (needsRebuild ? ('<button type="button" id="check-rebuild-retest" class="btn btn-primary btn-xs js-job-btn"' + (isRunning ? " disabled" : "") + ">Rebuild &amp; Re-test</button>") : "") +
      '<button type="button" id="check-retest-btn" class="btn btn-secondary btn-xs js-job-btn"' + (isRunning ? " disabled" : "") + ">Re-test</button>" +
      (runId ? '<button type="button" id="check-open-matrix" class="btn btn-ghost btn-xs">Open Matrix</button>' : "") +
      '<button type="button" id="check-toggle-details" class="btn btn-ghost btn-xs">Details</button>' +
      '<button type="button" id="check-result-close" class="btn btn-ghost btn-xs">Dismiss</button>' +
      "</div>" +
      "</div>" +
      bodyHtml +
      '<pre id="check-raw-json" class="code-block mt-sm hidden">' +
      escapeHtml(rawText) +
      "</pre>";

    $("check-result-close").onclick = () => box.classList.add("hidden");
    $("check-retest-btn").onclick = () => triggerProjectCheck(projectId);
    const rebuildBtn = $("check-rebuild-retest");
    if (rebuildBtn) {
      rebuildBtn.onclick = () => {
        triggerProjectBuild(projectId, async (buildDone) => {
          if (buildDone && buildDone.exit_code === 0) {
            await triggerProjectCheck(projectId);
          }
        });
      };
    }
    const toggleBtn = $("check-toggle-details");
    const rawBox = $("check-raw-json");
    toggleBtn.onclick = () => {
      const hidden = rawBox.classList.toggle("hidden");
      toggleBtn.textContent = hidden ? "Details" : "Hide Details";
    };
    const openMatrixBtn = $("check-open-matrix");
    if (openMatrixBtn && runId) {
      openMatrixBtn.onclick = async () => {
        const nextFilter = failures.length ? "failures" : (differs.length ? "disagreements" : "all");
        state.vecStatusFilter = nextFilter;
        document.querySelectorAll("#vec-status-filters .chip").forEach((b) => {
          b.classList.toggle("active", b.dataset.statusFilter === nextFilter);
        });
        switchTab("vectors");
        await openVectorRun(runId);
        renderVectorMatrixTable();
      };
    }
    box.querySelectorAll("[data-finding-vec]").forEach((row) => {
      row.onclick = () => inspectProjectTestFinding(runId, projectId, row.dataset.findingVec);
    });
    box.querySelectorAll("[data-finding-inspect]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        inspectProjectTestFinding(runId, projectId, btn.dataset.findingInspect);
      };
    });
  }

  async function openSwitchModal(projectId) {
    state.switchProjectId = projectId;
    const p = state.projects[projectId];
    $("switch-modal-title").textContent = "Switch Revision: " + projectId;
    $("switch-modal-current").textContent = p && p.checkout
      ? ("Current: " + (p.checkout.branch || "detached") + " @ " + shortRev(p.checkout.head_revision) + " (" + p.checkout.vcs + ")")
      : "";
    $("switch-rev-custom").value = "";
    $("switch-build-check").checked = Boolean(p && p.build && p.build.buildable);
    $("switch-build-check").disabled = !(p && p.build && p.build.buildable);
    $("switch-force-check").checked = false;
    $("switch-modal-error").classList.add("hidden");
    $("switch-rev-select").innerHTML = '<option value="">Loading revisions...</option>';
    $("switch-modal-backdrop").classList.remove("hidden");

    try {
      const data = await apiGet("/api/projects/" + encodeURIComponent(projectId) + "/revisions?limit=35");
      const revs = data.revisions || [];
      $("switch-rev-select").innerHTML = revs.length
        ? revs.map((r) => {
            const label = r.ref + " (" + r.kind + ", " + shortRev(r.commit) + ")" + (r.subject ? " | " + r.subject.slice(0, 48) : "");
            return '<option value="' + escapeHtml(r.ref) + '">' + escapeHtml(label) + "</option>";
          }).join("")
        : '<option value="">No revisions discovered</option>';
    } catch (err) {
      $("switch-rev-select").innerHTML = '<option value="">Unable to list revisions</option>';
      $("switch-modal-error").textContent = err.message;
      $("switch-modal-error").classList.remove("hidden");
    }
  }

  function closeSwitchModal() {
    $("switch-modal-backdrop").classList.add("hidden");
    state.switchProjectId = null;
  }

  async function submitSwitchModal() {
    const projectId = state.switchProjectId;
    if (!projectId) return;
    const rev = $("switch-rev-custom").value.trim() || $("switch-rev-select").value;
    if (!rev) {
      $("switch-modal-error").textContent = "Choose or enter a revision.";
      $("switch-modal-error").classList.remove("hidden");
      return;
    }
    const doBuild = !$("switch-build-check").disabled && $("switch-build-check").checked;
    const force = $("switch-force-check").checked;
    $("switch-modal-submit").disabled = true;
    $("switch-modal-error").classList.add("hidden");

    try {
      const { status, data } = await apiPost("/api/projects/" + encodeURIComponent(projectId) + "/switch", {
        rev,
        build: doBuild,
        force,
        allow_dirty: state.allowDirty,
      });
      closeSwitchModal();
      if (status === 202 && data.job_id) {
        attachJobStream(data, async () => {
          await loadProjects(false);
          await loadVectorRevisions();
        });
      } else {
        showToast("Switched " + projectId + " to " + rev, "success");
        await loadProjects(false);
        await loadVectorRevisions();
      }
    } catch (err) {
      $("switch-modal-error").textContent = err.message;
      $("switch-modal-error").classList.remove("hidden");
    } finally {
      $("switch-modal-submit").disabled = false;
    }
  }

  // ---------------------------------------------------------------------------
  // Event wiring and initialization
  // ---------------------------------------------------------------------------

  function bindEvents() {
    // Tabs
    document.querySelectorAll(".tab-btn").forEach((btn) => {
      btn.onclick = () => switchTab(btn.dataset.tab);
    });

    // Global dirty toggle
    const dirtyToggle = $("allow-dirty-toggle");
    dirtyToggle.checked = state.allowDirty;
    dirtyToggle.onchange = () => {
      state.allowDirty = dirtyToggle.checked;
      localStorage.setItem("sp_interop_allow_dirty", state.allowDirty ? "1" : "0");
    };

    // Job controls
    $("job-cancel-btn").onclick = cancelActiveJob;
    $("job-log-toggle").onclick = () => $("job-log-drawer").classList.toggle("hidden");
    $("job-log-close").onclick = () => $("job-log-drawer").classList.add("hidden");
    $("job-log-clear").onclick = () => {
      state.jobLogLines = [];
      $("job-log-output").textContent = "";
    };

    // Collapsible config cards
    const bindCollapse = (btnId, bodyId) => {
      const btn = $(btnId);
      const body = $(bodyId);
      btn.onclick = () => {
        const hidden = body.classList.toggle("hidden");
        btn.textContent = hidden ? "Expand" : "Collapse";
      };
    };
    bindCollapse("vectors-config-toggle", "vectors-config-body");
    bindCollapse("interop-config-toggle", "interop-config-body");

    // Vectors controls
    document.querySelectorAll("[data-vec-preset]").forEach((btn) => {
      btn.onclick = () => applyVectorPreset(btn.dataset.vecPreset);
    });
    $("vec-run-btn").onclick = runVectorsAction;
    $("vec-diff-now-btn").onclick = diffSavedRunsAction;
    $("vec-run-select").onchange = (e) => openVectorRun(e.target.value);
    $("vec-runs-refresh").onclick = () => loadRuns(false);

    $("vec-copy-md-btn").onclick = async () => {
      try {
        const md = await fetchReportMarkdown(null);
        const ok = await copyText(md);
        showToast(ok ? "Copied report Markdown to clipboard" : "Clipboard copy failed", ok ? "success" : "error");
      } catch (err) {
        showToast("Markdown export failed: " + err.message, "error");
      }
    };

    $("vec-download-md-btn").onclick = async () => {
      try {
        const md = await fetchReportMarkdown(null);
        downloadText((state.vecReport.run_id || "vectors") + ".md", md, "text/markdown;charset=utf-8");
      } catch (err) {
        showToast("Markdown download failed: " + err.message, "error");
      }
    };

    document.querySelectorAll("#vec-status-filters .chip").forEach((btn) => {
      btn.onclick = () => {
        state.vecStatusFilter = btn.dataset.statusFilter;
        document.querySelectorAll("#vec-status-filters .chip").forEach((b) => b.classList.toggle("active", b === btn));
        renderVectorMatrixTable();
      };
    });
    $("vec-section-filter").onchange = (e) => {
      state.vecSectionFilter = e.target.value;
      renderVectorMatrixTable();
    };
    $("vec-search-input").oninput = (e) => {
      state.vecSearch = e.target.value.trim();
      renderVectorMatrixTable();
    };

    // Cell inspector drawer
    $("inspector-close").onclick = closeCellInspector;
    $("inspector-backdrop").onclick = closeCellInspector;
    $("inspector-copy-md").onclick = async () => {
      if (!state.inspectorContext || !state.inspectorContext.vec) return;
      try {
        const md = await fetchReportMarkdown(state.inspectorContext.vec.id);
        const ok = await copyText(md);
        showToast(ok ? "Copied vector Markdown" : "Clipboard copy failed", ok ? "success" : "error");
      } catch (err) {
        showToast("Vector Markdown failed: " + err.message, "error");
      }
    };

    // Interop controls
    document.querySelectorAll("[data-interop-mode]").forEach((btn) => {
      btn.onclick = () => setInteropMode(btn.dataset.interopMode);
    });
    bindChainSegmented("gate-chain-seg", "gateChain");
    bindChainSegmented("case-chain-seg", "caseChain");
    bindChainSegmented("custom-chain-seg", "customChain");

    $("gate-preview-btn").onclick = () => runGateAction(true);
    $("gate-run-btn").onclick = () => runGateAction(false);
    $("interop-case-select").onchange = renderSelectedCasePreview;
    $("interop-run-case-btn").onclick = runSelectedCaseAction;
    $("interop-run-custom-btn").onclick = runCustomChainAction;
    $("interop-run-select").onchange = (e) => openInteropRun(e.target.value);
    $("interop-runs-refresh").onclick = () => loadRuns(false);

    $("chain-signer-add-btn").onclick = () => {
      const val = $("chain-signer-add-select").value;
      if (!val) return;
      state.customSigners.push(val);
      renderCustomSigners();
    };
    $("chain-signers-list").onclick = (e) => {
      const btn = e.target.closest("[data-remove-signer]");
      if (!btn) return;
      state.customSigners.splice(Number(btn.dataset.removeSigner), 1);
      renderCustomSigners();
    };

    // Projects controls
    $("projects-refresh-btn").onclick = () => loadProjects(false);
    $("projects-external-all-btn").onclick = () => triggerProjectsAll("check", "External test all", (pid, item, done) => {
      state.projectTests[pid] = { done: { result: item.result, exit_code: item.code }, runId: done.report_run_id };
    });
    $("projects-internal-all-btn").onclick = () => triggerProjectsAll("internal-test", "Internal test all", (pid, item) => {
      state.projectInternalTests[pid] = { result: item.result, exit_code: item.code };
    });
    $("projects-remote-btn").onclick = async () => {
      const btn = $("projects-remote-btn");
      btn.disabled = true;
      btn.textContent = "Checking...";
      try {
        await loadProjects(false, true);
      } finally {
        btn.disabled = false;
        btn.textContent = "Check Remotes";
      }
    };

    // Switch revision modal
    $("switch-modal-close").onclick = closeSwitchModal;
    $("switch-modal-cancel").onclick = closeSwitchModal;
    $("switch-modal-submit").onclick = submitSwitchModal;
    $("switch-modal-backdrop").onclick = (e) => {
      if (e.target === $("switch-modal-backdrop")) closeSwitchModal();
    };

    // Escape closes drawer/modal
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        closeCellInspector();
        closeSwitchModal();
      }
    });
  }

  async function reconnectCurrentJob() {
    try {
      const data = await apiGet("/api/jobs/current");
      if (data.job) {
        if (data.job.status === "running") {
          attachJobStream(data.job, async (done) => {
            await loadRuns(false);
            await loadProjects(false);
            if (done.report_run_id) {
              if (done.kind === "vectors") await openVectorRun(done.report_run_id);
              else await openInteropRun(done.report_run_id);
            }
          });
        } else {
          updateJobUI(data.job);
        }
      }
    } catch (_err) {
      // Ignore
    }
  }

  async function init() {
    bindEvents();
    await loadHealth();
    await Promise.all([
      loadProjects(false),
      loadVectorRevisions(),
      loadRuns(true),
      loadInteropCases(),
      reconnectCurrentJob(),
    ]);
  }

  document.addEventListener("DOMContentLoaded", init);
})();
