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
function renderDashboard() { renderPlaceholder("Dashboard"); }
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
  if (state.refresh !== "off") state.refreshTimer = setInterval(refreshView, Number(state.refresh) * 60 * 1000);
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
