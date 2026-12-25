# minepick Web UI

A web UI wrapping the minepick CLI: Dashboard, Rigs, Inventory, Rankings, and
Settings. Each uncached data request runs the CLI in a fresh subprocess, so
config edits apply on the next run without restarting the server.

## Quickstart

From the repository root:

```bash
./webapp/run.sh
```

Open http://localhost:8787. Web dependencies are already installed in the repo's
`.venv` from `webapp/requirements.txt`; to reinstall them:

```bash
.venv/bin/python -m pip install -r webapp/requirements.txt
```

## API

The plan's API contract defines the following nine method/path combinations.
The web UI itself is served at `GET /`.

| Method | Endpoint | Purpose / parameters |
|---|---|---|
| GET | `/api/health` | CLI availability, CLI path, active config path, Python version |
| GET | `/api/config` | Active file and all known config keys; secrets masked |
| PUT | `/api/config` | Save `{"changes":[{"key":"POWER_COST","value":"0.10"}]}`; returns updated config |
| POST | `/api/config/test` | Test hashrate.no and HiveOS connections; per-service `ok` and `detail` |
| GET | `/api/farms` | Farm choices for filter dropdowns: HiveOS farms, or configured `FARMS` names when the key cannot list farms |
| GET | `/api/summary` | CLI summary JSON; optional `cost`, `farm`, `rig`, `offline=1`, `no_live_stats=1`, `refresh=1` |
| GET | `/api/hive` | Full HiveOS profitability JSON; same parameters as summary |
| GET | `/api/inventory` | Inventory JSON; optional `refresh=1` |
| GET | `/api/rankings/device` | Device rankings; required `device`, optional `kind` (default `gpu`), `cost`, `refresh=1` |
| GET | `/api/rankings/coin` | Coin rankings; required `coin`, optional `cost`, `refresh=1` |

Omitted query overrides leave defaults to the CLI and its config file.
For config changes, `keep:true` leaves a key untouched, `clear:true` removes it,
and `value` sets it. Send `keep:true` for untouched masked secrets.

## Config files

Discovery uses the first existing file in this order:

1. `$MINEPICK_ENV`
2. `~/.minepick.env`
3. `<repo>/.minepick.env`
4. `./.minepick.env`

The launcher and CLI run from the repo root. Settings edits the **active file in
place**, preserves comments and blank lines, and uses atomic replacement with
mode `0600`. If no file exists, saving creates `<repo>/.minepick.env`.
Real environment variables still override file values in the CLI.
Secrets are masked in API responses (only the last four characters are exposed)
and must never be echoed to disk logs; the config file itself necessarily stores
the actual keys. Do not log config request bodies or credentials.

## Security

The launcher binds to **127.0.0.1 only by default**. There is no authentication,
and Settings can edit real API keys. **Do not expose it publicly without adding
authentication.** Overriding `HOST` changes the bind address; that is not an access
control mechanism.

## Caching and environment

- The CLI caches hashrate.no responses on disk with per-resource TTLs
  (`MINEPICK_PRICE_TTL` 180 s, `MINEPICK_CACHE_TTL` 1800 s for estimate tables,
  `MINEPICK_BENCH_TTL` 6 h, `MINEPICK_HIVE_TTL` 120 s for HiveOS inventory and
  worker detail). A warm run costs ~0.1 s of disk reads; a fully live run is ~5 s.
- The web layer separately caches successful data responses in memory for
  60 seconds (`MINEPICK_WEB_TTL`). `refresh=1` (the Refresh button) re-runs the
  CLI with `--refresh`, which bypasses the CLI disk cache for prices, estimates
  and HiveOS — so a click produces genuinely fresh data. `/benchmarks` stay on
  their long TTL (`MINEPICK_REFRESH_BENCHMARKS=1` forces them live too).
- The dashboard auto-refresh timer re-renders **without** forcing a refresh: the
  web/CLI caches already keep prices within ~3 minutes, and a forced refresh on
  every tick would spend live hashrate.no calls all day. Use the Refresh button
  when you need live numbers now.
- Fills are serialized per cache key (not globally), so a cached answer for one
  endpoint returns while another endpoint's CLI run is still in flight.
- A Rankings **Run** click is an explicit user action and sends `refresh=1` (one
  live hashrate.no call); the auto-refresh timer never does.
- Stale data and partial failures are visible: the CLI puts them in the JSON as
  `stale_warnings` / `fetch_warnings`, and the dashboard, Rigs, Inventory and
  Rankings views show them as a yellow warning banner instead of stamping old
  numbers "Updated now".

| Variable | Default | Purpose |
|---|---|---|
| `HOST` | `127.0.0.1` | Server bind address |
| `PORT` | `8787` | Server port |
| `MINEPICK_CLI` | `<repo>/minepick.py` | CLI script path |
| `MINEPICK_WEB_TTL` | `60` | Web cache lifetime in seconds |
| `MINEPICK_WEB_TIMEOUT` | `240` | CLI subprocess timeout in seconds |

## Troubleshooting

- **HTTP 429** — hashrate.no quota exceeded. The CLI can use stale disk-cache
  responses when available; a cold cache may still fail.
- **HTTP 504** — CLI exceeded its timeout (240 seconds by default). HiveOS farms
  with many rigs can be slow; increase `MINEPICK_WEB_TIMEOUT` if needed.
- **HTTP 502** — the response carries the CLI's error JSON. Check its `error`
  and `detail` fields; do not paste credentials into logs or bug reports.
