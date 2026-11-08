"use strict";

const state = {
  config: null, summary: null, hive: null, inventory: null, rankings: null,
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
  let response;
  try {
    const headers = new Headers(opts.headers || {});
    headers.set("Accept", "application/json");
    if (opts.body != null && !(opts.body instanceof FormData) && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }
    response = await fetch(path, { ...opts, headers });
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
    toast([failure.error, failure.detail].filter(Boolean).join(": "), "error");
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

function renderPlaceholder(name) {
  const view = document.getElementById("view");
  view.innerHTML = `<header class="view-header"><div><h1>${name}</h1><p>minepick fleet console</p></div></header>
    <section class="panel empty-state" aria-label="${name} placeholder"><h2>${name} view</h2><p>This view is not connected yet. Data and controls will appear here once the view is implemented.</p></section>`;
}
let dashboardRequest = 0;
let dashboardUpdatedAt = null;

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
        <label class="field">Farm filter<input id="dash-farm" name="farm" type="text" placeholder="All configured farms"></label>
        <label class="field">Rig regex<input id="dash-rig" name="rig" type="text" placeholder="All rigs"></label>
        <label class="toggle"><input id="dash-offline" name="offline" type="checkbox">Include offline</label>
        <button id="dash-refresh" type="submit" class="btn primary">Refresh</button>
        <span id="dashboard-loading" role="status" hidden><span class="spinner" aria-hidden="true"></span> Loading fleet…</span>
      </form>
      <div id="dashboard-error" class="error-banner" role="alert" hidden></div>
      <div id="dashboard-data"></div>`;
    for (const key of ["cost", "farm", "rig"]) document.getElementById(`dash-${key}`).value = typeof saved[key] === "string" ? saved[key] : "";
    document.getElementById("dash-offline").checked = saved.offline === true;
    const form = document.getElementById("dashboard-controls");
    form.addEventListener("input", persistDashboardControls);
    form.addEventListener("change", persistDashboardControls);
    form.addEventListener("submit", event => { event.preventDefault(); refreshView(); });
    if (state.summary) paintDashboard(state.summary);
  }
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
  const singleFarm = new Set(rigs.map(rig => rig.farm)).size <= 1;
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
      ${cell("Status", rig.already_mining ? '<span class="optimal">optimal</span>' : '<span class="switch">mixed/switch</span>', rig.already_mining ? "optimal" : "mixed/switch")}
      ${cell("$/day", `${live ? fmtMoney(profit) : `<strong>${fmtMoney(profit)}</strong>`} ${live ? '<span class="live">LIVE</span>' : ""}<span class="profit-source muted">${esc(live ? "live" : "estimate")}</span>`, profit, true)}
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
    ${(summary.skipped_farms || []).length ? `<aside class="warning-banner">Skipped farms: ${summary.skipped_farms.map(item => `${esc(item.farm || item.farm_id)} — ${esc(item.reason)}`).join("; ")}</aside>` : ""}
    <section aria-label="Fleet rigs"><div class="section-header"><h2>Rigs</h2><span class="muted">${esc(rigs.length)} rigs</span></div>
      ${rigs.length ? `<div class="table-wrap"><table id="dashboard-rigs" class="rigs-table"><thead><tr>${columns.map(([key, label, number]) => `<th scope="col" data-sort="${key}"${number ? ' data-type="number" class="numeric"' : ""}>${esc(label)}</th>`).join("")}</tr></thead><tbody>${rows}</tbody></table></div>` : '<div class="panel empty-state"><h3>No rigs found</h3><p>Adjust the farm or rig filters, or include offline rigs, then refresh.</p></div>'}
    </section>`;
  const table = document.getElementById("dashboard-rigs");
  if (table) {
    if (!sortState[table.id]) sortState[table.id] = { key: "profit", direction: "desc" };
    sortableTable(table);
  }
}
function renderRigs() { renderPlaceholder("Rigs"); }
function renderInventory() { renderPlaceholder("Inventory"); }
function renderRankings() { renderPlaceholder("Rankings"); }
function renderSettings() { renderPlaceholder("Settings"); }

async function router(options = {}) {
  const views = { dashboard: renderDashboard, rigs: renderRigs, inventory: renderInventory, rankings: renderRankings, settings: renderSettings };
  let route = window.location.hash.replace(/^#\//, "").split("?")[0];
  if (!Object.hasOwn(views, route)) {
    route = "dashboard";
    window.history.replaceState(null, "", "#/dashboard");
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
      if (state.view === "dashboard") return refreshView();
    }, Number(state.refresh) * 60 * 1000);
  }
}

async function refreshView() {
  if (state.refreshing) return;
  state.refreshing = true;
  const button = document.getElementById("refresh");
  button.disabled = true;
  try { await router({ refresh: true }); }
  finally { state.refreshing = false; button.disabled = false; resetRefreshTimer(); }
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
