"use strict";

const state = {
  config: null, summary: null, hive: null, inventory: null, rankings: null,
  farms: null,
  view: "dashboard", updatedAt: null, refresh: "off", refreshTimer: null,
  refreshing: false, sortState: Object.create(null)
};
const sortState = state.sortState;
const refreshIntervals = new Set(["off", "5", "10", "30"]);

function setStatus(kind, label) {
  const dot = document.getElementById("status-dot");
  dot.className = `status-dot ${kind}`;
  dot.setAttribute("aria-label", label);
  dot.setAttribute("title", label);
}

// Data-driven rendering must use esc() for HTML interpolation or textContent.
function esc(s) {
  const entities = { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" };
  return String(s).replace(/[&<>"']/g, char => entities[char]);
}

function errorText(value) {
  if (typeof value === "string") return value;
  return value == null ? "" : JSON.stringify(value);
}

async function api(path, opts = {}) {
  const { inlineValidation = false, ...fetchOptions } = opts;
  let response;
  try {
    const headers = new Headers(opts.headers || {});
    headers.set("Accept", "application/json");
    if (opts.body != null && !(opts.body instanceof FormData) && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }
    response = await fetch(path, { ...fetchOptions, headers });
    let payload;
    try {
      payload = await response.json();
    } catch {
      throw { status: response.status, error: "Invalid JSON response", detail: "The server did not return valid JSON." };
    }
    if (!response.ok) {
      throw {
        status: response.status,
        error: errorText(payload?.error) || response.statusText || "Request failed",
        detail: errorText(payload?.detail)
      };
    }
    setStatus("ok", "API connected");
    return payload;
  } catch (cause) {
    const failure = {
      status: cause.status ?? response?.status ?? 0,
      error: cause.error || (cause.name === "AbortError" ? "Request cancelled" : "Connection failed"),
      detail: cause.detail ?? cause.message ?? "Unable to reach the server."
    };
    const quota = failure.status === 429 || /quota|rate.?limit|hashrate_no_api/i.test(`${failure.error} ${failure.detail}`);
    setStatus(quota ? "quota" : "error", quota ? "API quota or rate limit reached" : "API request failed");
    if (!(inlineValidation && failure.status === 400)) toast([failure.error, failure.detail].filter(Boolean).join(": "), "error");
    throw failure;
  }
}

function toast(msg, kind = "info") {
  const container = document.getElementById("toasts");
  const item = document.createElement("div");
  item.className = `toast ${["info", "success", "warning", "error"].includes(kind) ? kind : "info"}`;
  item.setAttribute("role", kind === "error" ? "alert" : "status");
  const text = document.createElement("span");
  text.className = "toast-message";
  text.textContent = String(msg);
  const close = document.createElement("button");
  close.className = "toast-close";
  close.type = "button";
  close.textContent = "×";
  close.setAttribute("aria-label", "Dismiss notification");
  let timer;
  const dismiss = () => { clearTimeout(timer); item.remove(); };
  close.addEventListener("click", dismiss);
  item.append(text, close);
  container.append(item);
  // Errors remain available until dismissed, so CLI diagnostics are not lost.
  if (kind !== "error") timer = setTimeout(dismiss, 6000);
  return item;
}

function numeric(value) {
  return value === null || value === undefined || value === "" || !Number.isFinite(Number(value))
    ? null : Number(value);
}

function fmtNum(value, digits = 0) {
  const n = numeric(value);
  return n === null ? "–" : n.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits });
}

// Returns safe markup for table cells; digits=3 supports $/day/W columns.
function fmtMoney(value, digits = 2) {
  const n = numeric(value);
  if (n === null) return "–";
  const text = `${n < 0 ? "−" : ""}$${fmtNum(Math.abs(n), digits)}`;
  return n < 0 ? `<span class="money negative">${text}</span>` : text;
}

function fmtW(value) {
  return numeric(value) === null ? "–" : `${fmtNum(value)} W`;
}

function fmtHash(value) {
  let n = numeric(value);
  if (n === null) return "–";
  const units = ["H/s", "kH/s", "MH/s", "GH/s", "TH/s", "PH/s"];
  let unit = 0;
  while (Math.abs(n) >= 1000 && unit < units.length - 1) { n /= 1000; unit++; }
  return `${n.toLocaleString("en-US", { maximumFractionDigits: 2 })} ${units[unit]}`;
}

function markUpdated(when = new Date()) {
  state.updatedAt = when;
  const stamp = document.getElementById("last-updated");
  stamp.textContent = `Updated ${when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}`;
  stamp.setAttribute("title", when.toLocaleString());
}

// Headers opt in with data-sort; numeric headers use data-type="number".
// Cells may specify data-sort-value to separate raw values from display markup.
function sortableTable(table, id = table.id || "default") {
  const headers = [...table.querySelectorAll("thead th[data-sort]")];
  const body = table.tBodies[0];
  if (!body) return;
  function apply(header, toggle = true) {
    const key = header.dataset.sort;
    const previous = sortState[id];
    const direction = toggle && previous?.key === key && previous.direction === "asc" ? "desc" : "asc";
    sortState[id] = { key, direction };
    const index = header.cellIndex;
    const read = row => {
      const cell = row.cells[index];
      const raw = cell?.dataset.sortValue ?? cell?.textContent.trim() ?? "";
      if (raw === "" || raw === "–") return null;
      return header.dataset.type === "number" ? numeric(raw.replace(/[^\d.+eE−-]/g, "").replace("−", "-")) : raw;
    };
    const rows = [...body.rows];
    rows.sort((a, b) => {
      const x = read(a), y = read(b);
      if (x === null) return y === null ? 0 : 1;
      if (y === null) return -1;
      const result = typeof x === "number" && typeof y === "number" ? x - y : String(x).localeCompare(String(y), undefined, { numeric: true });
      return direction === "asc" ? result : -result;
    });
    body.append(...rows);
    headers.forEach(th => {
      const active = th === header;
      th.setAttribute("aria-sort", active ? (direction === "asc" ? "ascending" : "descending") : "none");
      th.querySelector(".sort-indicator").textContent = active ? (direction === "asc" ? "▲" : "▼") : "↕";
    });
  }
  headers.forEach(header => {
    header.classList.add("sortable");
    header.tabIndex = 0;
    header.setAttribute("aria-sort", "none");
    if (!header.querySelector(".sort-indicator")) {
      const arrow = document.createElement("span");
      arrow.className = "sort-indicator";
      arrow.textContent = "↕";
      arrow.setAttribute("aria-hidden", "true");
      header.append(arrow);
    }
    if (header.dataset.sortBound) return;
    header.dataset.sortBound = "true";
    header.addEventListener("click", () => apply(header));
    header.addEventListener("keydown", event => {
      if (event.key === "Enter" || event.key === " ") { event.preventDefault(); apply(header); }
    });
  });
  const saved = sortState[id];
  const active = headers.find(header => header.dataset.sort === saved?.key);
  if (active) {
    // apply() toggles; seed the opposite to restore the saved direction.
    sortState[id] = { key: saved.key, direction: saved.direction === "asc" ? "desc" : "asc" };
    apply(active);
  }
}

let dashboardRequest = 0;
let dashboardUpdatedAt = null;

// Farm filter choices come from the API once per session; manual refresh refetches.
async function farmChoices(refresh = false) {
  if (state.farms === null || refresh) {
    try {
      const payload = await api("/api/farms", { inlineValidation: true });
      state.farms = Array.isArray(payload.farms) ? payload.farms : [];
    } catch {
      if (!Array.isArray(state.farms)) state.farms = [];
    }
  }
  return state.farms;
}

// Rebuild a farm <select>, keeping the current or saved (id, name, or legacy
// free-text) value selectable so old localStorage filters keep working.
async function fillFarmSelect(selectId, savedValue = "", refresh = false) {
  const select = document.getElementById(selectId);
  if (!select) return;
  const farms = await farmChoices(refresh);
  const previous = select.value;
  select.innerHTML = ['<option value="">All configured farms</option>']
    .concat(farms.map(farm => `<option value="${esc(String(farm.id ?? farm.name))}">${esc(farm.name || farm.id)}</option>`))
    .join("");
  const wanted = savedValue || previous;
  if (wanted) {
    const match = [...select.options].find(option => option.value === wanted || option.textContent === wanted);
    if (match) select.value = match.value;
    else {
      const legacy = document.createElement("option");
      legacy.value = wanted;
      legacy.textContent = `${wanted} (saved filter)`;
      select.append(legacy);
      select.value = wanted;
    }
  }
}

async function renderDashboard(options = {}) {
  const request = ++dashboardRequest;
  const view = document.getElementById("view");
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem("minepick.dash") || "{}") || {}; } catch { /* Use defaults. */ }
  // Keep the mounted controls during refresh so edits and keyboard focus survive.
  if (!document.getElementById("dashboard-controls")) {
    view.innerHTML = `<header class="view-header"><div><h1>Dashboard</h1><p>Fleet profitability and switch opportunities</p></div></header>
      <form id="dashboard-controls" class="toolbar">
        <label class="field">Power cost ($/kWh)<input id="dash-cost" name="cost" type="number" step="0.01" placeholder="config default"></label>
        <label class="field">Farm filter<select id="dash-farm" name="farm"></select></label>
        <label class="field">Rig regex<input id="dash-rig" name="rig" type="text" placeholder="All rigs"></label>
        <label class="toggle"><input id="dash-offline" name="offline" type="checkbox">Include offline</label>
        <button id="dash-refresh" type="submit" class="btn primary">Refresh</button>
        <span id="dashboard-loading" role="status" hidden><span class="spinner" aria-hidden="true"></span> Loading fleet…</span>
      </form>
      <div id="dashboard-error" class="error-banner" role="alert" hidden></div>
      <div id="dashboard-data"></div>`;
    for (const key of ["cost", "rig"]) document.getElementById(`dash-${key}`).value = typeof saved[key] === "string" ? saved[key] : "";
    document.getElementById("dash-offline").checked = saved.offline === true;
    const form = document.getElementById("dashboard-controls");
    form.addEventListener("input", persistDashboardControls);
    form.addEventListener("change", persistDashboardControls);
    form.addEventListener("submit", event => { event.preventDefault(); refreshView(); });
    if (state.summary) paintDashboard(state.summary);
  }
  await fillFarmSelect("dash-farm", typeof saved.farm === "string" ? saved.farm : "", options.refresh);
  const controls = persistDashboardControls();
  const params = new URLSearchParams();
  for (const key of ["cost", "farm", "rig"]) if (controls[key].trim()) params.set(key, controls[key].trim());
  if (controls.offline) params.set("offline", "1");
  if (options.refresh) params.set("refresh", "1");
  const loading = document.getElementById("dashboard-loading");
  const button = document.getElementById("dash-refresh");
  const data = document.getElementById("dashboard-data");
  const banner = document.getElementById("dashboard-error");
  loading.hidden = false;
  button.disabled = true;
  data.setAttribute("aria-busy", "true");
  const current = () => request === dashboardRequest && state.view === "dashboard" && data.isConnected;
  try {
    const summary = await api(`/api/summary?${params}`);
    if (summary.error) throw { error: errorText(summary.error), detail: errorText(summary.detail) };
    if (summary.mode !== "summary" || !Array.isArray(summary.rigs)) throw { error: "Invalid summary response", detail: "Expected mode summary and a rigs array." };
    if (!current()) return;
    state.summary = summary;
    dashboardUpdatedAt = new Date();
    paintDashboard(summary);
    banner.hidden = true;
    markUpdated(dashboardUpdatedAt);
  } catch (error) {
    if (!current()) return;
    banner.textContent = [error.error || error.message || "Unable to load fleet", error.detail].filter(Boolean).join(": ")
      + (dashboardUpdatedAt ? ` · Stale — last successful update ${dashboardUpdatedAt.toLocaleString()}` : " · No successful update yet.");
    banner.hidden = false;
  } finally {
    if (current()) {
      loading.hidden = true;
      button.disabled = false;
      data.setAttribute("aria-busy", "false");
    }
  }
}

function persistDashboardControls() {
  const values = {};
  for (const key of ["cost", "farm", "rig"]) values[key] = document.getElementById(`dash-${key}`).value;
  values.offline = document.getElementById("dash-offline").checked;
  try { localStorage.setItem("minepick.dash", JSON.stringify(values)); } catch { /* Session-only controls. */ }
  return values;
}

function paintDashboard(summary) {
  const rigs = summary.rigs;
  const switches = summary.switches || [];
  const unmatched = summary.unmatched_models || [];
  const delta = numeric(summary.fleet_best_profit_day) !== null && numeric(summary.fleet_profit_day) !== null
    ? summary.fleet_best_profit_day - summary.fleet_profit_day : null;
  const signedMoney = value => `${value >= 0 ? "+" : ""}${fmtMoney(value)}`;
  const gains = switches.reduce((total, item) => total + (numeric(item.gain_day) ?? 0), 0);
  const missing = switches.some(item => numeric(item.gain_day) === null);
  // Include farm in the identity: different farms can have identically named rigs.
  const switchMap = new Map(switches.map(item => [JSON.stringify([item.farm, item.rig]), item]));
  const singleFarm = summary.farms_checked?.length === 1;
  const chips = values => values.length ? values.map(value => `<span class="chip">${esc(value)}</span>`).join(" ") : "–";
  const columns = [["rig", "Rig"], ["gpus", "GPUs", true], ["mining", "Mining"], ["best", "Best"], ["split", "Split"], ["status", "Status"], ["profit", "$/day", true], ["watts", "Watts", true], ["efficiency", "$/day/W", true], ["gain", "+if switched", true]];
  const cell = (label, html, value, number = false) => `<td data-label="${esc(label)}" data-sort-value="${esc(value ?? "")}"${number ? ' class="numeric"' : ""}>${html}</td>`;
  const rows = rigs.map(rig => {
    let name = String(rig.rig);
    if (singleFarm && rig.farm && name.startsWith(String(rig.farm))) {
      const rest = name.slice(String(rig.farm).length);
      if (/^\s*[/|:–—-]/.test(rest)) name = rest.replace(/^\s*[/|:–—-]\s*/, "");
    }
    const displayName = singleFarm ? name : `${rig.farm} / ${name}`;
    const star = rig.pareto === true ? '<span class="pareto" title="Pareto-efficient rig" aria-label="Pareto-efficient"></span> ' : rig.pareto === false ? '<span class="muted" title="Not Pareto-efficient">★</span> ' : "";
    const live = numeric(rig.live_profit_day) !== null;
    const profit = live ? rig.live_profit_day : rig.profit_day;
    const opportunity = switchMap.get(JSON.stringify([rig.farm, rig.rig]));
    const gain = opportunity ? numeric(opportunity.gain_day) : null;
    const gainHtml = !opportunity ? "–" : gain === null ? '<span class="muted">+? coin data missing</span>' : `<span class="good">${signedMoney(gain)}</span>`;
    const mining = Array.isArray(rig.mining) ? rig.mining : [];
    const split = Object.entries(rig.coin_split || {}).map(([coin, count]) => `${count}x${coin}`);
    return `<tr>${cell("Rig", `${star}${esc(displayName)}`, displayName)}
      ${cell("GPUs", esc(fmtNum(rig.gpus)), rig.gpus, true)}
      ${cell("Mining", chips(mining), mining.join(" "))}
      ${cell("Best", esc(rig.best_coin || "–"), rig.best_coin)}
      ${cell("Split", chips(split), split.join(" "))}
      ${cell("Status", rig.cpu_only ? '<span class="chip">cpu only</span>' : rig.already_mining ? '<span class="optimal">optimal</span>' : '<span class="switch">mixed/switch</span>', rig.cpu_only ? "cpu only" : rig.already_mining ? "optimal" : "mixed/switch")}
      ${cell("$/day", `${live ? fmtMoney(profit) : `<strong>${fmtMoney(profit)}</strong>`} ${live ? '<span class="live">LIVE</span>' : ""}${rig.cpu_power_known === false ? ' <span class="muted" title="CPU rigs report no power sensors — revenue only">+? power</span>' : ""}<span class="profit-source muted">${esc(rig.source ?? "–")}</span>`, profit, true)}
      ${cell("Watts", fmtW(rig.rig_watts), rig.rig_watts, true)}
      ${cell("$/day/W", fmtMoney(rig.profit_per_watt, 3), rig.profit_per_watt, true)}
      ${cell("+if switched", gainHtml, gain, true)}</tr>`;
  }).join("");
  document.getElementById("dashboard-data").innerHTML = `
    <section class="stats-grid" aria-label="Fleet statistics">
      <article class="stat-card"><h2 class="stat-label">Mining now $/day</h2><strong class="stat-value">${fmtMoney(summary.fleet_profit_day)}</strong><p class="stat-detail">${fmtMoney(summary.fleet_profit_day)}/day · ${fmtMoney(summary.fleet_profit_month)}/month</p></article>
      <article class="stat-card"><h2 class="stat-label">Best-coin potential $/day</h2><strong class="stat-value">${fmtMoney(summary.fleet_best_profit_day)}</strong><p class="stat-detail${delta > 0 ? " good" : ""}">${delta === null ? "–" : signedMoney(delta)}/day vs mining now</p></article>
      <article class="stat-card"><h2 class="stat-label">Profitable rigs</h2><strong class="stat-value">${esc(fmtNum(summary.profitable_rigs))} / ${esc(fmtNum(rigs.length))}</strong><p class="stat-detail">At current power cost</p></article>
      <article class="stat-card"><h2 class="stat-label">Fleet GPUs</h2><strong class="stat-value">${esc(fmtNum(summary.gpus_total))}</strong>${unmatched.length ? `<span class="chip unmatched-chip" title="${esc(unmatched.join(", "))}">${esc(unmatched.length)} unmatched models</span>` : '<p class="stat-detail">All models matched</p>'}</article>
    </section>
    ${switches.length ? `<aside id="dashboard-switches" class="opportunity-banner">Switching could add ${signedMoney(gains)}/day${missing ? " (+? on rigs with missing coin data)" : ""}</aside>` : ""}
    ${skippedWarning(summary.skipped_farms, (summary.rigs || []).length === 0)}
    ${dataWarnings(summary)}
    <section aria-label="Fleet rigs"><div class="section-header"><h2>Rigs</h2><span class="muted">${esc(rigs.length)} rigs</span></div>
      ${rigs.length ? `<div class="table-wrap"><table id="dashboard-rigs" class="rigs-table"><thead><tr>${columns.map(([key, label, number]) => `<th scope="col" data-sort="${key}"${number ? ' data-type="number" class="numeric"' : ""}>${esc(label)}</th>`).join("")}</tr></thead><tbody>${rows}</tbody></table></div>` : '<div class="panel empty-state"><h3>No rigs found</h3><p>Adjust the farm or rig filters, or include offline rigs, then refresh.</p></div>'}
    </section>`;
  const table = document.getElementById("dashboard-rigs");
  if (table) {
    if (!sortState[table.id]) sortState[table.id] = { key: "profit", direction: "desc" };
    sortableTable(table);
  }
}
const viewRequests = Object.create(null);
function toggle(id, label, checked = false) {
  return `<label class="toggle"><input id="${esc(id)}" type="checkbox"${checked ? " checked" : ""}>${esc(label)}</label>`;
}
function coinChips(values) {
  return Array.isArray(values) && values.length ? values.map(value => `<span class="chip">${esc(value)}</span>`).join(" ") : "–";
}
function rigStatus(value) {
  return value == null ? "–" : value === false ? '<span class="warn">○ offline</span>' : '<span class="good">● online</span>';
}
function skippedWarning(items = [], noneLeft = false) {
  if (!items.length) return "";
  const list = items.map(item => `${esc(item.farm || item.farm_id)} — ${esc(item.reason)}`).join("; ");
  return noneLeft
    ? `<aside class="error-banner" role="alert">No rigs matched — skipped: ${list}. Farm filters take a farm id (the number behind a dropdown entry) or a farm name; a worker autocreate hash matches nothing. Check the Farm filter dropdown and Settings → Farms.</aside>`
    : `<aside class="warning-banner">Skipped farms: ${list}</aside>`;
}
// The CLI reports stale cache copies (stale_warnings) and swallowed fetch
// failures (fetch_warnings) in its JSON. Surface both: "Updated now" must not
// sit above numbers that are hours old.
function dataWarnings(payload = {}) {
  const stale = payload.stale_warnings || [];
  const failed = payload.fetch_warnings || [];
  const parts = [];
  if (stale.length) parts.push(`Showing cached data instead of live: ${stale.map(esc).join("; ")}`);
  if (failed.length) parts.push(`Some live data could not be fetched: ${failed.map(esc).join("; ")}`);
  return parts.length ? `<aside class="warning-banner" role="status">${parts.join("<br>")}</aside>` : "";
}
// Column formatters return safe markup; all other values are escaped here.
function dataTable(id, columns, rows) {
  if (!rows.length) return '<div class="panel empty-state"><p>No results found.</p></div>';
  return `<div class="table-wrap"><table id="${esc(id)}"><thead><tr>${columns.map(([key, label, format, number]) => `<th scope="col" data-sort="${esc(key)}"${number ? ' data-type="number" class="numeric"' : ""}>${esc(label)}</th>`).join("")}</tr></thead><tbody>${rows.map(row => `<tr>${columns.map(([key, label, format, number]) => `<td data-label="${esc(label)}" data-sort-value="${esc(row[key] ?? "")}"${number ? ' class="numeric"' : ""}>${format ? format(row[key]) : esc(row[key] ?? "–")}</td>`).join("")}</tr>`).join("")}</tbody></table></div>`;
}
function bindTables(root) { root.querySelectorAll("table").forEach(table => sortableTable(table)); }
async function loadDataView(name, path, options, paint) {
  const request = viewRequests[name] = (viewRequests[name] || 0) + 1;
  const data = document.getElementById(`${name}-data`);
  const loading = document.getElementById(`${name}-loading`);
  const button = document.getElementById(`${name}-refresh`);
  const banner = document.getElementById(`${name}-error`);
  const current = () => viewRequests[name] === request && state.view === name && data.isConnected;
  loading.hidden = false; button.disabled = true; data.setAttribute("aria-busy", "true");
  try {
    const payload = await api(path);
    if (payload.error) throw { error: errorText(payload.error), detail: errorText(payload.detail) };
    if (!current()) return;
    state[name === "rigs" ? "hive" : name] = payload;
    paint(payload); bindTables(data); banner.hidden = true; markUpdated();
  } catch (error) {
    if (current()) { banner.textContent = [error.error || error.message, error.detail].filter(Boolean).join(": ") + " · Last data retained, if available."; banner.hidden = false; }
  } finally {
    if (current()) { loading.hidden = true; button.disabled = false; data.setAttribute("aria-busy", "false"); }
  }
}
function dataViewShell(name, title, subtitle, controls) {
  document.getElementById("view").innerHTML = `<header class="view-header"><div><h1>${title}</h1><p>${subtitle}</p></div></header><form id="${name}-controls" class="toolbar">${controls}<button id="${name}-refresh" class="btn primary" type="submit">Refresh</button><span id="${name}-loading" class="loading-state" role="status" hidden><span class="spinner" aria-hidden="true"></span> Loading…</span></form><div id="${name}-error" class="error-banner" role="alert" hidden></div><div id="${name}-data"></div>`;
  document.getElementById(`${name}-controls`).addEventListener("submit", event => { event.preventDefault(); refreshView(); });
}
function persistRigsControls() {
  const values = {};
  for (const key of ["cost", "farm", "rig"]) values[key] = document.getElementById(`rigs-${key}`).value;
  for (const key of ["offline", "no_live_stats"]) values[key] = document.getElementById(`rigs-${key}`).checked;
  try { localStorage.setItem("minepick.rigs", JSON.stringify(values)); } catch { /* Session-only controls. */ }
  return values;
}
async function renderRigs(options = {}) {
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem("minepick.rigs") || "{}") || {}; } catch { /* Defaults. */ }
  if (!document.getElementById("rigs-controls")) {
    dataViewShell("rigs", "Rigs", "Per-GPU profitability and live mining stats", `<label class="field">Power cost ($/kWh)<input id="rigs-cost" type="number" step="0.01" placeholder="config default"></label><label class="field">Farm filter<select id="rigs-farm"></select></label><label class="field">Rig regex<input id="rigs-rig" placeholder="All rigs"></label>${toggle("rigs-offline", "Include offline")}${toggle("rigs-no_live_stats", "Skip live stats")}`);
    for (const key of ["cost", "rig"]) document.getElementById(`rigs-${key}`).value = typeof saved[key] === "string" ? saved[key] : "";
    for (const key of ["offline", "no_live_stats"]) document.getElementById(`rigs-${key}`).checked = saved[key] === true;
    for (const event of ["input", "change"]) document.getElementById("rigs-controls").addEventListener(event, persistRigsControls);
  }
  await fillFarmSelect("rigs-farm", typeof saved.farm === "string" ? saved.farm : "", options.refresh);
  const values = persistRigsControls(), params = new URLSearchParams();
  for (const key of ["cost", "farm", "rig"]) if (values[key].trim()) params.set(key, values[key].trim());
  for (const key of ["offline", "no_live_stats"]) if (values[key]) params.set(key, "1");
  if (options.refresh) params.set("refresh", "1");
  await loadDataView("rigs", `/api/hive?${params}`, options, payload => {
    const gpuColumns = [["gpu", "GPU"], ["best_coin", "Best coin"], ["best_profit_day", "Best $/day", fmtMoney, true], ["live_hash", "Live hash", fmtHash, true], ["live_power", "Live power", fmtW, true], ["live_profit_day", "Live $/day", fmtMoney, true]];
    document.getElementById("rigs-data").innerHTML = `<section class="stats-grid summary-strip">${[["GPUs", fmtNum(payload.gpus_total)], ["Profitable rigs", fmtNum(payload.profitable_rigs)], ["Cost $/kWh", fmtMoney(payload.cost)]].map(([label, value]) => `<article class="stat-card"><h2 class="stat-label">${label}</h2><strong class="stat-value">${value}</strong></article>`).join("")}</section>${payload.unmatched_models?.length ? `<aside class="warning-banner">Unmatched models: ${payload.unmatched_models.map(esc).join(", ")}</aside>` : ""}${skippedWarning(payload.skipped_farms, !(payload.rigs || []).length)}${dataWarnings(payload)}<div class="stack">${(payload.rigs || []).map((rig, index) => `<article class="card rig-card"><header class="card-header"><div><h2>${rig.pareto === true ? '<span class="pareto" aria-label="Pareto-efficient"></span> ' : ""}${esc(rig.rig)}</h2><p class="muted">${esc(rig.farm)} · ${rigStatus(rig.status)}</p></div><div class="rig-metrics"><span>${fmtW(rig.rig_watts)}</span>${rig.cpu_only ? "" : `<strong>Best ${fmtMoney(rig.rig_best_profit_day)}/day</strong>`}${rig.has_live_stats ? `<span class="live">LIVE ${fmtMoney(rig.rig_live_profit_day)}/day</span>` : ""}${rig.cpu_power_known === false ? ' <span class="muted">+? power</span>' : ""}</div></header><p class="rig-coins">Mining ${coinChips(rig.mining_coins)} · Split ${coinChips(Object.entries(rig.coin_split || {}).map(([coin, count]) => `${count}x${coin}`))}</p>${rig.cpu_only ? `<p class="muted">CPU-only rig${rig.cpu ? ` — ${esc(rig.cpu)}` : ""}${rig.cpu_hash ? ` · live ${fmtHash(rig.cpu_hash)}` : ""}</p>` : dataTable(`rig-gpus-${index}`, gpuColumns, rig.gpus || [])}</article>`).join("") || '<div class="panel empty-state">No rigs found. Adjust filters and refresh.</div>'}<section><div class="section-header"><h2>GPU models</h2></div>${dataTable("gpu-models", [["model", "Model"], ["count", "Count", fmtNum, true], ["best_coin", "Coin"], ["profit_day_each", "$/day each", fmtMoney, true]], payload.gpu_models || [])}</section></div>`;
  });
}
async function renderInventory(options = {}) {
  if (!document.getElementById("inventory-controls")) dataViewShell("inventory", "Inventory", "Every GPU across your configured farms", "");
  await loadDataView("inventory", `/api/inventory${options.refresh ? "?refresh=1" : ""}`, options, payload => {
    document.getElementById("inventory-data").innerHTML = dataWarnings(payload) + skippedWarning(payload.skipped_farms, !(payload.gpus || []).length) + dataTable("inventory-table", [["farm", "Farm"], ["rig", "Rig"], ["gpu", "GPU"], ["gpu_index", "Idx", fmtNum, true], ["status", "Status", rigStatus], ["mining_coins", "Mining", coinChips], ["live_hash", "Live hash", fmtHash, true], ["live_power", "Live power", fmtW, true]], payload.gpus || []);
  });
}
async function renderRankings(options = {}) {
  if (document.getElementById("rankings-panels")) {
    if (options.refresh) await Promise.all(["device", "coin"].filter(kind => document.getElementById(`rank-${kind}-query`).value.trim()).map(kind => runRanking(kind)));
    return;
  }
  document.getElementById("view").innerHTML = `<header class="view-header"><div><h1>Rankings</h1><p>Find the best coin for a device, or explore a coin</p></div></header><div id="rankings-panels" class="grid rankings-grid">${["device", "coin"].map(kind => `<section class="panel"><h2>${kind === "device" ? "Device" : "Coin"} rankings</h2><form id="rank-${kind}-form" class="ranking-form">${kind === "device" ? '<label class="field">Kind<select id="rank-device-kind">' + ["gpu", "cpu", "asic", "fpga", "depin"].map(value => `<option>${value}</option>`).join("") + '</select></label>' : ""}<label class="field">${kind === "device" ? "Device" : "Coin"}<input id="rank-${kind}-query" required aria-describedby="rank-${kind}-error" placeholder="${kind === "device" ? "5090" : "BTC"}"></label><span id="rank-${kind}-error" class="field-error" role="alert" hidden></span><label class="field">Power cost ($/kWh)<input id="rank-${kind}-cost" type="number" step="0.01" placeholder="config default"></label><button id="rank-${kind}-run" class="btn primary" type="submit" disabled>Run</button></form><div id="rank-${kind}-results"></div></section>`).join("")}</div>`;
  for (const kind of ["device", "coin"]) {
    document.getElementById(`rank-${kind}-query`).addEventListener("input", event => { document.getElementById(`rank-${kind}-run`).disabled = document.getElementById(`rank-${kind}-form`).getAttribute("aria-busy") === "true" || !event.target.value.trim(); });
    document.getElementById(`rank-${kind}-form`).addEventListener("submit", event => { event.preventDefault(); runRanking(kind); });
  }
}
async function runRanking(kind) {
  const form = document.getElementById(`rank-${kind}-form`), input = document.getElementById(`rank-${kind}-query`);
  const error = document.getElementById(`rank-${kind}-error`), button = document.getElementById(`rank-${kind}-run`);
  const results = document.getElementById(`rank-${kind}-results`);
  if (form.getAttribute("aria-busy") === "true") return;
  if (!input.value.trim()) { error.textContent = `Enter a ${kind}.`; error.hidden = false; input.setAttribute("aria-invalid", "true"); return; }
  const requestKey = `rank-${kind}`, request = viewRequests[requestKey] = (viewRequests[requestKey] || 0) + 1;
  const current = () => state.view === "rankings" && form.isConnected && viewRequests[requestKey] === request;
  // An explicit Run is a user action, so it forces a live hashrate.no call
  // (one estimate/coins call); the auto-refresh timer does not.
  const params = new URLSearchParams({ [kind]: input.value.trim(), refresh: "1" });
  if (kind === "device") params.set("kind", document.getElementById("rank-device-kind").value);
  const cost = document.getElementById(`rank-${kind}-cost`).value;
  if (cost.trim()) params.set("cost", cost.trim());
  error.hidden = true; input.removeAttribute("aria-invalid"); button.disabled = true;
  form.setAttribute("aria-busy", "true");
  button.innerHTML = '<span class="spinner" aria-hidden="true"></span> Running…';
  try {
    const payload = await api(`/api/rankings/${kind}?${params}`, { inlineValidation: true });
    if (!current()) return;
    const rows = payload.rows || [];
    const columns = kind === "device" ? [["device", "Model"], ["coin", "Coin"], ["yield_day", "Yield/day", value => esc(fmtNum(value, 8)), true], ["revenue_day", "Revenue $/day", fmtMoney, true], ["profit_day", "Profit $/day", fmtMoney, true]] : [...new Set(rows.slice(0, 8).flatMap(row => Object.keys(row)))].map(key => [key, key, /revenue|profit|price/i.test(key) ? fmtMoney : value => esc(value == null ? "–" : String(value)), /revenue|profit|price/i.test(key)]);
    results.innerHTML = dataWarnings(payload) + dataTable(`ranking-${kind}-table`, columns, rows); bindTables(results); markUpdated();
  } catch (failure) {
    if (current() && failure.status === 400) { error.textContent = [failure.error, failure.detail].filter(Boolean).join(": "); error.hidden = false; input.setAttribute("aria-invalid", "true"); }
  } finally {
    form.setAttribute("aria-busy", "false");
    button.textContent = "Run"; button.disabled = !input.value.trim();
  }
}
const settingsFields = [
  ["API KEYS", [["HASHRATE_NO_API_KEY", "hashrate.no API key", "secret"], ["HIVEOS_API_KEY", "HiveOS API key", "secret"]]],
  ["MINING", [["POWER_COST", "Power cost ($/kWh)", "number"], ["FARMS", "Farms", "text", "farm ids or names (same values as the Farm filter dropdown), empty = all"], ["COINS", "Coins", "text", "comma-separated tickers"]]],
  ["ADVANCED", [["MODEL_ALIASES", "Model aliases", "textarea", "HiveOSName=hashrate.noModel, ..."], ["OVERRIDES", "Overrides", "textarea", "Device=COIN=hashrate=Watts or Device=COIN=profit"], ["OCTOMINERS", "Octominers", "text", "rig-name regexes, comma-separated"], ["LOCAL_COINS_FILE", "Local coins file", "text", "path"], ["LIVE_STATS", "Live stats", "toggle"], ["OFFLINE", "Include offline", "toggle"]]]
];
let settingsSnapshot = "", settingsDirty = false, settingsSaving = false;
function settingsChanges() {
  return settingsFields.flatMap(([, fields]) => fields.map(([key, label, type]) => {
    const input = document.getElementById(`config-${key}`);
    if (type === "secret") {
      if (document.getElementById(`clear-${key}`).checked) return { key, clear: true };
      return input.value === "" ? { key, keep: true } : { key, value: input.value };
    }
    if (type === "toggle") return { key, value: input.checked ? "1" : "0" };
    return input.value === "" ? { key, clear: true } : { key, value: input.value };
  }));
}
function updateSettingsDirty() {
  settingsDirty = JSON.stringify(settingsChanges()) !== settingsSnapshot;
  document.getElementById("settings-dirty-dot").hidden = !settingsDirty;
  document.getElementById("settings-dirty-text").textContent = settingsDirty ? "unsaved changes" : "All changes saved";
}
function paintSettings(payload) {
  state.config = payload; settingsDirty = false;
  const entries = new Map(payload.keys.map(item => [item.key, item]));
  document.getElementById("view").innerHTML = `<header class="view-header"><div><h1>Settings</h1><p>Configuration for your next data refresh</p></div></header><form id="settings-form" class="stack">${settingsFields.map(([section, fields]) => `<section class="panel settings-section"><h2>${section}</h2><div class="settings-fields">${fields.map(([key, label, type, hint]) => {
    const item = entries.get(key) || { value: "", exists: false };
    const inputId = `config-${key}`;
    const error = `<span id="error-${key}" class="field-error" role="alert" hidden></span>`;
    if (type === "toggle") {
      const checked = item.value ? /^(1|true|yes)$/i.test(item.value) : key === "LIVE_STATS";
      return `<div>${toggle(inputId, label, checked)}${error}</div>`;
    }
    if (type === "secret") return `<div class="field"><label for="${inputId}">${label}</label><div class="secret-row"><input id="${inputId}" type="password" autocomplete="new-password" placeholder="${esc(item.exists && item.value ? item.value : "not set")}" aria-describedby="hint-${key} error-${key}"><button class="btn ghost secret-reveal" type="button" data-key="${key}" aria-label="Reveal ${label}" aria-pressed="false">👁</button></div><label class="clear-key"><input id="clear-${key}" type="checkbox"> clear key</label><small id="hint-${key}" class="hint">leave untouched to keep the current key</small>${error}</div>`;
    return `<div class="field"><label for="${inputId}">${label}</label>${type === "textarea" ? `<textarea id="${inputId}" aria-describedby="hint-${key} error-${key}">${esc(item.value || "")}</textarea>` : `<input id="${inputId}" type="${type}"${type === "number" ? ' step="0.01" min="0" max="1"' : ""} value="${esc(item.value || "")}" aria-describedby="hint-${key} error-${key}">`}<small id="hint-${key}" class="hint">${esc(hint || "Empty = config default")}</small>${error}</div>`;
  }).join("")}</div></section>`).join("")}<div class="save-bar"><button id="settings-save" class="btn primary" type="submit"><span id="settings-dirty-dot" class="unsaved-dot" hidden aria-hidden="true"></span>Save</button><span id="settings-dirty-text" class="muted" role="status">All changes saved</span><button id="settings-test" class="btn ghost" type="button">Test connections</button><div id="settings-connections" class="connection-results" role="status"></div></div></form><footer class="config-footer muted">Active config: <code>${esc(payload.file)}</code>${payload.is_default ? " · default discovery" : ""}</footer>`;
  settingsSnapshot = JSON.stringify(settingsChanges());
  const form = document.getElementById("settings-form");
  for (const event of ["input", "change"]) form.addEventListener(event, updateSettingsDirty);
  form.addEventListener("submit", event => { event.preventDefault(); saveSettings(); });
  for (const [, fields] of settingsFields) for (const [key, , type] of fields) {
    if (type !== "secret") continue;
    const input = document.getElementById(`config-${key}`), clear = document.getElementById(`clear-${key}`);
    clear.addEventListener("change", () => { input.disabled = clear.checked; });
    const replace = () => {
      if (settingsSaving) return;
      clear.checked = false; input.disabled = false; updateSettingsDirty();
    };
    for (const event of ["focus", "input"]) input.addEventListener(event, replace);
    // A disabled input cannot receive focus; clicking its row restores replacement mode.
    input.parentElement.addEventListener("pointerdown", event => {
      if (event.target === input && clear.checked && !settingsSaving) { replace(); input.focus(); }
    });
  }
  document.querySelectorAll(".secret-reveal").forEach(button => button.addEventListener("click", () => {
    const input = document.getElementById(`config-${button.dataset.key}`), reveal = input.type === "password";
    input.type = reveal ? "text" : "password"; button.setAttribute("aria-pressed", String(reveal));
    button.setAttribute("aria-label", `${reveal ? "Hide" : "Reveal"} key`);
  }));
  document.getElementById("settings-test").addEventListener("click", testConnections);
}
async function renderSettings() {
  // Never discard in-progress edits on nav Refresh or repeated tab clicks.
  if (document.getElementById("settings-form") && (settingsDirty || settingsSaving)) return;
  const request = viewRequests.settings = (viewRequests.settings || 0) + 1;
  const view = document.getElementById("view");
  view.innerHTML = '<div id="settings-loading" class="loading-state"><span class="spinner" aria-hidden="true"></span> Loading settings…</div>';
  try {
    const payload = await api("/api/config");
    if (state.view === "settings" && request === viewRequests.settings) paintSettings(payload);
  } catch (error) {
    if (state.view === "settings" && request === viewRequests.settings) view.innerHTML = '<div class="error-banner" role="alert">Unable to load settings. Use Refresh to retry.</div>';
  }
}
async function saveSettings() {
  if (settingsSaving) return;
  const form = document.getElementById("settings-form"), button = document.getElementById("settings-save");
  const changes = settingsChanges();
  form.querySelectorAll(".field-error").forEach(node => { node.hidden = true; node.textContent = ""; });
  form.querySelectorAll('[aria-invalid="true"]').forEach(node => node.removeAttribute("aria-invalid"));
  settingsSaving = true;
  // Prevent edits racing with the submitted snapshot.
  form.querySelectorAll("input, textarea, button").forEach(node => { node.disabled = true; });
  button.innerHTML = '<span class="spinner" aria-hidden="true"></span> Saving…';
  try {
    const payload = await api("/api/config", { method: "PUT", body: JSON.stringify({ changes }), inlineValidation: true });
    toast("Saved — applies on next data refresh", "success");
    state.config = payload;
    if (state.view === "settings" && form.isConnected) { paintSettings(payload); markUpdated(); }
  } catch (failure) {
    if (failure.status === 400) {
      const message = [failure.error, failure.detail].filter(Boolean).join(": ");
      const key = settingsFields.flatMap(([, fields]) => fields.map(([key]) => key)).find(key => message.includes(key));
      if (key && form.isConnected && state.view === "settings") {
        const fieldError = document.getElementById(`error-${key}`); fieldError.textContent = message; fieldError.hidden = false;
        document.getElementById(`config-${key}`).setAttribute("aria-invalid", "true");
      } else toast(message, "error");
    }
  } finally {
    settingsSaving = false;
    if (form.isConnected) {
      form.querySelectorAll("input, textarea, button").forEach(node => { node.disabled = false; });
      form.querySelectorAll('.clear-key input').forEach(clear => {
        document.getElementById(`config-${clear.id.slice("clear-".length)}`).disabled = clear.checked;
      });
      button.innerHTML = '<span id="settings-dirty-dot" class="unsaved-dot" hidden aria-hidden="true"></span>Save'; updateSettingsDirty();
    }
  }
}
async function testConnections() {
  const button = document.getElementById("settings-test"), output = document.getElementById("settings-connections");
  const request = viewRequests.connections = (viewRequests.connections || 0) + 1;
  button.disabled = true; button.innerHTML = '<span class="spinner" aria-hidden="true"></span> Testing…';
  try {
    const payload = await api("/api/config/test", { method: "POST" });
    if (state.view !== "settings" || !output.isConnected || request !== viewRequests.connections) return;
    output.innerHTML = [["hashrate_no", "hashrate.no"], ["hiveos", "HiveOS"]].map(([key, label]) => `<span class="chip connection-chip ${payload[key]?.ok ? "good" : "bad"}">${label}: ${payload[key]?.ok ? `ok${payload[key]?.detail ? ` <span class="muted">${esc(payload[key].detail)}</span>` : ""}` : esc(payload[key]?.detail || "failed")}</span>`).join(" ");
  } catch { /* api() displays the structured error; always restore the button. */
  } finally {
    if (button.isConnected) { button.disabled = false; button.textContent = "Test connections"; }
  }
}

async function router(options = {}) {
  const views = { dashboard: renderDashboard, rigs: renderRigs, inventory: renderInventory, rankings: renderRankings, settings: renderSettings };
  let route = window.location.hash.replace(/^#\//, "").split("?")[0];
  if (!Object.hasOwn(views, route)) {
    route = "dashboard";
    window.history.replaceState(null, "", "#/dashboard");
  }
  if (state.view === "settings" && route !== "settings" && settingsDirty) {
    toast("Unsaved changes — settings were not saved", "warning");
    settingsDirty = false;
  }
  state.view = route;
  resetRefreshTimer();
  document.title = `minepick · ${route[0].toUpperCase()}${route.slice(1)}`;
  document.querySelectorAll(".view-tabs a").forEach(link => {
    if (link.getAttribute("href") === `#/${route}`) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  });
  try { await views[route](options); }
  catch (error) {
    // api() already reports structured failures. Catch other renderer errors too.
    if (!error?.status && !error?.error) toast(error?.message || "Unable to render view", "error");
  }
}

function resetRefreshTimer() {
  clearInterval(state.refreshTimer);
  state.refreshTimer = null;
  if (state.refresh !== "off" && state.view === "dashboard") {
    state.refreshTimer = setInterval(() => {
      // Timer ticks re-render without forcing a refresh: the web/CLI caches
      // keep prices ~3 min fresh already, while a forced refresh costs live
      // hashrate.no + HiveOS calls. Only the Refresh button forces.
      if (state.view === "dashboard") return refreshView(false);
    }, Number(state.refresh) * 60 * 1000);
  }
}

async function refreshView(force = true) {
  if (state.refreshing) return;
  state.refreshing = true;
  const button = document.getElementById("refresh");
  if (button) button.disabled = true;
  try { await router({ refresh: force }); }
  finally { state.refreshing = false; if (button) button.disabled = false; resetRefreshTimer(); }
}

function init() {
  document.querySelector(".skip-link").addEventListener("click", event => {
    event.preventDefault();
    document.getElementById("view").focus();
  });
  try {
    const saved = localStorage.getItem("minepick.refresh");
    if (refreshIntervals.has(saved)) state.refresh = saved;
  } catch { /* Storage may be disabled; the console still works. */ }
  const select = document.getElementById("auto-refresh");
  select.value = state.refresh;
  select.addEventListener("change", () => {
    state.refresh = refreshIntervals.has(select.value) ? select.value : "off";
    try { localStorage.setItem("minepick.refresh", state.refresh); } catch { /* Session-only setting. */ }
    resetRefreshTimer();
  });
  document.querySelectorAll(".view-tabs a").forEach(link => {
    link.addEventListener("click", event => {
      if (link.getAttribute("href") === window.location.hash) {
        event.preventDefault();
        router();
      }
    });
  });
  document.getElementById("refresh").addEventListener("click", refreshView);
  resetRefreshTimer();
  router();
}
window.addEventListener("hashchange", () => router());
window.addEventListener("load", init);
