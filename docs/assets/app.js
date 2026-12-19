"use strict";

const API_BASE = "https://api.github.com";
const REPO = "chihafuyu/Chihafuyu-Builder";
const TOKEN_STORAGE_KEY = "chihafuyu-builder-pat";
const THEME_STORAGE_KEY = "chihafuyu-builder-theme";
const POLL_DELAY_MS = 3000;
const MAX_POLL_ERRORS = 10;

const state = {
  manifest: null,
  token: "",
  selected: new Set(),
  inputControls: new Map(),
  activeRunId: null,
  activeEco: null,
  pollTimer: 0,
  pollAbort: null,
  pollErrors: 0,
  objectUrl: "",
  objectUrlTimer: 0,
};

function $(id) {
  return document.getElementById(id);
}

function makeEl(tag, className, text) {
  const element = document.createElement(tag);
  if (className) {
    element.className = className;
  }
  if (text !== undefined) {
    element.textContent = text;
  }
  return element;
}

function setHint(element, text) {
  element.textContent = text || "";
}

function authHeaders() {
  const headers = {
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
  };
  if (state.token) {
    headers.Authorization = `Bearer ${state.token}`;
  }
  return headers;
}

async function apiFetch(path, options = {}) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 20000);
  const external = options.signal || null;
  const onExternalAbort = () => controller.abort();
  if (external) {
    if (external.aborted) {
      controller.abort();
    } else {
      external.addEventListener("abort", onExternalAbort, { once: true });
    }
  }
  try {
    return await fetch(`${API_BASE}${path}`, {
      method: options.method || "GET",
      headers: authHeaders(),
      body: options.body ? JSON.stringify(options.body) : undefined,
      signal: controller.signal,
    });
  } finally {
    clearTimeout(timer);
    if (external) {
      external.removeEventListener("abort", onExternalAbort);
    }
  }
}

async function apiJson(path, options = {}) {
  const response = await apiFetch(path, options);
  if (!response.ok) {
    let message = `GitHub API error ${response.status}`;
    try {
      const data = await response.json();
      if (data && data.message) {
        message += `: ${data.message}`;
      }
    } catch (error) {
      // No JSON body; keep the status-only message.
    }
    throw new Error(message);
  }
  if (response.status === 204) {
    return null;
  }
  return response.json();
}

function loadStoredToken() {
  try {
    return localStorage.getItem(TOKEN_STORAGE_KEY) || "";
  } catch (error) {
    return "";
  }
}

function storeToken(token) {
  try {
    if (token) {
      localStorage.setItem(TOKEN_STORAGE_KEY, token);
    } else {
      localStorage.removeItem(TOKEN_STORAGE_KEY);
    }
    return true;
  } catch (error) {
    return false;
  }
}

function applyTheme(mode) {
  document.documentElement.dataset.theme = mode;
  try {
    localStorage.setItem(THEME_STORAGE_KEY, mode);
  } catch (error) {
    // Storage unavailable (private mode): theme applies for this session.
  }
}

function currentEco() {
  const index = Number($("ecoSelect").value || 0);
  return (state.manifest && state.manifest.ecosystems[index]) || null;
}

function setTokenStatus(text, connected) {
  const chip = $("tokenStatus");
  chip.textContent = text;
  chip.classList.toggle("connected", Boolean(connected));
}

async function validateToken() {
  if (!state.token) {
    setTokenStatus("Not connected", false);
    setHint($("tokenHint"), "");
    return;
  }
  try {
    const user = await apiJson("/user");
    setTokenStatus(`Connected as @${user.login}`, true);
    setHint($("tokenHint"), "Token accepted. You can dispatch runs and download artifacts.");
    loadHistory();
  } catch (error) {
    setTokenStatus("Token invalid", false);
    setHint($("tokenHint"), error.message);
  }
}

function renderEcosystems() {
  const select = $("ecoSelect");
  select.replaceChildren();
  state.manifest.ecosystems.forEach((eco, index) => {
    const countLabel = eco.apps.length === 1 ? "1 app" : `${eco.apps.length} apps`;
    const option = makeEl("option", "", `${eco.name} (${countLabel})`);
    option.value = String(index);
    select.append(option);
  });
}

function customVersionMap() {
  const control = state.inputControls.get("custom_version");
  const raw = control ? control.value : "";
  const versions = new Map();
  for (const pair of raw.split(",")) {
    const separator = pair.indexOf("=");
    if (separator > 0) {
      versions.set(pair.slice(0, separator).trim(), pair.slice(separator + 1).trim());
    }
  }
  return versions;
}

function displayVersion(app) {
  const stableText = (app.stable || []).join(", ");
  const modeControl = state.inputControls.get("version_selection");
  const mode = modeControl ? modeControl.value : "";
  if (mode === "Beta") {
    const betaText = (app.beta || []).filter(Boolean).join(", ");
    return betaText || (stableText ? `${stableText} (stable)` : "");
  }
  if (mode === "Custom") {
    const custom = customVersionMap().get(app.key);
    if (custom) {
      return custom;
    }
  }
  return stableText;
}

function renderApps(resetSelection) {
  const eco = currentEco();
  const list = $("appList");
  list.replaceChildren();
  if (!eco) {
    return;
  }
  if (resetSelection) {
    state.selected = new Set(
      eco.apps.filter((app) => app.defaultEnabled).map((app) => app.key),
    );
  }
  const isMatrix = eco.type === "matrix";
  $("matrixNote").hidden = !isMatrix;
  $("selectAll").disabled = isMatrix;
  $("selectNone").disabled = isMatrix;
  const query = $("appSearch").value.trim().toLowerCase();
  for (const app of eco.apps) {
    const haystack = `${app.key} ${app.package} ${app.searchTerm}`.toLowerCase();
    if (query && !haystack.includes(query)) {
      continue;
    }
    const row = makeEl("label", "app-row");
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = isMatrix ? true : state.selected.has(app.key);
    checkbox.disabled = isMatrix;
    checkbox.addEventListener("change", () => {
      if (checkbox.checked) {
        state.selected.add(app.key);
      } else {
        state.selected.delete(app.key);
      }
      updateSelectedCount();
    });
    const keySpan = makeEl("span", "app-key", app.key);
    const versionText = displayVersion(app);
    const meta = makeEl("span", "app-meta");
    const pkgSpan = makeEl("span", "app-pkg", app.package);
    pkgSpan.title = app.package;
    const verSpan = makeEl(
      "span",
      "app-ver",
      versionText ? `· ${versionText}` : "",
    );
    meta.append(pkgSpan, verSpan);
    row.append(checkbox, keySpan, meta);
    list.append(row);
  }
  updateSelectedCount();
}

function updateSelectedCount() {
  const eco = currentEco();
  if (!eco) {
    return;
  }
  $("selectedCount").textContent = isMatrixEco(eco)
    ? `(${eco.apps.length} in matrix)`
    : `(${state.selected.size}/${eco.apps.length} selected)`;
}

function isMatrixEco(eco) {
  return eco.type === "matrix";
}

function renderInputs() {
  const eco = currentEco();
  const container = $("inputsContainer");
  container.replaceChildren();
  state.inputControls.clear();
  if (!eco) {
    return;
  }
  for (const input of eco.inputs) {
    if (input.name === "apps_to_patch" || input.name.startsWith("app_")) {
      continue;
    }
    const field = makeEl("div", "");
    const label = makeEl("label", "", input.name);
    if (input.type === "boolean") {
      field.className = "field-bool";
      label.className = "check-row";
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.checked = input.default === "true";
      label.prepend(checkbox);
      state.inputControls.set(input.name, checkbox);
      field.append(label);
    } else if (input.type === "choice" && input.options.length > 0) {
      const select = document.createElement("select");
      for (const optionValue of input.options) {
        const option = makeEl("option", "", optionValue);
        option.value = optionValue;
        select.append(option);
      }
      select.value = input.options.includes(input.default)
        ? input.default
        : input.options[0];
      label.htmlFor = `input-${input.name}`;
      select.id = label.htmlFor;
      state.inputControls.set(input.name, select);
      field.append(label, select);
    } else {
      const textInput = document.createElement("input");
      textInput.type = "text";
      textInput.value = input.default || "";
      textInput.id = `input-${input.name}`;
      label.htmlFor = textInput.id;
      state.inputControls.set(input.name, textInput);
      field.append(label, textInput);
    }
    container.append(field);
  }
  const versionSelect = state.inputControls.get("version_selection");
  if (versionSelect) {
    versionSelect.addEventListener("change", () => renderApps(false));
  }
  const customVersion = state.inputControls.get("custom_version");
  if (customVersion) {
    customVersion.addEventListener("input", () => renderApps(false));
  }
}

function collectInputs(eco) {
  const inputs = {};
  for (const [name, control] of state.inputControls) {
    inputs[name] = control.type === "checkbox"
      ? String(control.checked)
      : control.value;
  }
  if (eco.type === "text") {
    const ordered = eco.apps
      .filter((app) => state.selected.has(app.key))
      .map((app) => app.key);
    inputs.apps_to_patch = ordered.join(",");
  } else if (eco.type === "checkbox") {
    for (const app of eco.apps) {
      const suffix = app.key.toLowerCase().replace("-", "_").replace(".", "_");
      inputs[`app_${suffix}`] = state.selected.has(app.key) ? "true" : "false";
    }
  }
  return inputs;
}

function stopPolling() {
  if (state.pollTimer) {
    clearTimeout(state.pollTimer);
    state.pollTimer = 0;
  }
  if (state.pollAbort) {
    state.pollAbort.abort();
    state.pollAbort = null;
  }
}

function schedulePoll() {
  stopPolling();
  if (!state.activeRunId || document.hidden) {
    return;
  }
  state.pollAbort = new AbortController();
  state.pollTimer = setTimeout(() => {
    void pollOnce();
  }, POLL_DELAY_MS);
}

function stepIcon(step) {
  if (step.conclusion === "success") {
    return "✓";
  }
  if (step.conclusion === "failure" || step.conclusion === "cancelled") {
    return "✗";
  }
  if (step.status === "in_progress") {
    return "▶";
  }
  return "○";
}

function renderRun(run, jobs) {
  const meta = $("runMeta");
  meta.replaceChildren();
  const link = makeEl("a", "", `Run #${run.run_number}`);
  link.href = run.html_url;
  link.target = "_blank";
  link.rel = "noreferrer";
  const pill = makeEl(
    "span",
    `pill pill-${run.conclusion || run.status}`,
    run.conclusion || run.status,
  );
  const when = makeEl("span", "hint", new Date(run.created_at).toLocaleString());
  meta.append(link, document.createTextNode(" "), pill, document.createTextNode(" "), when);

  const jobsList = $("jobsList");
  jobsList.replaceChildren();
  for (const job of jobs) {
    const card = makeEl("div", "job-card");
    const heading = makeEl("h3", "", `${job.name} `);
    heading.append(
      makeEl("span", `pill pill-${job.conclusion || job.status}`, job.conclusion || job.status),
    );
    card.append(heading);
    const steps = makeEl("ol", "steps");
    for (const step of job.steps || []) {
      const item = makeEl("li", "", `${stepIcon(step)} ${step.name}`);
      if (step.conclusion === "failure") {
        item.className = "step-failed";
      } else if (step.status === "in_progress") {
        item.className = "step-running";
      }
      steps.append(item);
    }
    card.append(steps);
    jobsList.append(card);
  }
}

async function loadAnnotations(jobs) {
  const container = $("annotationsList");
  container.replaceChildren();
  for (const job of jobs) {
    if (job.conclusion !== "failure" || !job.check_run_url) {
      continue;
    }
    const checkId = job.check_run_url.split("/").pop();
    try {
      const annotations = await apiJson(
        `/check-runs/${checkId}/annotations?per_page=20`,
      );
      for (const note of annotations || []) {
        const level = note.annotation_level || "warning";
        const box = makeEl(
          "div",
          `annotation annotation-${level}`,
          note.message || "",
        );
        container.append(box);
      }
    } catch (error) {
      // Annotations are best-effort diagnostics.
    }
  }
}

async function loadResults(runId, eco) {
  const card = $("resultsCard");
  const list = $("resultsList");
  card.hidden = false;
  list.replaceChildren(makeEl("p", "hint", "Loading results…"));

  const fragments = [];
  if (eco.releaseTagPrefix && !eco.releaseTagPrefix.includes("${{")) {
    try {
      const release = await apiJson(
        `/repos/${REPO}/releases/tags/${encodeURIComponent(`${eco.releaseTagPrefix}-${runId}`)}`,
      );
      const heading = makeEl("h3", "", "GitHub Release");
      fragments.push(heading);
      if (release && release.assets && release.assets.length > 0) {
        for (const asset of release.assets) {
          const row = makeEl("div", "result-row");
          const name = makeEl("span", "", asset.name);
          const size = makeEl("span", "hint", `${Math.round(asset.size / 1024)} KB`);
          const link = makeEl("a", "", "Download");
          link.href = asset.browser_download_url;
          link.target = "_blank";
          link.rel = "noreferrer";
          row.append(name, size, makeEl("span", "spacer"), link);
          fragments.push(row);
        }
      } else {
        fragments.push(makeEl("p", "hint", "Release exists but has no assets."));
      }
    } catch (error) {
      // No release for this run; artifacts below may still exist.
    }
  }

  try {
    const data = await apiJson(`/repos/${REPO}/actions/runs/${runId}/artifacts`);
    const artifacts = data.artifacts || [];
    if (artifacts.length > 0) {
      fragments.push(makeEl("h3", "", "Artifacts"));
      for (const artifact of artifacts) {
        const row = makeEl("div", "result-row");
        const name = makeEl("span", "", artifact.name);
        const size = makeEl("span", "hint", `${Math.round(artifact.size_in_bytes / 1024)} KB`);
        const button = makeEl("button", "", "Download");
        button.type = "button";
        button.dataset.artifactId = String(artifact.id);
        button.dataset.artifactName = artifact.name;
        row.append(name, size, makeEl("span", "spacer"), button);
        fragments.push(row);
      }
    }
  } catch (error) {
    fragments.push(makeEl("p", "hint", `Could not list artifacts: ${error.message}`));
  }

  if (fragments.length === 0) {
    fragments.push(makeEl("p", "hint", "No release assets or artifacts found for this run."));
  }
  list.replaceChildren(...fragments);
}

async function downloadArtifact(artifactId, name) {
  const response = await apiFetch(
    `/repos/${REPO}/actions/artifacts/${artifactId}/zip`,
  );
  if (!response.ok) {
    throw new Error(`Artifact download failed (${response.status})`);
  }
  const blob = await response.blob();
  if (state.objectUrl) {
    URL.revokeObjectURL(state.objectUrl);
  }
  if (state.objectUrlTimer) {
    clearTimeout(state.objectUrlTimer);
  }
  state.objectUrl = URL.createObjectURL(blob);
  state.objectUrlTimer = setTimeout(() => {
    if (state.objectUrl) {
      URL.revokeObjectURL(state.objectUrl);
      state.objectUrl = "";
    }
    state.objectUrlTimer = 0;
  }, 60000);
  const anchor = makeEl("a", "");
  anchor.href = state.objectUrl;
  anchor.download = `${name}.zip`;
  document.body.append(anchor);
  anchor.click();
  anchor.remove();
}

async function pollOnce() {
  if (!state.activeRunId) {
    return;
  }
  if (!state.pollAbort || state.pollAbort.signal.aborted) {
    state.pollAbort = new AbortController();
  }
  const runId = state.activeRunId;
  const eco = state.activeEco;
  try {
    const [run, jobsData] = await Promise.all([
      apiJson(`/repos/${REPO}/actions/runs/${runId}`, { signal: state.pollAbort.signal }),
      apiJson(`/repos/${REPO}/actions/runs/${runId}/jobs?per_page=100`, {
        signal: state.pollAbort.signal,
      }),
    ]);
    if (state.pollErrors > 0) {
      setHint($("dispatchHint"), "");
    }
    state.pollErrors = 0;
    const jobs = jobsData.jobs || [];
    renderRun(run, jobs);
    if (run.status === "completed") {
      stopPolling();
      state.activeRunId = null;
      if (run.conclusion === "failure") {
        await loadAnnotations(jobs);
      }
      await loadResults(runId, eco);
      setHint($("dispatchHint"), `Run #${run.run_number} finished: ${run.conclusion}.`);
      $("dispatchBtn").disabled = false;
      return;
    }
    schedulePoll();
  } catch (error) {
    if (state.pollAbort && state.pollAbort.signal.aborted) {
      return;
    }
    state.pollErrors += 1;
    setHint($("dispatchHint"), `Status check failed (${state.pollErrors}): ${error.message}`);
    if (state.pollErrors >= MAX_POLL_ERRORS) {
      stopPolling();
      setHint($("dispatchHint"), "Stopped polling after repeated errors. Reload to check again.");
      $("dispatchBtn").disabled = false;
      return;
    }
    schedulePoll();
  }
}

async function findNewRun(workflowFile, beforeId, startedAt) {
  for (let attempt = 0; attempt < 30; attempt += 1) {
    const data = await apiJson(
      `/repos/${REPO}/actions/workflows/${encodeURIComponent(workflowFile)}/runs?branch=main&per_page=5`,
    );
    const fresh = (data.workflow_runs || []).find(
      (run) => run.id !== beforeId && Date.parse(run.created_at) >= startedAt - 60000,
    );
    if (fresh) {
      return fresh;
    }
    await new Promise((resolve) => setTimeout(resolve, 2000));
  }
  return null;
}

async function dispatchRun() {
  const eco = currentEco();
  const hint = $("dispatchHint");
  if (!eco) {
    return;
  }
  if (!state.token) {
    setHint(hint, "Add your GitHub token (top card) before dispatching.");
    return;
  }
  if (eco.type !== "matrix" && state.selected.size === 0) {
    setHint(hint, "Select at least one app first.");
    return;
  }
  const button = $("dispatchBtn");
  button.disabled = true;
  stopPolling();
  state.activeRunId = null;
  try {
    setHint(hint, "Dispatching workflow…");
    let beforeId = 0;
    try {
      const recent = await apiJson(
        `/repos/${REPO}/actions/workflows/${encodeURIComponent(eco.workflow)}/runs?branch=main&per_page=1`,
      );
      const firstRun = (recent.workflow_runs || [])[0];
      beforeId = firstRun ? firstRun.id : 0;
    } catch (error) {
      beforeId = 0;
    }
    const startedAt = Date.now();
    const dispatched = await apiJson(`/repos/${REPO}/actions/workflows/${encodeURIComponent(eco.workflow)}/dispatches`, {
      method: "POST",
      body: { ref: "main", inputs: collectInputs(eco) },
    });
    setHint(hint, "Finding the new run…");
    let run = null;
    if (dispatched && dispatched.workflow_run_id) {
      run = { id: dispatched.workflow_run_id };
    } else {
      run = await findNewRun(eco.workflow, beforeId, startedAt);
    }
    if (!run) {
      setHint(hint, "Dispatched, but the run did not appear yet. Check the Actions tab in a minute.");
      button.disabled = false;
      return;
    }
    $("statusCard").hidden = false;
    $("resultsCard").hidden = true;
    $("annotationsList").replaceChildren();
    state.activeRunId = run.id;
    state.activeEco = eco;
    state.pollErrors = 0;
    setHint(hint, `Run #${run.run_number} started.`);
    void pollOnce();
  } catch (error) {
    setHint(hint, `Dispatch failed: ${error.message}`);
    button.disabled = false;
  }
}

async function loadHistory() {
  const list = $("historyList");
  list.replaceChildren();
  const eco = currentEco();
  if (!eco) {
    return;
  }
  if (!state.token) {
    list.append(makeEl("li", "", "Add your token above to load run history and download artifacts."));
    return;
  }
  try {
    const data = await apiJson(
      `/repos/${REPO}/actions/workflows/${encodeURIComponent(eco.workflow)}/runs?branch=main&per_page=8`,
    );
    const runs = data.workflow_runs || [];
    if (runs.length === 0) {
      list.append(makeEl("li", "", "No runs yet for this workflow."));
      return;
    }
    for (const run of runs) {
      const row = makeEl("li", "history-row");
      const label = makeEl("span", "", `#${run.run_number}`);
      const pill = makeEl(
        "span",
        `pill pill-${run.conclusion || run.status}`,
        run.conclusion || run.status,
      );
      const when = makeEl("span", "hint", new Date(run.created_at).toLocaleString());
      const link = makeEl("a", "", "GitHub");
      link.href = run.html_url;
      link.target = "_blank";
      link.rel = "noreferrer";
      row.append(label, pill, when, makeEl("span", "spacer"), link);
      if (run.status === "completed") {
        const button = makeEl("button", "", "Results");
        button.type = "button";
        button.className = "secondary";
        button.dataset.runId = String(run.id);
        button.dataset.ecoName = eco.name;
        row.append(button);
      }
      list.append(row);
    }
  } catch (error) {
    list.append(makeEl("li", "", `Could not load history: ${error.message}`));
  }
}

function onEcoChange() {
  stopPolling();
  state.activeRunId = null;
  $("statusCard").hidden = true;
  $("resultsCard").hidden = true;
  $("appSearch").value = "";
  renderApps(true);
  renderInputs();
  const eco = currentEco();
  setHint(
    $("dispatchHint"),
    eco ? `${eco.workflowName || eco.name} · ${eco.type} workflow` : "",
  );
  void loadHistory();
}

async function init() {
  try {
    const response = await fetch("manifest.json", { cache: "no-cache" });
    if (!response.ok) {
      throw new Error(`manifest.json failed to load (${response.status})`);
    }
    state.manifest = await response.json();
  } catch (error) {
    setHint(
      $("dispatchHint"),
      `Failed to load manifest: ${error.message}. ` +
        "Open this page via its GitHub Pages URL, not as a local file.",
    );
    return;
  }
  renderEcosystems();

  state.token = loadStoredToken();
  if (state.token) {
    $("tokenInput").value = state.token;
  }

  const themeSelect = $("themeSelect");
  themeSelect.value = document.documentElement.dataset.theme || "system";
  themeSelect.addEventListener("change", (event) => {
    applyTheme(event.target.value);
  });

  $("tokenSave").addEventListener("click", () => {
    state.token = $("tokenInput").value.trim();
    const stored = storeToken(state.token);
    setHint(
      $("tokenHint"),
      stored
        ? "Saved in this browser only."
        : "Kept for this session only (browser storage unavailable).",
    );
    void validateToken();
  });
  $("tokenInput").addEventListener("keydown", (event) => {
    if (event.key === "Enter") {
      $("tokenSave").click();
    }
  });
  $("tokenClear").addEventListener("click", () => {
    state.token = "";
    $("tokenInput").value = "";
    storeToken("");
    setTokenStatus("Not connected", false);
    setHint($("tokenHint"), "Token cleared from this browser.");
    void loadHistory();
  });

  $("ecoSelect").addEventListener("change", onEcoChange);
  let searchTimer = 0;
  $("appSearch").addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => renderApps(false), 150);
  });
  $("selectAll").addEventListener("click", () => {
    const eco = currentEco();
    if (eco) {
      state.selected = new Set(eco.apps.map((app) => app.key));
      renderApps(false);
    }
  });
  $("selectNone").addEventListener("click", () => {
    state.selected.clear();
    renderApps(false);
  });
  $("dispatchBtn").addEventListener("click", () => {
    void dispatchRun();
  });
  $("historyRefresh").addEventListener("click", () => {
    void loadHistory();
  });
  $("resultsList").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-artifact-id]");
    if (!button) {
      return;
    }
    void downloadArtifact(button.dataset.artifactId, button.dataset.artifactName)
      .catch((error) => setHint($("dispatchHint"), error.message));
  });
  $("historyList").addEventListener("click", (event) => {
    const button = event.target.closest("button[data-run-id]");
    if (!button) {
      return;
    }
    const eco = (state.manifest.ecosystems || []).find(
      (item) => item.name === button.dataset.ecoName,
    );
    if (eco) {
      void loadResults(Number(button.dataset.runId), eco);
      $("resultsCard").scrollIntoView({ behavior: "smooth", block: "start" });
    }
  });

  document.addEventListener("visibilitychange", () => {
    if (document.hidden) {
      if (state.pollTimer) {
        clearTimeout(state.pollTimer);
        state.pollTimer = 0;
      }
      if (state.pollAbort) {
        state.pollAbort.abort();
      }
    } else if (state.activeRunId) {
      void pollOnce();
    }
  });
  window.addEventListener("pagehide", stopPolling);

  onEcoChange();
  if (state.token) {
    void validateToken();
  } else {
    setTokenStatus("Not connected", false);
  }
}

void init();
