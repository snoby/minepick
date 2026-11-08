# minepick Web App Implementation Plan

> **For Hermes:** Use subagent-driven-development skill to implement this plan task-by-task.

**Goal:** Turn the `minepick.py` CLI into a dark, modern single-page web app with a FastAPI backend that wraps the CLI via subprocess, plus a Settings UI that edits the active `.minepick.env` config.

**Architecture:** FastAPI backend (`webapp/server.py`) serves a no-build vanilla-JS SPA (`webapp/static/`). The backend never re-implements mining logic — it runs `minepick.py` as a **subprocess** per request and returns its JSON. Subprocess-per-request means: zero refactor risk to the battle-tested CLI, fresh module state each call (no thread-safety issues with `_price_cache`/`_local_rows` globals), and config edits apply instantly because the CLI re-reads the env file at every process start. A `config_store.py` module edits the active env file (same search order as the CLI) preserving comments; a 60s in-process TTL cache makes tab switching snappy (`refresh=1` busts it).

**Tech Stack:** Python 3.14 (repo `.venv`), FastAPI + uvicorn + httpx (TestClient), pytest (already installed), vanilla JS/CSS SPA (no build step).

**Repo:** `~/Dropbox/home_work/src/minepick` (git, branch `main`). NOTE: `minepick.py` has pre-existing uncommitted modifications — never `git add -A`; always add specific files. Never commit `.minepick.env` (already gitignored).

**Conventions:** existing tests live in `tests/test_*.py` run via `.venv/bin/pytest`. Webapp tests go in `webapp/tests/` and are run the same way.

---

## Key facts the implementer needs

### Config file (what the Settings UI edits)
- Search order (first hit wins, mirrors `minepick.load_envfile()`): `$MINEPICK_ENV` → `~/.minepick.env` → `<repo_dir>/.minepick.env` → `./.minepick.env`. On this machine the active file is `<repo_dir>/.minepick.env` (mode 0600 — preserve mode on write).
- Keys (exact set from `minepick.ENV_KEYS`): `HASHRATE_NO_API_KEY, HIVEOS_API_KEY, POWER_COST, FARMS, MODEL_ALIASES, COINS, OVERRIDES, LIVE_STATS, OFFLINE, OCTOMINERS, LOCAL_COINS_FILE`
- File format: `KEY=VALUE` lines, `#` comments, blank lines allowed; values may be quoted with `'` or `"` (strip like the CLI does: `v.strip().strip("'\"")`).
- Secrets: `HASHRATE_NO_API_KEY`, `HIVEOS_API_KEY`.
- Toggles: `LIVE_STATS`, `OFFLINE` — CLI treats `0/false/no` as off, `1/true/yes` as on. Store as `1`/`0`.
- Subprocess runs with `cwd=repo_dir`, so the CLI's `<script_dir>/.minepick.env` rule finds the same file regardless of where uvicorn was started.

### CLI mapping (backend → minepick argv)
| Endpoint | argv |
|---|---|
| `/api/summary` | `--hive --summary --format json` + `--cost F` `--farm S` `--rig S` `--offline` `--no-live-stats` (only flags explicitly requested via query params) |
| `/api/hive` | `--hive --format json` + same optional flags |
| `/api/inventory` | `--hive --inventory-only --format json` |
| `/api/rankings/device` | `--kind K --device S [--cost F]` |
| `/api/rankings/coin` | `--coin S [--cost F]` |

- Cost/farm/rig params are OPTIONAL; when absent the CLI applies env-file defaults itself (POWER_COST / FARMS). Never inject defaults server-side.
- Exit codes: 0 ok; any stdout that parses as JSON with an `error` key = CLI-reported error → HTTP 502 `{"error": ..., "detail": ...}`. Exit 2 = hashrate.no quota (`hashrate_no_api`) → HTTP 429. Timeout (240s) → HTTP 504.
- Never log or return raw argv containing secrets (there are none in argv — keys come from the env file; keep it that way).

### API contract
```
GET  /api/health          → {"ok":true,"minepick":"<abs path>","config_file":"<abs path or null>","python":"3.x.y"}
GET  /api/config          → {"file":"<abs path>","is_default":bool,
                             "keys":[{"key","value","secret","masked","exists"}...]}   # value masked for secrets
PUT  /api/config          ← {"changes":[{"key","value"?,"clear"?,"keep"?}]}          # returns same shape as GET
POST /api/config/test     → {"hashrate_no":{"ok":bool,"detail":str},"hiveos":{"ok":bool,"detail":str}}
GET  /api/summary?cost=&farm=&rig=&offline=1&no_live_stats=1&refresh=1   → CLI summary JSON passthrough
GET  /api/hive?<same params>                                             → CLI full hive JSON passthrough
GET  /api/inventory?refresh=1                                            → CLI inventory JSON passthrough
GET  /api/rankings/device?kind=gpu&device=5090&cost=&refresh=1
GET  /api/rankings/coin?coin=BTC&cost=&refresh=1
```
- `/api/config` GET returns ALL 11 known keys (value `""` when unset, `exists` bool). Secrets: `masked: true`, `value` = last 4 chars only. UI must send `keep:true` for untouched secrets.
- PUT semantics: `keep:true` → skip; `clear:true` → remove key; else `value` → set. Validate POWER_COST parses as float in (0,1]. Write atomically (`.tmp` + `os.replace`), preserve 0600, preserve comment/blank lines in place, append new keys at end.
- `/api/config/test` probes with 15s timeout, stdlib urllib: hashrate.no → `GET https://hashrate.no/api/v2/coins?apiKey=KEY`; HiveOS → `GET https://api2.hiveos.farm/api/v2/farms` with `Authorization: Bearer KEY`. ok=true on HTTP 200 without `{title,detail}` error body; include HTTP status and a short reason on failure. Never echo the key in `detail`.
- TTL cache: `mine_runner` caches `(endpoint, frozenset(query.items()))` → `(timestamp, payload)` for `MINEPICK_WEB_TTL` seconds (default 60). `refresh=1` bypasses read, still writes. Cache in-process only.

### Frontend design system (dark, modern)
```css
:root{
  --bg:#0a0d12; --panel:#10151d; --panel2:#161d28; --border:#1f2937; --border2:#2a3648;
  --text:#e5e9f0; --muted:#8b95a7; --accent:#34d399; --accent-dim:#10b981;
  --good:#34d399; --warn:#fbbf24; --bad:#f87171; --live:#22d3ee;
  --radius:12px; --radius-sm:8px;
  font-feature-settings:"tnum"; /* tabular numerals for money columns */
}
```
- Layout: fixed top nav (brand `⛏ minepick`, view tabs, status dot, refresh button, auto-refresh select, last-updated) + max-width 1400px content. Cards: `--panel` bg, 1px `--border`, `--radius`, subtle hover lift. Tables: sticky header, zebra rows `rgba(255,255,255,.02)`, right-aligned numeric columns with tabular-nums, sortable via header click (▲/▼ indicator).
- Badges: `.live` (cyan, "LIVE"), `.optimal` (green dot ●), `.switch` (amber dot ○), `.pareto` (★ accent), `.chip` for coin split.
- Money: `$1,234.56`; negative → `--bad` + minus; unknown → `–`. Watts: `1,234 W`. `$`/W: 3 decimals.
- Views (hash router `#/dashboard` default, `#/rigs`, `#/inventory`, `#/rankings`, `#/settings`):
  1. **Dashboard** — replaces `./minepick.py --hive --summary --format table`. 4 stat cards (Fleet $/day mining now; Best-coin potential $/day with delta vs now; Profitable rigs x/y; GPUs total + unmatched-models warning chip). Switch-opportunity banner: total `+$/day` across switches (sum of gain_day where not null; "+? if some null"). Rigs table: Rig(★), GPUs, Mining, Best, Split, Status, $/day (LIVE badge when live_profit_day shown), Watts, $/day/W, +$/day if switched. Controls: cost override input (empty = config), farm filter, rig regex filter, include-offline checkbox, refresh. Auto-refresh select (off/5/10/30 min) persisted in localStorage.
  2. **Rigs** — from `/api/hive`: one card per rig (farm, rig name, status, mining coins, watts, profit) + inner per-GPU table (gpu, best coin, best $/day, live hash, live power, live $/day). `gpu_models` table below (Model, Count, Coin, $/day each). Unmatched models warning.
  3. **Inventory** — `/api/inventory` table: Farm, Rig, GPU, Index, Status, Mining coins, Live hash, Live power. Skipped-farms notice.
  4. **Rankings** — two panels: device ranking (kind select gpu/cpu/asic/fpga/depin, device text, cost, Run) and coin ranking (coin text, cost, Run); result tables from `rows`.
  5. **Settings** — form built from `/api/config`: API Keys section (masked, reveal 👁 toggle per secret, clear checkbox; hint "leave untouched to keep"), Mining prefs (POWER_COST number step 0.01, FARMS, COINS), Advanced (MODEL_ALIASES, OVERRIDES, OCTOMINERS, LOCAL_COINS_FILE textareas/inputs, LIVE_STATS + OFFLINE toggles). Sticky Save bar with unsaved-changes dot; Save → PUT with keep/clear semantics; "Test connections" → POST test, status chips (green/red per service). Toasts for save/test results. Show active config file path.
- `app.js` structure: `state = {config, summary, ...}`, `api(path, opts)` fetch wrapper (throws `{status, error, detail}`, toasts non-2xx), `toast(msg, kind)`, `router()` on hashchange, per-view `renderX()` functions, `fmtMoney/fmtW/fmtHash`, `sortState` per table. No frameworks, no external CDNs (must work offline on LAN).

---

## Task 1: Scaffold webapp (FastAPI skeleton + health + static stub)

**Objective:** `webapp/` exists, deps installed, uvicorn serves a stub page and `/api/health`.

**Files:** Create `webapp/server.py`, `webapp/requirements.txt`, `webapp/static/index.html` (stub), `webapp/tests/test_api.py`.

**Steps:**
1. `mkdir -p webapp/static webapp/tests`
2. `webapp/requirements.txt`:
```
fastapi>=0.115
uvicorn>=0.30
httpx>=0.27
```
3. Install into the EXISTING repo venv: `.venv/bin/pip install -r webapp/requirements.txt` (do NOT create a new venv).
4. `webapp/server.py` — minimal now, extended by later tasks:
```python
"""minepick web UI — FastAPI backend wrapping the minepick CLI."""
import os, sys
from pathlib import Path
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

REPO_DIR = Path(__file__).resolve().parent.parent
MINEPICK_CLI = Path(os.environ.get("MINEPICK_CLI", REPO_DIR / "minepick.py"))
STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="minepick web")

@app.get("/api/health")
def health():
    return {"ok": MINEPICK_CLI.is_file(), "minepick": str(MINEPICK_CLI),
            "python": sys.version.split()[0]}

app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
```
(Mount `/` LAST so `/api/*` routes win.)
5. Stub `webapp/static/index.html`: valid HTML5, `<h1>minepick</h1>`, dark `background:#0a0d12;color:#e5e9f0`.
6. `webapp/tests/test_api.py`:
```python
import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.setdefault("MINEPICK_CLI", os.path.join(os.path.dirname(__file__), "..", "..", "minepick.py"))
from fastapi.testclient import TestClient
from server import app
client = TestClient(app)

def test_health_ok():
    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["minepick"].endswith("minepick.py")
```
7. Run: `cd ~/Dropbox/home_work/src/minepick && .venv/bin/pytest webapp/tests/test_api.py -q` → 1 passed.
8. Smoke: `.venv/bin/python -m uvicorn server:app --app-dir webapp --port 8787` background; `curl -s localhost:8787/api/health` → ok; kill it.
9. Commit: `git add webapp && git commit -m "web: scaffold FastAPI backend with health endpoint"`

## Task 2: config_store.py — env file read/write/mask

**Objective:** Module that discovers/reads/edits the active `.minepick.env` with the same semantics as the CLI, tests first.

**Files:** Create `webapp/config_store.py`, `webapp/tests/test_config_store.py`.

**Steps:**
1. Write failing tests (`webapp/tests/test_config_store.py`) covering: discovery honors `MINEPICK_ENV`; reading strips quotes and keeps `#` comments; setting existing key replaces in place; setting new key appends; clearing key removes its line but keeps comments; masked secrets expose only last 4; round-trip preserves unknown keys (e.g. `FOO=bar`) and comments; write is atomic and preserves 0600 mode. Use `tmp_path` + `monkeypatch.setenv("MINEPICK_ENV", str(tmp))` per test.
2. Implement `config_store.py`:
```python
ENV_KEYS = ("HASHRATE_NO_API_KEY", "HIVEOS_API_KEY", "POWER_COST", "FARMS",
            "MODEL_ALIASES", "COINS", "OVERRIDES", "LIVE_STATS", "OFFLINE",
            "OCTOMINERS", "LOCAL_COINS_FILE")
SECRET_KEYS = {"HASHRATE_NO_API_KEY", "HIVEOS_API_KEY"}
def discover_env_file() -> str        # MINEPICK_ENV → ~/.minepick.env → REPO_DIR/.minepick.env → ./.minepick.env; '' if none
def read_raw(path) -> list[str]       # raw lines
def parse_value(v) -> str             # strip quotes like the CLI
def read_config(path) -> dict         # {key: value} via parse_value
def masked(key, value) -> str         # f"••••{value[-4:]}" for secrets else value
def apply_changes(path, changes) -> dict
    # changes: list of {key, value?|clear?|keep?}; validate key in ENV_KEYS;
    # POWER_COST must parse float in (0,1]; LIVE_STATS/OFFLINE coerce truthy→"1" falsy→"0";
    # rewrite: update in place, append new, drop cleared; atomic via tmp+os.replace; chmod 0600
def config_payload(path) -> dict      # the GET /api/config shape: file,is_default,keys[]
```
3. Run: `.venv/bin/pytest webapp/tests/test_config_store.py -q` → all pass.
4. Commit: `git add webapp/config_store.py webapp/tests/test_config_store.py && git commit -m "web: config_store for .minepick.env read/write with secret masking"`

## Task 3: Config + connection-test API

**Objective:** Wire `GET/PUT /api/config`, `POST /api/config/test`, extend health with `config_file`.

**Files:** Modify `webapp/server.py`, `webapp/tests/test_api.py` (extend).

**Steps:**
1. Tests first: PUT set/change/clear round-trip against a tmp env file (`MINEPICK_ENV` monkeypatched); invalid key → 400; POWER_COST `abc` → 400; secret GET value never contains more than last 4 chars; `/api/config/test` with both keys unset → both ok:false with helpful detail (mock-free: it just reports "not configured"); with `MINEPICK_TEST_PROBE_OK=1` env the probe function returns canned ok (probe function is a module-level `probe(url, headers)` so tests monkeypatch `server.probe`).
2. Implementation notes: import `config_store`; PUT body pydantic `Change(key: str, value: str|None = None, clear: bool=False, keep: bool=False)`. After PUT return `config_payload`. `/api/config/test` builds probes from `read_config()`; detail strings must not include key material (`f"HTTP {code}"` / `f"{type(e).__name__}: {e}"` truncated to 200 chars).
3. Run full `webapp/tests` → green. Commit: `git add webapp/server.py webapp/tests/test_api.py && git commit -m "web: config API + connection tests"`

## Task 4: mine_runner.py + data endpoints

**Objective:** Subprocess wrapper with TTL cache; `/api/summary`, `/api/hive`, `/api/inventory`, `/api/rankings/device`, `/api/rankings/coin`.

**Files:** Create `webapp/mine_runner.py`, `webapp/tests/test_mine_runner.py`; modify `webapp/server.py`, `webapp/tests/test_api.py`.

**Steps:**
1. Tests first with a FAKE CLI: fixture writes `fake_minepick.py` printing `{"mode":"summary",...}` when argv contains `--summary`, else `{"error":"boom"}` and exit 3; another prints error JSON with exit 2 (quota). Tests cover: happy path returns parsed JSON; argv built exactly as the mapping table (assert list contents); CLI `error` JSON → RuntimeError with payload; exit 2 → quota error type; cache: two calls → one subprocess run (count executions via a counter file the fake CLI appends to); `refresh=1` → re-runs; timeout (fake sleeps, timeout=0.2) → TimeoutError.
2. `mine_runner.py`:
```python
def build_argv(endpoint, params) -> list[str]   # per mapping table; omit unset optionals
def run_cli(argv, timeout=None) -> dict          # cwd=REPO_DIR, [sys.executable, str(MINEPICK_CLI), *argv],
                                                 # stdout JSON; error-json/exit!=0/timeout → typed exceptions
def cached(endpoint, params, refresh=False) -> dict  # TTL cache (MINEPICK_WEB_TTL, default 60), refresh bypasses read
```
3. Endpoints in `server.py` are thin: `return mine_runner.cached("summary", dict(q), refresh=q.get("refresh")=="1")`; map exceptions → 502/429/504 JSON. `GET /api/rankings/device` requires `device` (422 via explicit check), `/api/rankings/coin` requires `coin`.
4. Extend `webapp/tests/test_api.py`: monkeypatch `mine_runner.run_cli` to return canned summary; hit `/api/summary?cost=0.1&farm=123` asserting the canned payload + that argv passed to run_cli matched the table (capture via monkeypatched wrapper). Also 502 mapping when run_cli raises CliError.
5. Run full webapp tests → green. Commit: `git add webapp/mine_runner.py webapp/server.py webapp/tests/ && git commit -m "web: subprocess runner + data endpoints"`

## Task 5: Frontend shell — dark theme, nav, router

**Objective:** SPA shell with hash routing, fetch helper, toasts, and the full design system. **Load `skill_view(name='claude-design')` before writing code** and apply its conventions to the tokens/layout spec above.

**Files:** Create `webapp/static/index.html`, `webapp/static/styles.css`, `webapp/static/app.js`.

**Steps:**
1. `index.html`: top nav (brand ⛏ minepick • tabs Dashboard/Rigs/Inventory/Rankings/Settings • status dot • last-updated • auto-refresh select • Refresh button) + `<main id="view">` + toast container. Script/stylesheet local only — NO CDNs.
2. `styles.css`: full design system per tokens above — nav, cards, stat cards, tables (sticky header, zebra, sortable headers, right-aligned numeric), badges (live/optimal/switch/pareto/chip), buttons (primary accent, ghost), inputs, toggles, toasts, spinner, responsive collapse to cards under 800px for rigs table.
3. `app.js`: `state`, `api()` wrapper (JSON, error toast with CLI error text, sets status dot: green ok / red error / amber quota), `toast()`, hash router calling `renderDashboard/renderRigs/renderInventory/renderRankings/renderSettings` (stubs now), `fmtMoney/fmtW/fmtHash/fmtNum`, sortable-table helper, `markUpdated()`.
4. Verify: run server, open `http://localhost:8787`, tabs switch on click + hash, no console errors (check via `curl` that all 3 static files serve 200).
5. Commit: `git add webapp/static && git commit -m "web: dark SPA shell with router and design system"`

## Task 6: Dashboard view

**Objective:** Dashboard reproduces `--hive --summary --format table` in rich UI form.

**Files:** Modify `webapp/static/app.js` (and styles.css if a component needs it).

**Steps:**
1. `renderDashboard()`: controls (cost input number step .01 placeholder "config", farm input, rig regex input, offline checkbox) → build query string; `GET /api/summary?...`; render 4 stat cards + switches banner + rigs table from payload (`rigs[]`, `switches[]` keyed by rig).
2. Exact column semantics from summary payload: `profit_day`=best-coin potential; `live_profit_day` (nullable) shown with LIVE badge when present; `already_mining` → `● optimal` green else `○ mixed/switch` amber; `pareto` → ★ accent (null → no star); `coin_split` → chips `2xPRL 1xXEL`; gain column from `switches` map (`+$/x.xx` green, null → `+? (coin data missing)` muted, no row → `–`); `source` live/estimate.
3. Sortable columns, default `$/day` desc. Loading spinner; error banner keeps last data with stale timestamp. Auto-refresh timer honoring localStorage `minepick.refresh` (off/5/10/30); manual Refresh button busts cache (`refresh=1`) and resets timer.
4. Verify: with real env, `curl 'localhost:8787/api/summary'` returns real summary; then visually check rendered numbers match `./minepick.py --hive --summary --format table` output for the same run (values may differ slightly between runs due to live stats — same magnitude/shape is the bar).
5. Commit: `git add webapp/static/app.js && git commit -m "web: dashboard view with fleet stats and rigs table"`

## Task 7: Rigs, Inventory, Rankings views

**Objective:** Three remaining data views.

**Files:** Modify `webapp/static/app.js` (+ styles.css for rig cards).

**Steps:**
1. `renderRigs()`: `/api/hive` → rig cards (header: name, farm, status dot, mining coins, watts, best $/day, live $/day) + per-GPU subtable (`gpus[]`: gpu, best_coin, best_profit_day, live_hash, live_power, live_profit_day); `gpu_models` table; unmatched-models warning listing names; pareto star on card.
2. `renderInventory()`: `/api/inventory` → table (Farm, Rig, GPU, Index, Status ●/○, Mining, Live hash, Live power); skipped farms as warning banner.
3. `renderRankings()`: device form (kind select from gpu/cpu/asic/fpga/depin, device text required, cost optional) → `/api/rankings/device`; coin form → `/api/rankings/coin`; render `rows` as generic table (union of keys across first rows; format known money fields).
4. Hash formatting: raw H/s → `kH/MH/GH` auto-scale.
5. Verify via curl-backed stubs or live server; no console errors. Commit: `git add webapp/static && git commit -m "web: rigs, inventory, rankings views"`

## Task 8: Settings view

**Objective:** Full config editor wired to `/api/config` with masked secrets and connection tests.

**Files:** Modify `webapp/static/app.js` (+ styles.css for form layout).

**Steps:**
1. `renderSettings()`: fetch `/api/config`; render sections: **API Keys** (HASHRATE_NO_API_KEY, HIVEOS_API_KEY — masked value `••••abcd`, reveal 👁 swaps to real value only if `masked:false`… NOTE: server masks always; reveal just shows last-4 + "unchanged unless edited"; each secret row gets a `clear` checkbox), **Mining** (POWER_COST number, FARMS, COINS), **Advanced** (MODEL_ALIASES, OVERRIDES, OCTOMINERS, LOCAL_COINS_FILE, LIVE_STATS toggle, OFFLINE toggle).
2. Dirty tracking: compare form vs loaded → unsaved dot on Save button + nav warning.
3. Save → PUT `changes[]`: secrets untouched → `keep:true`; cleared checkbox → `clear:true`; edited → `value`. Non-secret inputs → `value` (empty string = clear). Toggles → `"1"/"0"`. On success: toast "saved — applies on next refresh", re-render from response.
4. "Test connections" → POST `/api/config/test` → two chips (hashrate.no / HiveOS green+detail or red+detail).
5. Show active config file path + `is_default` note.
6. Verify: save POWER_COST change, confirm file updated (grep via curl GET + value visible in next summary run), undo. Commit: `git add webapp/static && git commit -m "web: settings view with config editing and connection tests"`

## Task 9: run.sh + README

**Files:** Create `webapp/run.sh` (executable), `webapp/README.md`; append section to repo `README.md`.

**Steps:**
1. `run.sh`:
```bash
#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
HOST="${HOST:-127.0.0.1}"; PORT="${PORT:-8787}"
exec .venv/bin/python -m uvicorn server:app --app-dir webapp --host "$HOST" --port "$PORT"
```
2. `webapp/README.md`: what it is, quickstart (`./webapp/run.sh` → http://localhost:8787), API table, config-file semantics, SECURITY note (binds localhost; UI edits real API keys — do not expose without auth), TTL/caching notes, troubleshooting (quota errors, 504 timeouts).
3. Repo `README.md`: short "## Web UI" section pointing at `webapp/`.
4. Commit: `git add webapp/run.sh webapp/README.md README.md && git commit -m "web: run script and docs"`

## Task 10: Final integration verification (controller-run)

1. `.venv/bin/pytest webapp/tests -q` → all green; also `run_tests.sh` still green (no regression to CLI tests).
2. Launch `webapp/run.sh` in background; curl `/api/health`, `/api/config` (assert secrets masked), `/api/summary?refresh=1` (real hashrate.no + HiveOS), `/api/rankings/coin?coin=BTC`.
3. Open in browser, screenshot Dashboard + Settings; verify dark theme, live numbers, no console errors.
4. Final integration reviewer subagent over the whole `webapp/` tree.
5. Report to user with MEDIA screenshot.
