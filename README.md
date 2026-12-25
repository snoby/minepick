# minepick

Fetch + rank mining profitability from [hashrate.no](https://hashrate.no), optionally joined against your live [HiveOS](https://hiveos.farm) farm inventory. Pure Python 3 stdlib — no dependencies, one file.

```
$ ./minepick.py --hive --summary --format table

Fleet: iotapi322's OctoOnly  @ $0.08/kWh
Profit: $146.74/day  $4402.28/month  |  15 profitable rigs, 75 GPUs

  Rig              | GPUs | Mining  | Best | Split  | Status         | $/day  | $/month | +$/day if switched
  -----------------+------+---------+------+--------+----------------+--------+---------+-------------------
  cmp-170hx-3      |   11 | -       | PRL  | PRLx11 | ○ mixed/switch | $30.39 | $911.60 |                      -
  rental-01-4090   |    3 | PEARL   | PRL  | PRLx3  | ● optimal      | $18.00 | $540.11 |                      -
  hive-cmp-100-210 |    8 | quantus | QUAN | QUANx8 | ● optimal      | $13.00 | $389.99 |                      -
  rtx3080ti        |    6 | quantus | PRL  | PRLx6  | ○ mixed/switch | $12.08 | $362.37 |                 +$0.74
  ...
```

## Features

- **One API fetch for the whole fleet** — full device estimate table pulled once, matched locally against your HiveOS GPUs by fuzzy slug (with a fixup table for common HiveOS model names).
- **Custom hashrates honored** — for coins you care about (`COINS`), minepick re-fetches the per-coin estimate endpoint, which is where hashrate.no stores *your* account-level custom hashrates, and keeps whichever profit is higher.
- **Live stats join** — per-GPU live hashrate and power draw from online HiveOS rigs, used to compute *measured* profit for the coin you're actually mining (HiveOS reports hash in 1/1024 H/s units; minepick handles the scaling).
- **Octominer wall-power allocation** — for chassis rigs, rig wall power (which includes fans + PSU overhead) is allocated proportionally to each GPU's power share, so live profit isn't overstated.
- **Local overrides** — hard-set `Device=COIN=hashrate=watts` ground truth for anything the API doesn't model correctly.
- **Quota-resilient** — tiered disk cache (`~/.cache/minepick`: prices 3 min, estimates 30 min, benchmarks 6 h, HiveOS 2 min; tunable via `MINEPICK_*_TTL`), error bodies are never cached, and the last good response is served stale if the API fails or you hit your monthly quota. `--refresh` makes prices, estimates and HiveOS live for one run.
- **API-efficient** — one unfiltered `/coins` call serves all price lookups; yield-per-hashrate is derived once from the main estimate payload and reused for gap-filling and overrides.

## Requirements

- Python 3.8+ (stdlib only)
- A hashrate.no API key — https://www.hashrate.no/c/api
- A HiveOS personal API key (for `--hive`) — https://api2.hiveos.farm personal API key

## Setup

```bash
git clone https://github.com/snoby/minepick.git
cd minepick
cp .minepick.env.example .minepick.env   # or ~/.minepick.env
chmod 600 .minepick.env                  # it contains API keys
$EDITOR .minepick.env
```

Env-file search order (first hit wins; real environment variables override the file):

1. `$MINEPICK_ENV`
2. `~/.minepick.env`
3. `.minepick.env` next to the script
4. `./.minepick.env` in the working directory

## Usage

```
# Single device ranking (best coins for a 5090 at $0.10/kWh)
./minepick.py --kind gpu --device 5090 --cost 0.10

# Single coin
./minepick.py --coin BTC

# Whole-fleet ranking vs HiveOS (JSON output)
./minepick.py --hive

# Compact per-rig rollup as an ASCII table
./minepick.py --hive --summary --format table

# Filter to specific farms (ids or name substrings) and a rig regex
./minepick.py --hive --farm 4397082 --rig "cmp|airbox" --summary --format table

# Just list the GPU inventory, no profitability join
./minepick.py --hive --inventory-only

# Include offline rigs; skip live hashrate/power polling
./minepick.py --hive --summary --format table --offline --no-live-stats
```

### Reading the summary table

| Column | Meaning |
|---|---|
| Mining | coin(s) currently on the rig's flight sheet |
| Best | best-profit coin per the estimate table |
| Split | per-GPU best-coin count, e.g. `PRLx6` |
| Status | `● optimal` = already mining the best coin · `○ mixed/switch` = not |
| $/day | live-measured profit (cyan, "live") if the rig is online, else estimate |
| +$/day if switched | estimated gain from switching to the best coin — `-` when already optimal, `+? (coin data missing)` when hashrate.no has no profit row for your current coin on that GPU model (gain honestly not computable) |

### Full CLI reference

```
--kind {gpu,cpu,asic,fpga,depin}   device class (default gpu)
--device NAME                      single device, e.g. '5090', 'CMP 170HX'
--coin TICKER                      limit to one coin
--cost FLOAT                       power cost $/kWh (default from POWER_COST)
--limit N                          max rows (default 50)
--top                              single best row only
--hive                             pull HiveOS inventory and join
--farm IDS|NAMES                   farm filter (comma-separated ids or name substrings)
--rig REGEX                        rig name regex filter
--inventory-only                   list GPUs only, no profitability join
--summary                          compact per-rig rollup
--format {json,table}              output format (default json)
--offline                          include offline rigs
--no-live-stats                    skip live hashrate/power polling
--raw                              emit the hashrate.no payload unmodified
--refresh                          refresh prices/estimates/HiveOS live (benchmarks stay cached)
```

## Configuration (env file)

See **[.minepick.env.example](.minepick.env.example)** for the fully commented reference — every key with examples.

| Key | Purpose |
|---|---|
| `HASHRATE_NO_API_KEY` | **required** — hashrate.no API key |
| `HIVEOS_API_KEY` | required for `--hive` — HiveOS personal API key |
| `POWER_COST` | default $/kWh, e.g. `0.08` |
| `FARMS` | default `--farm` filter |
| `COINS` | preferred coins — triggers the per-coin refetch that picks up your custom hashrates, plus local gap-filling |
| `MODEL_ALIASES` | `HiveOS Name=hashrate.no Model` mapping pairs |
| `OVERRIDES` | `Device=COIN=hashrate=watts` ground truth (or legacy `Device=COIN=profit`) |
| `OCTOMINERS` | rig-name regexes treated as chassis rigs (wall-power allocation) |
| `LIVE_STATS` | `0` disables live polling (same as `--no-live-stats`) |
| `OFFLINE` | `1` includes offline rigs (same as `--offline`) |
| `MINEPICK_CACHE_TTL` | estimate-table cache seconds (default `1800`); `0` = always refetch |
| `MINEPICK_PRICE_TTL` | `/coins` price cache seconds (default `180` — prices move) |
| `MINEPICK_BENCH_TTL` | `/benchmarks` cache seconds (default `21600` — near-static) |
| `MINEPICK_HIVE_TTL` | HiveOS inventory/worker-detail cache seconds (default `120`) |
| `MINEPICK_QUOTA_BACKOFF` | seconds to remember a recognised account-level refusal (quota exceeded, plan limit, bad key) before retrying (default `60`) |
| `MINEPICK_HIVE_STALE_MAX` | oldest HiveOS cache copy served when the API fails, in seconds (default `900`) |
| `MINEPICK_STALE_MAX` | oldest hashrate.no cache copy served when a live fetch fails, in seconds (default `86400`); `0` disables stale fallback |
| `MINEPICK_REFRESH_BENCHMARKS` | `1` makes `--refresh` refetch `/benchmarks` too (default off) |

`MINEPICK_*` variables are read at startup, before the env file is loaded — set them in
the real environment (shell, systemd unit), not in `.minepick.env`.

### Example env

```bash
HASHRATE_NO_API_KEY=your_key_here
HIVEOS_API_KEY=your_key_here
POWER_COST=0.08
FARMS=4397082,OctoOnly
COINS=PRL,QUAN,EPIC,QTC
OCTOMINERS=airbox,cmp-100,hive-cmp-100-210
OVERRIDES=My OC'd 5090=PRL=1350000000=430,cmp170hx8gb=QUAN=14000000=245
```

## How matching works

HiveOS GPU model names are normalized (`NVIDIA GeForce RTX 4090` → `4090`) and matched
against hashrate.no device slugs via: exact slug → `MODEL_ALIASES` → `SLUG_FIXES` table →
substring fallback. Anything unmatched is reported in `unmatched_models` (JSON) /
`Unmatched models:` (table) so you can add an alias rather than silently miss GPUs.

## Caching & quota behavior

- Responses are cached on disk at `~/.cache/minepick`. Cache keys are the request URL
  with `apiKey` stripped (a key rotation does not cold-start prices or benchmarks) and
  `powerCost` stripped except on the `*Estimates` endpoints (it does not change `/coins`
  or `/benchmarks` payloads). The `*Estimates` payloads carry your account's custom
  hashrates, so a short hash of the API key stays in their key — another account never
  reuses them.
- TTLs are per resource: `/coins` prices 3 min (`MINEPICK_PRICE_TTL`), estimate tables
  30 min (`MINEPICK_CACHE_TTL`), `/benchmarks` 6 h (`MINEPICK_BENCH_TTL`), HiveOS
  inventory + worker detail 2 min (`MINEPICK_HIVE_TTL`). `MINEPICK_CACHE_TTL=0` means
  always refetch. HiveOS falls back to a cached copy up to `MINEPICK_HIVE_STALE_MAX`
  (900 s) old when the API fails, with a stderr note.
- `--refresh` drops prices, estimates and HiveOS to live for that run; `/benchmarks`
  stay on their long TTL (one call per coin, near-static) — set
  `MINEPICK_REFRESH_BENCHMARKS=1` to force them live too. The web UI's Refresh button
  passes `--refresh` through, so a click produces fresh prices and live HiveOS data.
- After a cold miss, the per-coin benchmark calls, the `COINS` estimate refetches and the
  per-worker HiveOS detail calls are fetched concurrently (8 at a time) instead of one
  after another; the `/cpuEstimates` table is only fetched when the fleet actually has
  CPU-only workers.
- hashrate.no reports monthly-quota errors as HTTP 200 with `{"title": ..., "detail":
  "Monthly usage exceeded"}`. minepick detects that shape (and other account-level
  refusals such as a bad key or plan limit — not per-coin "Coin not found" misses),
  never caches error bodies, and does **not** delete the last good cached copy — so a
  quota block degrades to stale data instead of nothing. A recognised refusal is
  remembered for `MINEPICK_QUOTA_BACKOFF` seconds so one block costs one failed call,
  not one per endpoint.
- Stale fallback is age-limited (`MINEPICK_STALE_MAX`, 24 h) and reported: serving
  an old copy prints a warning on stderr and adds a `stale_warnings` entry to JSON
  output; the web UI renders it as a warning banner. Failures that a helper swallows
  (a missing benchmark, price or HiveOS worker detail) are collected and reported at
  the end of the run — stderr warnings and, in JSON output, a `fetch_warnings` list —
  so partial data never looks complete.
- Cold-cache cost, in stages: the main estimate table (one call), then the per-coin
  `/benchmarks` calls concurrently (8 at a time), then the preferred-coin estimate
  lookups concurrently, then the missing-yield `/coins` lookups concurrently — the
  `/coins` list itself is fetched once, lazily, on the first price lookup. Everything
  else is local math.

## Exit codes

- `0` — success
- `1` — general error (HTTP error, missing keys) — JSON `{"error": ...}` on stdout
- `2` — hashrate.no quota exceeded

## Tests

```bash
./run_tests.sh          # 24 unit tests, no network / API keys needed
```

The suite uses canned fixture data (real hashrate.no payload shapes, slimmed) and
monkeypatches the HTTP layer — it covers parsing, slug matching/aliases, ranking,
the COINS custom-hasrate pipeline, OVERRIDES math, cache/quota behavior, and table
output. `run_tests.sh` reuses `.venv` if pytest is there, else falls back to a
system pytest, else creates a venv. Regenerate fixtures from a real cache with
`python3 scripts/extract_fixtures.py`.

## minesignal — switch signals & backtest

`minesignal.py` reads each coin's daily history off its public hashrate.no page
(no API quota) and emits a trading-style verdict per coin, as JSON only:

| field | meaning |
|---|---|
| `regime_ratio` | robust z of log revenue vs a rolling median/MAD baseline that ended 7d ago (skip excludes an in-progress pump; MAD floored at log(1.05) so flat series don't explode) |
| `regime_median` | raw revenue median of that baseline — feeds the absolute collapse gate |
| `divergence_7d/3d` | price momentum minus yield momentum — positive = price running ahead of hashrate |
| `verdict` | `open` (rev > 1.1x baseline AND div7 ≥ 10), `closed`, `fade`, `abandon` (regime ≤ −2.0 OR rev < 0.6x baseline median), `noise` |

Thresholds (45d lookback, skip=7, −2.0, 0.6x, 1.1x, div7≥10, div3≥−5) are
labeled defaults — pinned by regression fixtures (PRL pump-retrace, QUAN pump
window, synthetic true collapse) and a false-positive sweep
(`python3 tools/fp_sweep.py`), not tuned by hand.

`minesignal_backtest.py` replays `signals_day()` over full history, charging a
switch cost on every verdict flip:

```bash
python3 minesignal_backtest.py --coin PRL --cost-frac 0.25     # net edge vs always-stay
python3 minesignal_backtest.py --pair PRL,QUAN --days 14 \     # per-GPU switch replay
  --gpu-map "rig1:417:52" --cost-frac 0.5
```

`--pair` answers: would the signal have switched this GPU from the stay coin
to the move coin, and would that have made money per hash net of switch cost?
Per-GPU hashrates come from `minepick.py --hive --inventory-only` or the local
benchmark table.

## License

MIT — see [LICENSE](LICENSE).

## Web UI

Optional local web UI for fleet profitability, inventory, rankings, and settings.
From the repo root, run `./webapp/run.sh`, then open http://localhost:8787.
The backend wraps the CLI; config edits apply on the next uncached run.
Settings edits real API keys — keep it on localhost unless you add authentication.
See [webapp/README.md](webapp/README.md) for setup, API, caching, and troubleshooting.
