#!/usr/bin/env python3
"""minepick — fetch + rank mining profitability from hashrate.no, optionally joined
against HiveOS inventory. Emits JSON to stdout. Nothing else.

Env:
  HASHRATE_NO_API_KEY  (required)  https://www.hashrate.no/c/api
  HIVEOS_API_KEY       (for --hive) https://api2.hiveos.farm personal API key

Env-file (searched in order; first hit wins):
  $MINEPICK_ENV, ~/.minepick.env, <script_dir>/.minepick.env, ./.minepick.env
  Keys: HASHRATE_NO_API_KEY, HIVEOS_API_KEY, POWER_COST (e.g. 0.08)
Real env vars override the file.

Usage:
  minepick --kind gpu --device 5090 --cost 0.10          # single device ranking
  minepick --coin BTC                                    # single coin
  minepick --hive                                        # all farms/rigs/GPUs vs hashrate.no
  minepick --hive --farm 12345 --rig myrig --cost 0.10
  minepick --hive --inventory-only                       # just list GPUs, no profitability join
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

ENV_KEYS = ("HASHRATE_NO_API_KEY", "HIVEOS_API_KEY", "POWER_COST", "FARMS", "MODEL_ALIASES", "COINS", "OVERRIDES", "LIVE_STATS", "OFFLINE", "OCTOMINERS", "LOCAL_COINS_FILE")


def load_envfile() -> None:
    """Load .minepick.env into os.environ without clobbering real env vars."""
    candidates = []
    if os.environ.get("MINEPICK_ENV"):
        candidates.append(os.environ["MINEPICK_ENV"])
    candidates.append(os.path.expanduser("~/.minepick.env"))
    candidates.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".minepick.env"))
    candidates.append(".minepick.env")
    for path in candidates:
        if path and os.path.isfile(path):
            with open(path) as fh:
                for line in fh:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, _, v = line.partition("=")
                    k = k.strip()
                    v = v.strip().strip("'\"")
                    if k in ENV_KEYS and v and not os.environ.get(k):
                        os.environ[k] = v
            break


CACHE_DIR = os.path.expanduser("~/.cache/minepick")
CACHE_TTL = int(os.environ.get("MINEPICK_CACHE_TTL", "1800"))    # estimates, seconds
PRICE_TTL = int(os.environ.get("MINEPICK_PRICE_TTL", "180"))     # /coins prices
BENCH_TTL = int(os.environ.get("MINEPICK_BENCH_TTL", "21600"))   # /benchmarks (near-static)
HIVE_TTL = int(os.environ.get("MINEPICK_HIVE_TTL", "120"))       # HiveOS inventory/detail
HIVE_STALE_MAX = int(os.environ.get("MINEPICK_HIVE_STALE_MAX", "900"))  # max stale HiveOS age
QUOTA_BACKOFF = int(os.environ.get("MINEPICK_QUOTA_BACKOFF", "60"))
STALE_MAX = int(os.environ.get("MINEPICK_STALE_MAX", "86400"))  # oldest hashrate.no copy served
FORCE_REFRESH = False   # set by --refresh: prices/estimates/HiveOS go live
_QUOTA_SENTINEL = "quota_blocked.sentinel"
_quota_body_this_run = None   # {"ak","body","at"} first quota/auth refusal seen by this process
_quota_lock = threading.Lock()
_refresh_memo = {}      # cache_key -> payload: one --refresh run fetches each URL once
_fetch_failures = []    # (label, "ErrType: msg") calls whose error was swallowed
_stale_notes = {}       # label -> {"max_age": int, "count": int} cached copies served


def _redact(text: str) -> str:
    """Strip API keys from text headed for stderr, JSON output or errors."""
    key = os.environ.get("HASHRATE_NO_API_KEY", "").strip()
    if key and len(key) >= 6:
        text = text.replace(key, "***")
    return re.sub(r"(apiKey=)[^&\s]+", r"\1***", text)


def note_failure(label: str, err) -> None:
    """Remember a call whose failure a helper swallowed, so the run can report
    it instead of silently showing missing numbers. Per-coin "Coin not found"
    misses are not failures — hashrate.no simply doesn't list that ticker — but
    only a hashrate.no error body gets that pass: a HiveOS 5xx whose body
    happens to say "no results" is a real failure."""
    if isinstance(err, HashrateApiError) and _MISS_RE.search(str(err)):
        return
    line = _redact(f"{type(err).__name__}: {str(err).splitlines()[0][:200]}")
    _fetch_failures.append((label, line))


def note_stale(label: str, age: float) -> None:
    """Remember that a cached copy was served in place of live data, so the
    output (CLI JSON and the web banner) can say the numbers are old."""
    label = _redact(label)
    rec = _stale_notes.setdefault(label, {"max_age": 0, "count": 0})
    rec["max_age"] = max(rec["max_age"], int(age))
    rec["count"] += 1
    sys.stderr.write(f"minepick: warning: {label}: serving {int(age)}s-old cached copy\n")


def _split_label(label: str) -> tuple:
    """Split a warning label into (endpoint, resource): 'benchmarks PRL' ->
    ('benchmarks', 'PRL'), 'HiveOS /farms/1/workers/abc' ->
    ('HiveOS /farms/*/workers/*', '')."""
    parts = label.split()
    if not parts:
        return "", ""
    if parts[0] == "HiveOS":
        path = parts[1] if len(parts) > 1 else ""
        path = re.sub(r"/farms/[^/]+", "/farms/*", path)
        # keep the literal gpus list separate from per-worker detail paths
        path = re.sub(r"/workers/(?!gpus(?:/|$))[^/]+", "/workers/*", path)
        return f"HiveOS {path}", " ".join(parts[2:])
    return parts[0], " ".join(parts[1:])


def _norm_msg(line: str) -> str:
    """Drop URLs (they carry per-worker/per-farm ids) so one outage groups."""
    return re.sub(r"https?://\S+", "<url>", line)


def _grouped_failures() -> list:
    """One line per endpoint + error, with a count: an outage is one banner
    line, not one per worker or per coin."""
    counts = {}
    for label, line in _fetch_failures:
        ep, _ = _split_label(label)
        key = (ep, _norm_msg(line))
        counts[key] = counts.get(key, 0) + 1
    return [f"{ep}: {line}" + (f" (x{n})" if n > 1 else "")
            for (ep, line), n in sorted(counts.items())]


def _grouped_stale() -> list:
    """One line per endpoint: oldest age, how many resources, a few names."""
    groups = {}
    for label, rec in sorted(_stale_notes.items()):
        ep, rest = _split_label(label)
        grp = groups.setdefault(ep, {"max_age": 0, "count": 0, "names": []})
        grp["max_age"] = max(grp["max_age"], rec["max_age"])
        grp["count"] += rec["count"]
        if rest and rest not in grp["names"]:
            grp["names"].append(rest)
    out = []
    for ep, grp in sorted(groups.items()):
        names = grp["names"]
        extra = (f": {', '.join(names[:4])}" + (" …" if len(names) > 4 else "")) if names else ""
        line = f"{ep}{extra}: serving {grp['max_age']}s-old cached copy"
        if grp["count"] > 1:
            line += f" (x{grp['count']})"
        out.append(line)
    return out


def report_fetch_failures() -> None:
    for line in _grouped_failures():
        sys.stderr.write(f"minepick: warning: {line}\n")


def attach_fetch_warnings(payload: dict) -> dict:
    """JSON output carries the swallowed failures and stale-data notes when
    there are any, so partial or old data never looks current."""
    if _fetch_failures:
        payload["fetch_warnings"] = _grouped_failures()
    if _stale_notes:
        payload["stale_warnings"] = _grouped_stale()
    return payload


def _ignorable_hive_error(exc) -> bool:
    """A real HTTP 403 on /workers/gpus is normal for monitor-role keys; match
    the status prefix only, so an error that merely mentions 403 in its body
    (a 429 quota note, a farm id) is still recorded."""
    return str(exc).startswith("HTTP 403 ")


def _api_key_hash() -> str:
    """Short, non-reversible caller identity (never the key itself)."""
    return hashlib.sha256(os.environ.get("HASHRATE_NO_API_KEY", "").encode()).hexdigest()[:8]


def cache_key(url: str) -> str:
    """Stable identity for a request URL, used as the cache key.

    apiKey names the caller, not the payload — dropping it keeps prices and
    benchmarks warm across key rotation. The *Estimates endpoints are the
    exception: they carry the account's custom hashrates, so a hash of the key
    stays in the key there (a rotated/other account must not reuse them).
    powerCost changes only the *Estimates* profit columns, so it is noise on
    /coins and /benchmarks and those calls collapse to one entry.
    """
    base, sep, query = url.partition("?")
    if not sep:
        return url
    keep = []
    ak = ""
    for item in query.split("&"):
        k, _, v = item.partition("=")
        if k == "apiKey":
            ak = v
            continue
        if k == "powerCost" and "Estimate" not in base:
            continue
        keep.append(item)
    if ak and "Estimate" in base:
        keep.append("ak=" + hashlib.sha256(ak.encode()).hexdigest()[:8])
    return base + ("?" + "&".join(sorted(keep)) if keep else "")


def cache_path(key: str) -> str:
    h = hashlib.sha256(cache_key(key).encode()).hexdigest()[:24]
    return os.path.join(CACHE_DIR, f"{h}.json")


def ttl_for(key: str) -> int:
    """Tiered TTL: prices short (they move), estimates medium, benchmarks long.

    --refresh drops prices, estimates and HiveOS to live; benchmarks stay on
    their long TTL because they are near-static and cost one call per coin
    (set MINEPICK_REFRESH_BENCHMARKS=1 to force them live too)."""
    if CACHE_TTL <= 0:
        return 0
    k = cache_key(key)
    if "/benchmarks" in k:
        if FORCE_REFRESH and os.environ.get("MINEPICK_REFRESH_BENCHMARKS", "").strip().lower() in ("1", "true", "yes"):
            return 0
        return BENCH_TTL
    if FORCE_REFRESH:
        return 0
    if "/coins" in k:
        return PRICE_TTL
    return CACHE_TTL


def cache_get(key: str, ttl=None):
    path = cache_path(key)
    limit = ttl_for(key) if ttl is None else ttl
    try:
        st = os.stat(path)
        if time.time() - st.st_mtime < limit:
            with open(path) as fh:
                return json.load(fh), path
    except (OSError, ValueError):
        pass
    return None, path


def cache_put(path: str, data) -> None:
    try:
        _ensure_cache_dir()
        # pid+tid in the temp name: two concurrent runs must not clobber each
        # other's half-written file before the atomic rename
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w") as fh:
            json.dump(data, fh)
        try:
            os.chmod(tmp, 0o600)   # cached payloads (HiveOS inventory) are private
        except OSError:
            pass
        os.replace(tmp, path)
    except OSError:
        pass


def _ensure_cache_dir() -> None:
    """Create CACHE_DIR 0700 (payloads are private); tighten an existing dir."""
    os.makedirs(CACHE_DIR, mode=0o700, exist_ok=True)
    try:
        os.chmod(CACHE_DIR, 0o700)
    except OSError:
        pass


_MISS_RE = re.compile(r"coin not found|no coin selected|no results|unknown coin|not selected", re.I)
_QUOTA_RE = re.compile(
    r"\b(usage|quota|limit|exceeded|subscription|unauthori[sz]ed|forbidden|"
    r"api ?key|invalid key|rate limit|too many|payment|expired|plan)\b", re.I)


def _is_quota_block(data) -> bool:
    """True only for account-level refusals (quota, bad key, plan limit).

    Per-coin misses arrive the same way — {"detail": "Coin not found"} for a
    delisted ticker, "No coin selected" for the unfiltered /benchmarks call —
    and must NOT be remembered as a block, or one missing coin would suppress
    every other call in the run."""
    detail = f"{data.get('title') or ''} {data.get('detail') or ''}"
    if _MISS_RE.search(detail):
        return False
    return bool(_QUOTA_RE.search(detail))


def _quota_sentinel_path() -> str:
    return os.path.join(CACHE_DIR, _QUOTA_SENTINEL)


def _short_url(url: str) -> str:
    """Readable label for a request: host + endpoint + the params that say
    which coin/device it was about (never apiKey)."""
    base, _, query = url.partition("?")
    keep = []
    for item in query.split("&"):
        k, _, v = item.partition("=")
        if k in ("coin", "ticker", "device", "exclude") and v:
            keep.append(f"{k}={urllib.parse.unquote(v)}")
    label = base.replace("https://hashrate.no/api/v2", "hashrate.no")
    return label + (" " + " ".join(keep) if keep else "")


def quota_blocked_body():
    """Error body remembered for QUOTA_BACKOFF seconds after a quota/auth error
    came back, so one block costs one failed call instead of one per endpoint
    on every run. Keyed by the API key's hash so fixing or changing the key
    clears the block. None when not blocked."""
    with _quota_lock:
        run = _quota_body_this_run
    if run and run.get("ak") == _api_key_hash():
        return run.get("body")           # already blocked in this run (even on --refresh)
    if CACHE_TTL <= 0 or FORCE_REFRESH:
        # cache off: no sentinel; refresh: try the API once
        return None
    try:
        with open(_quota_sentinel_path()) as fh:
            sent = json.load(fh)
        if not isinstance(sent, dict) or sent.get("ak") != _api_key_hash():
            return None
        if time.time() - float(sent.get("at", 0)) < QUOTA_BACKOFF:
            return sent.get("body")
    except (OSError, ValueError, TypeError):
        pass
    return None


def mark_quota_blocked(body) -> None:
    global _quota_body_this_run
    with _quota_lock:
        _quota_body_this_run = {"ak": _api_key_hash(), "body": body, "at": time.time()}
    if CACHE_TTL <= 0:
        return
    try:
        _ensure_cache_dir()
        with open(_quota_sentinel_path(), "w") as fh:
            json.dump({"at": time.time(), "body": body, "ak": _api_key_hash()}, fh)
    except OSError:
        pass


def clear_quota_blocked(since=None) -> None:
    """Forget the block. With `since` (when the successful request started),
    only clear a block recorded before then: a fetch that began before the
    block cannot prove it is over, and must not erase a newer refusal."""
    global _quota_body_this_run
    with _quota_lock:
        cur = _quota_body_this_run
        if since is not None and cur is not None and float(cur.get("at", 0)) > since:
            return
        _quota_body_this_run = None
    try:
        with open(_quota_sentinel_path()) as fh:
            sent = json.load(fh)
    except (OSError, ValueError):
        return
    if since is not None and isinstance(sent, dict) and float(sent.get("at", 0)) > since:
        return
    try:
        os.unlink(_quota_sentinel_path())
    except OSError:
        pass


def _warn_too_old(url: str, age) -> None:
    """Say why no cached copy was served: too old. Only called once the live
    fetch has already failed or been refused, so a good run stays quiet."""
    if age is None:
        return
    sys.stderr.write(f"minepick: warning: cached copy of {_short_url(url)} is "
                     f"{int(age)}s old, over MINEPICK_STALE_MAX={STALE_MAX}; "
                     f"not serving it\n")


def cached_fetch(url: str, headers: dict, quiet: bool = False):
    """GET with disk cache, tiered TTLs and stale fallback.

    Error bodies (HTTP-200 {title, detail}) are never cached as data; the last
    good copy is served stale, up to STALE_MAX seconds old, with a stderr note,
    and a quota/auth refusal is remembered (QUOTA_BACKOFF) so it costs one
    failed round trip instead of one per endpoint."""
    key = cache_key(url)
    if FORCE_REFRESH and key in _refresh_memo:
        return _refresh_memo[key]

    def done(payload):
        if FORCE_REFRESH:
            _refresh_memo[key] = payload
        return payload

    hit, path = cache_get(url)
    if hit is not None:
        return hit
    started = time.time()
    stale, age, too_old = None, None, None
    try:
        age = started - os.stat(path).st_mtime
        with open(path) as fh:
            stale = json.load(fh)
    except (OSError, ValueError):
        stale, age = None, None
    if stale is not None and age is not None and age > STALE_MAX:
        too_old, stale = age, None   # warn only if we end up needing it
    blocked = quota_blocked_body()
    if blocked is not None:
        # API is known to be refusing: the last good copy beats another round trip
        if stale is not None:
            note_stale(_short_url(url), age)
            return done(stale)
        _warn_too_old(url, too_old)
        return blocked
    try:
        data = http_json(url, headers, quiet=quiet)
    except Exception as exc:
        if stale is not None:
            note_stale(_short_url(url), age)
            return done(stale)
        _warn_too_old(url, too_old)
        raise
    if isinstance(data, dict) and "detail" in data and "title" in data:
        if _is_quota_block(data):
            mark_quota_blocked(data)
        # error body is never stored as data; serve the last good copy if any
        if stale is not None:
            note_stale(_short_url(url), age)
            return done(stale)
        _warn_too_old(url, too_old)
        return data
    clear_quota_blocked(since=started)
    cache_put(path, data)
    return done(data)


def _parallel(func, items, max_workers: int = 8):
    """Run func over items in a small thread pool, results in input order."""
    items = list(items)
    if len(items) <= 1:
        return [func(i) for i in items]
    with ThreadPoolExecutor(max_workers=min(max_workers, len(items))) as ex:
        return list(ex.map(func, items))


API = "https://hashrate.no/api/v2"
HIVE = "https://api2.hiveos.farm/api/v2"
KINDS = {"gpu": "gpuEstimates", "cpu": "cpuEstimates", "asic": "asicEstimates",
         "fpga": "fpgaEstimates", "depin": "depinEstimates"}
REV_KEYS = ("revenue", "revenueDay", "revenue_day", "dailyRevenue", "profit", "net")


def fail(msg: str, code: int = 1):
    json.dump({"error": msg}, sys.stdout)
    sys.stdout.write("\n")
    sys.exit(code)


def http_json(url: str, headers: dict, quiet: bool = False):
    req = urllib.request.Request(url, headers={"User-Agent": "minepick/1.0", **headers})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode()[:2000]
        except Exception:
            pass
        interesting = {k: v for k, v in e.headers.items()
                       if k.lower() in ("retry-after", "x-ratelimit-limit", "x-ratelimit-remaining",
                                        "x-ratelimit-reset", "x-ratelimit-used", "x-quota-remaining",
                                        "x-quota-limit", "x-quota-reset", "cf-ray", "server",
                                        "content-type", "date")}
        msg = _redact(f"HTTP {e.code} {e.reason} from {url.split('?')[0]}\n"
                      f"  response headers: {json.dumps(interesting, indent=2) if interesting else '(none)'}\n"
                      f"  response body: {body or '(empty)'}")
        if quiet:
            raise RuntimeError(msg)
        fail(msg)
    except Exception as e:
        msg = _redact(f"fetch failed ({url.split('?')[0]}): {type(e).__name__}: {e}")
        if quiet:
            raise RuntimeError(msg)
        fail(msg)


class HashrateApiError(RuntimeError):
    """hashrate.no returned an error body (quota exceeded, auth, etc.)."""


def hr_fetch(path: str, params: dict) -> dict:
    key = os.environ.get("HASHRATE_NO_API_KEY", "").strip()
    if not key:
        fail("HASHRATE_NO_API_KEY not set in environment")
    qs = "&".join(f"{k}={urllib.request.quote(str(v))}" for k, v in params.items() if v is not None)
    url = f"{API}{path}?apiKey={urllib.request.quote(key, safe='')}" + (f"&{qs}" if qs else "")
    # quiet: let cached_fetch's stale fallback work (fail() would sys.exit from
    # inside a worker thread and skip it); __main__ turns an uncaught error
    # into the same one-line JSON error the CLI always printed.
    data = cached_fetch(url, {}, quiet=True)
    # API errors (quota exceeded, bad key...) arrive as 200 with {title, detail};
    # error bodies are never cached, so a hit here is always a last good copy — keep it
    if isinstance(data, dict) and "detail" in data and "title" in data:
        raise HashrateApiError(_redact(f"hashrate.no error body (HTTP 200): {json.dumps(data)}\n"
                                        f"  url: {url.split('apiKey=')[0]}..."))
    return data


def hive_fetch(path: str, headers: dict, quiet: bool = False):
    """HiveOS GET with a short read-through cache (HIVE_TTL, 120 s default).

    Flight sheets change, so the TTL is short and `--refresh` fetches live
    (the fresh copy is written through, so the next normal run is never older
    than the refresh). With caching off (`MINEPICK_CACHE_TTL=0` or
    `MINEPICK_HIVE_TTL=0`) every call is live and there is no stale fallback.
    The API token is hashed into the key so two accounts sharing CACHE_DIR
    never see each other. On failure a copy up to HIVE_STALE_MAX old is served
    (logged and listed in the run's stale warnings); with no usable copy the
    error is raised as a RuntimeError — the caller that can't continue
    (`/farms`) lets it reach __main__, which prints the CLI's JSON error; the
    per-worker/per-rig calls catch it. Always raising here (never fail()
    inside, quiet=True in both branches) keeps the stale fallback reachable."""
    ident = hashlib.sha256((headers.get("Authorization") or "").encode()).hexdigest()[:8]
    key = f"hive:{ident}{HIVE}{path}"
    if CACHE_TTL <= 0 or HIVE_TTL <= 0:
        return http_json(f"{HIVE}{path}", headers, quiet=True)
    ttl = 0 if FORCE_REFRESH else HIVE_TTL
    hit, cachefile = cache_get(key, ttl=ttl)
    if hit is not None:
        return hit
    try:
        # quiet always: an HTTP error must raise (so the stale copy can win)
        # rather than sys.exit() out of here
        data = http_json(f"{HIVE}{path}", headers, quiet=True)
    except Exception as exc:
        try:
            age = time.time() - os.stat(cachefile).st_mtime
            if age <= HIVE_STALE_MAX:
                with open(cachefile) as fh:
                    stale = json.load(fh)
                note_stale(f"HiveOS {path}", age)
                return stale
        except (OSError, ValueError):
            pass
        raise exc
    cache_put(cachefile, data)
    return data


def rows(payload) -> list:
    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        for k in ("data", "results", "coins", "estimates", "items"):
            if k in payload and isinstance(payload[k], list):
                return payload[k]
    return []


def parse_device_estimates(payload) -> list:
    """hashrate.no v2 estimate shape: {device_id: {device:{name,brand},
    profit:{ticker,yield,revenue,profit}, profit24h:{...}, revenue:{...}, revenue24h:{...}}}"""
    out = []
    if not isinstance(payload, dict):
        return out
    for dev_id, entry in payload.items():
        if not isinstance(entry, dict) or "profit" not in entry and "revenue" not in entry:
            continue
        dev = entry.get("device") or {}
        for view in ("profit", "profit24h", "revenue", "revenue24h"):
            v = entry.get(view)
            if isinstance(v, dict) and v.get("ticker"):
                out.append({
                    "device_id": dev_id,
                    "device": dev.get("name") or dev_id,
                    "brand": dev.get("brand"),
                    "view": view,
                    "coin": v.get("ticker"),
                    "yield_day": v.get("yield"),
                    "revenue_day": v.get("revenue"),
                    "profit_day": v.get("profit"),
                    "cost": entry.get("powerCost"),
                })
    return out


def rev_of(r: dict) -> float:
    for k in REV_KEYS:
        v = r.get(k)
        if isinstance(v, (int, float)):
            return v
    return float("-inf")


def slug(name: str) -> str:
    s = (name or "").lower()
    s = re.sub(r"nvidia|geforce|rtx|gtx|radeon|amd|intel|arc|tesla", " ", s)
    s = re.sub(r"(?<![a-z])rx(?![a-z])", " ", s)
    s = re.sub(r"[^a-z0-9]+", "", s).strip()
    return s


# known HiveOS-name -> hashrate.no device slug fixes (learned from the 103-device payload)
SLUG_FIXES = {
    "cmp170hx8gb": "cmp170", "cmp170hx": "cmp170", "cmp100210": "cmp100210",
    "a100sxm440gb": "a100", "geforcertx4070tisuper": "4070tis",
    "ad103geforcertx4070tisuper": "4070tis",
    "ga100cmp170hx8gb": "cmp170",
    "rtxa2000": "a2000", "v100sxm232gb": "v100", "v100pcie12gb": "v100",
    "geforcertx5090": "5090", "geforcertx5070": "5070", "geforcertx5060": "5060",
    "geforcertx4090": "4090", "geforcertx4070": "4070", "geforcertx4070ti": "4070ti",
    "geforcertx3080": "3080", "geforcertx3080ti": "3080ti", "geforcertx3090": "3090",
    "geforcertx3070": "3070", "geforcertx3070ti": "3070ti", "geforcertx3060": "3060",
    "geforcertx3060ti": "3060ti", "geforcertx2060super": "2060s",
    "geforcertx2070super": "2070s", "geforcegtx1070": "1070",
    "geforcegtx1070ti": "1070ti", "geforcegtx1080ti": "1080ti",
    "geforcegt1030": "1030", "radeonrx5700xt": "5700xt",
    "radeonrx7900xtx": "7900xtx", "radeonrx6900xtx": "6900xtx",
}


def coin_yield_from_coins_endpoint(coin, cost):
    """Per-coin yield from the /coins endpoint: coins/day per the benchmark
    file's hashrate unit for that coin. Verified: /coins XEL estimate.yield
    2.2648e-4 × EPYC 9754 benchmark 94,500 = 21.40 coins/day, exactly the
    /cpuEstimates row value for the same device. Needed because hashrate.no
    dropped the ?coin= filter on the estimates endpoints — estimate rows are
    now best-coin-per-device, so coins that are nobody's best coin (e.g.
    VRSC on CPUs since XEL pays more) no longer appear there at all."""
    try:
        payload = hr_fetch("/coins", {"coin": coin, "powerCost": cost})
    except RuntimeError as exc:
        note_failure(f"coins {coin}", exc)
        return None
    if not isinstance(payload, dict):
        return None
    for entry in payload.values():
        if isinstance(entry, dict) and (entry.get("ticker") or "").upper() == coin.upper():
            y = (entry.get("estimate") or {}).get("yield")
            if not y:
                return None
            try:
                return float(y)
            except (TypeError, ValueError):
                return None
    return None


def hr_fetch_all_devices(kind: str, cost) -> dict:
    """One fetch of the full estimate table; returns slug -> best row plus the
    per-coin profit table and per-coin yield-per-hashrate derived from the SAME
    parsed rows (no re-fetch). If COINS is set (env), also fetch per-coin
    estimates for each preferred coin — this picks up account-level custom
    hashrates hashrate.no stores per user — and keep whichever is higher."""
    payload = hr_fetch(f"/{KINDS[kind]}", {"powerCost": cost})
    parsed = parse_device_estimates(payload)
    table = {}
    for row in rank_device_estimates(parsed):
        s = row["device_id"]
        table[s] = row

    preferred = [c.strip().upper() for c in (os.environ.get("COINS") or "").split(",") if c.strip()]

    # Benchmarks are per-coin, so every coin the run will price needs its own
    # call: the coins in the estimate payload plus the preferred coins (which
    # the gap-fill below prices even when no estimate row mentions them).
    # Fetch them once, in parallel: the loops below then hit _bench_cache
    # instead of making sequential HTTP calls.
    _parallel(benchmarks_for, sorted({(r.get("coin") or "").upper()
                                      for r in parsed if r.get("coin")} | set(preferred)))

    # yield-per-hashrate per coin, derived from the main estimate rows + benchmarks
    yield_rates = {}
    for row in parsed:
        c = (row.get("coin") or "").upper()
        if c in yield_rates or not row.get("yield_day") or not row.get("device_id"):
            continue
        try:
            bmc = benchmarks_for(c)
            bentry = next((v for v in bmc.values()
                           if isinstance(v, dict) and slug(v.get("short") or "") == slug(row["device_id"])), None)
            if bentry and float(bentry.get("hashrate") or 0) > 0:
                yield_rates[c] = row["yield_day"] / float(bentry["hashrate"])
        except (RuntimeError, TypeError, ValueError):
            continue

    def _pref_fetch(coin):
        try:
            return coin, hr_fetch(f"/{KINDS[kind]}", {"coin": coin, "powerCost": cost})
        except RuntimeError as exc:
            note_failure(f"{KINDS[kind]} {coin}", exc)
            return coin, None

    for coin, cpayload in _parallel(_pref_fetch, preferred):
        if cpayload is None:
            continue
        for row in parse_device_estimates(cpayload):
            if row.get("coin", "").upper() != coin:
                continue
            s = row["device_id"]
            cur = table.get(s)
            if cur is None or (row.get("profit_day") or float("-inf")) > (cur.get("profit_day") or float("-inf")):
                if row.get("profit_day") is not None:
                    table[s] = row

    # hashrate.no dropped the ?coin= filter on the estimates endpoints (seen
    # 2026-12-07): estimate rows are best-coin-per-device now, so a preferred
    # coin that is nobody's best coin has NO rows — take its yield from /coins
    # instead, or live-profit for the mined coin becomes uncomputable and the
    # fleet silently shows no mining values.
    missing_yields = [c for c in preferred if c not in yield_rates]
    for c, y in zip(missing_yields,
                    _parallel(lambda c: coin_yield_from_coins_endpoint(c, cost), missing_yields)):
        if y:
            yield_rates[c] = y

    # full per-coin profit table for "what am I mining now" lookups: {slug|COIN: profit}
    per_coin = {}
    for row in parse_device_estimates(payload):
        if row.get("coin") and row.get("profit_day") is not None:
            per_coin[f"{row['device_id']}|{row['coin'].upper()}"] = row["profit_day"]

    # Fill gaps: coins with a known per-hashrate yield (linear algos) + a benchmark hashrate for a device
    # that lacks an estimate row for that coin. price = yield_per_H * H * price; cost = W*24/1000*rate.
    rate = cost if cost is not None else 0.10
    for c in preferred:
        yph = yield_rates.get(c)
        if yph is None:
            continue
        price = coin_price_lookup(c)
        if price is None:
            continue
        for v in benchmarks_for(c).values():
            if not isinstance(v, dict):
                continue
            s = slug(v.get("short") or "")
            if not s or f"{s}|{c}" in per_coin:
                continue
            try:
                H = float(v.get("hashrate") or 0)
                W = float(v.get("power") or 0)
            except (TypeError, ValueError):
                continue
            if H <= 0:
                continue
            rev = yph * H * price
            profit = rev - (W * 24 / 1000 * rate)
            per_coin[f"{s}|{c}"] = profit

    # local overrides: "Device Name=COIN=hashrate=power_W" — replicates hashrate.no's calculator:
    # coins/day = yield_per_H * hashrate (linear per algo); revenue = coins/day * price;
    # cost = power_W * 24 / 1000 * powerCost. Ground truth beats estimates.
    overrides = []
    for raw in (os.environ.get("OVERRIDES") or "").split(","):
        raw = raw.strip()
        parts = raw.split("=")
        if len(parts) == 4:
            try:
                overrides.append((parts[0].strip(), parts[1].strip().upper(),
                                  float(parts[2]), float(parts[3])))
            except ValueError:
                continue
        elif len(parts) == 3:  # legacy form: Device=COIN=profit_per_gpu_day
            try:
                overrides.append((parts[0].strip(), parts[1].strip().upper(),
                                  None, float(parts[2])))
            except ValueError:
                continue
    for dev_name, ocoin, ohash, oval in overrides:
        if ohash:  # hashrate+power form
            yph = yield_rates.get(ocoin)
            price = coin_price_lookup(ocoin)
            if yph is None or price is None:
                continue
            rev = yph * ohash * price
            cost_day = oval * 24 / 1000 * (cost if cost is not None else 0.10)
            oprofit = rev - cost_day
        else:      # legacy direct profit form
            oprofit = oval
            rev = yph = None
        s = slug(dev_name)
        fixed = SLUG_FIXES.get(s, s)
        for key_s in {s, fixed}:
            table[key_s] = {
                "device_id": key_s, "device": dev_name, "brand": "override",
                "view": "profit", "coin": ocoin,
                "yield_day": yph * ohash if (ohash and yph) else None,
                "revenue_day": rev if ohash else None,
                "profit_day": oprofit, "cost": cost, "override": True,
            }
        per_coin[f"{fixed}|{ocoin}"] = oprofit
        per_coin[f"{s}|{ocoin}"] = oprofit
    return table, per_coin, yield_rates


def match_device(model_name: str, table: dict):
    s = slug(model_name)
    if s in table:
        return table[s]
    # user config aliases: "HiveOS Name=hashrate.no Model" pairs from MODEL_ALIASES
    for raw in (os.environ.get("MODEL_ALIASES") or "").split(","):
        if "=" in raw:
            hive_name, hr_model = raw.split("=", 1)
            if slug(hive_name) == s and slug(hr_model) in table:
                return table[slug(hr_model)]
    if s in SLUG_FIXES and SLUG_FIXES[s] in table:
        return table[SLUG_FIXES[s]]
    # substring fallback
    for cand in table:
        if cand and (cand in s or s in cand):
            return table[cand]
    return None



_price_cache = {}

_local_rows = {}   # populated by hive(): {key_lower: {price, yield_rate, ...}}

_bench_cache = {}   # coin -> benchmarks payload (per-coin: hashrates are algo-specific)


def benchmarks_for(coin: str) -> dict:
    """Benchmarks payload for one coin, fetched once per process (disk cache
    dedupes across runs). Benchmarks are per-coin-algo, so no unfiltered call."""
    c = (coin or "").upper()
    if c in _bench_cache:
        return _bench_cache[c]
    try:
        bmc = hr_fetch("/benchmarks", {"coin": c} if c else {})
    except RuntimeError as exc:
        note_failure(f"benchmarks {c}", exc)
        bmc = {}
    _bench_cache[c] = bmc if isinstance(bmc, dict) else {}
    return _bench_cache[c]


_all_coins_payload = None


def all_coins() -> dict:
    """One unfiltered /coins fetch covering every coin's price (coin -> entry),
    instead of one call per coin. Empty if the unfiltered call fails or doesn't
    look like a full list — callers then fall back to per-coin queries."""
    global _all_coins_payload
    if _all_coins_payload is not None:
        return _all_coins_payload
    try:
        p = hr_fetch("/coins", {})
    except RuntimeError as exc:
        note_failure("coins list", exc)
        p = {}
    _all_coins_payload = p if isinstance(p, dict) and len(p) > 1 else {}
    return _all_coins_payload


_coins_index = (None, {})   # (payload object, {TICKER: entry}) — built once per payload


def coin_entry(ticker: str):
    """Ticker -> /coins entry via an index built once per payload, not a linear
    scan of every coin on every lookup."""
    t = (ticker or "").upper()
    payload = all_coins()
    global _coins_index
    if _coins_index[0] is not payload:
        idx = {}
        for it in payload.values():
            if isinstance(it, dict) and it.get("ticker"):
                idx.setdefault(str(it["ticker"]).upper(), it)
        _coins_index = (payload, idx)
    return _coins_index[1].get(t)


def coin_price_lookup(ticker: str):
    """USD price for a ticker, cached for the process lifetime.
    Uses the one unfiltered /coins list; falls back to per-coin query if the
    list is unavailable; falls back to local_coins.ini prices last."""
    if not ticker:
        return None
    t = ticker.upper()
    if t in _price_cache:
        return _price_cache[t]
    v = None
    # local coins first: they are by definition absent from hashrate.no, so an
    # API probe for them is wasted quota
    entry = _local_rows.get(t.lower())
    if entry and entry.get("price") is not None:
        _price_cache[t] = entry["price"]
        return entry["price"]
    it = coin_entry(t)
    if it:
        try:
            v = float(it["price"]["USD"])
        except (KeyError, TypeError, ValueError):
            v = None
    if v is None:
        try:
            cp = hr_fetch("/coins", {"coin": t})
            for it2 in (cp.values() if isinstance(cp, dict) else []):
                if isinstance(it2, dict) and str(it2.get("ticker", "")).upper() == t:
                    v = float(it2["price"]["USD"])
                    break
        except (RuntimeError, KeyError, TypeError, ValueError) as exc:
            if isinstance(exc, RuntimeError):
                note_failure(f"coins {t}", exc)
            v = None
    if v is None:
        entry = _local_rows.get(t.lower())
        if entry and entry.get("price") is not None:
            v = entry["price"]
    _price_cache[t] = v
    return v


COIN_ALIASES = {
    "pearl": "PRL", "prl": "PRL",
    "quantus": "QUAN", "quan": "QUAN",
    "quantum": "QTC", "qtc": "QTC",
}


def coin_matches(mining_coins, best_coin) -> bool:
    """True if the rig is already mining the recommended coin."""
    if not mining_coins or not best_coin:
        return False
    b = str(best_coin).lower()
    for c in mining_coins:
        c = str(c).lower()
        if c == b or COIN_ALIASES.get(c) == str(best_coin).upper():
            return True
    return False


# ---------------- Local coins (hashrate.no-unknown coins) ----------------
#
# Coins declared in local_coins.ini are ranked from live network data instead
# of hashrate.no estimates. See local_coins.ini.example for the full format.
#
#   blocks_per_day = 86400 / avg_block_time          (observed timestamps preferred)
#   coins_per_day  = blocks_per_day * reward
#   yield_per_hash = coins_per_day / network_hashrate
#   profit(H, W)   = yield_per_hash * H * price - W * 24/1000 * cost

LOCAL_COIN_KEYS = ("label", "algorithm", "reward", "price", "price_api",
                   "pool_api", "node_rpc", "avg_block_time", "network_hashrate")


def local_coins_file() -> str:
    """First existing local_coins.ini path, or ''. Searched in order:
    $LOCAL_COINS_FILE, ~/.local_coins.ini, <script_dir>/local_coins.ini, ./local_coins.ini."""
    if os.environ.get("LOCAL_COINS_FILE"):
        p = os.path.expanduser(os.environ["LOCAL_COINS_FILE"])
        return p if os.path.isfile(p) else ""
    candidates = [
        os.path.expanduser("~/.local_coins.ini"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "local_coins.ini"),
        os.path.join(os.getcwd(), "local_coins.ini"),
    ]
    return next((c for c in candidates if os.path.isfile(c)), "")


def load_local_coins(path: str) -> dict:
    """Parse the INI into {key: {setting: value}}; unknown keys are dropped with
    a warning so typos (rewrd=100) don't silently produce zero-profit coins."""
    import configparser
    out = {}
    cp = configparser.ConfigParser()
    try:
        cp.read(path)
    except configparser.Error as e:
        sys.stderr.write(f"minepick: ignoring malformed local_coins file {path}: {e}\n")
        return out
    for section in cp.sections():
        coin = {k: (cp.get(section, k, fallback="") or "").strip()
                for k in LOCAL_COIN_KEYS}
        unknown = [k for k in cp[section] if k not in LOCAL_COIN_KEYS]
        if unknown:
            sys.stderr.write(f"minepick: local_coins [{section}]: ignoring unknown key(s): "
                             f"{', '.join(unknown)} (typo? see local_coins.ini.example)\n")
        out[section] = coin
    return out


def _http_json_plain(url: str, timeout: int = 20):
    """GET any JSON URL (pool APIs, CoinGecko). Raises on failure."""
    req = urllib.request.Request(url, headers={"User-Agent": "minepick/1.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _node_rpc(url: str, method: str, params: list, timeout: int = 20):
    """Bitcoin-style JSON-RPC POST; url may carry user:pass@host:port for basic auth."""
    import base64
    import urllib.parse
    parsed = urllib.parse.urlparse(url)
    userinfo = ""
    if "@" in parsed.netloc:
        userinfo, netloc = parsed.netloc.split("@", 1)
    else:
        netloc = parsed.netloc
    headers = {"Content-Type": "application/json"}
    if userinfo:
        headers["Authorization"] = "Basic " + base64.b64encode(userinfo.encode()).decode()
    body = json.dumps({"jsonrpc": "1.0", "id": "minepick",
                       "method": method, "params": params}).encode()
    req = urllib.request.Request(urllib.parse.urlunparse(parsed._replace(netloc=netloc)),
                                 data=body, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode())
    if isinstance(data, dict) and data.get("error"):
        raise RuntimeError(f"node RPC error: {data['error']}")
    return data.get("result")


def price_lookup_local(coin: dict) -> float:
    """Price per the config: manual `price` first, then price_api (coingecko:)."""
    if coin.get("price") not in ("", None):
        try:
            return float(coin["price"])
        except ValueError:
            sys.stderr.write(f"minepick: bad price value {coin['price']!r}; ignoring\n")
    api = (coin.get("price_api") or "").strip()
    if api.lower().startswith("coingecko:"):
        cg_id = api.split(":", 1)[1]
        try:
            data = _http_json_plain(f"https://api.coingecko.com/api/v3/simple/price?ids={cg_id}&vs_currencies=usd")
            return float(data[cg_id]["usd"])
        except Exception as e:
            sys.stderr.write(f"minepick: coingecko price fetch failed for {cg_id}: {e}\n")
    return None


def pool_network_stats(pool_api: str) -> dict:
    """Miningcore-style: {network_hashrate, avg_block_time, observed_blocks_per_day, source}.
    Only fields present in the payload are set; caller decides fallbacks."""
    data = _http_json_plain(pool_api)
    out = {"source": "pool_api"}
    nh = None
    for k in ("networkHashrate", "networkHashRate", "network_hashrate"):
        if isinstance(data, dict) and data.get(k):
            nh = float(data[k]); break
    if nh is None and isinstance(data, dict):
        nh = ((data.get("poolStats") or {}).get("networkHashrate"))
        nh = float(nh) if nh else None
    if nh:
        out["network_hashrate"] = nh
    bs = (data.get("blockStats") or {}) if isinstance(data, dict) else {}
    # observed blocks/day straight from the pool when available
    for k in ("blocksPerDay", "blocksPerDayAvg"):
        if bs.get(k):
            try:
                out["observed_blocks_per_day"] = float(bs[k])
            except (TypeError, ValueError):
                pass
            break
    if bs.get("lastNetworkBlockTime"):
        try:
            ts = bs["lastNetworkBlockTime"]
            if isinstance(ts, str):
                from datetime import datetime, timezone
                ts = datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
            age = max(0.0, __import__("time").time() - float(ts))
            out["block_age_s"] = age
        except (TypeError, ValueError):
            pass
    return out


def node_network_stats(node_rpc: str, n_blocks: int = 100) -> dict:
    """Node fallback: getmininginfo networkhashps + observed avg block time from
    the last n_blocks timestamps via getblockstats."""
    out = {"source": "node_rpc"}
    mi = _node_rpc(node_rpc, "getmininginfo", [])
    if isinstance(mi, dict):
        for k in ("networkhashps", "networkhashps", "netmhashps"):
            if mi.get(k):
                out["network_hashrate"] = float(mi[k]); break
        if "networkhashps" not in mi and mi.get("difficulty") and mi.get("blocktime"):
            pass  # deliberately no difficulty math — block-time method only
    def _walk_two_blocks():
        """avg block time from two timestamps n_blocks apart (works even when
        getblockstats returns a scalar 'time')."""
        tip = _node_rpc(node_rpc, "getblockcount", [])
        h0 = _node_rpc(node_rpc, "getblockhash", [tip - n_blocks])
        t0 = (_node_rpc(node_rpc, "getblock", [h0]) or {}).get("time")
        h1 = _node_rpc(node_rpc, "getblockhash", [tip])
        t1 = (_node_rpc(node_rpc, "getblock", [h1]) or {}).get("time")
        if t0 and t1 and float(t1) > float(t0):
            return (float(t1) - float(t0)) / n_blocks
        return None

    try:
        bs = _node_rpc(node_rpc, "getblockstats", [n_blocks])
        if isinstance(bs, dict):
            times = bs.get("time")
            if isinstance(times, (list, tuple)) and len(times) >= 2:
                span = float(times[-1]) - float(times[0])
                if span > 0:
                    out["avg_block_time"] = span / (len(times) - 1)
    except RuntimeError:
        pass  # getblockstats unsupported: fall through to the two-block walk
    if "avg_block_time" not in out:
        try:
            abt = _walk_two_blocks()
            if abt:
                out["avg_block_time"] = abt
        except (RuntimeError, TypeError, ValueError):
            pass
    return out


def local_coin_yield(coin: dict) -> dict:
    """Compute yield-per-hashrate for one local coin from its configured sources.
    Returns {yield_per_hash, price, source, confidence, notes:[...]} or {} if
    insufficient data — never guesses."""
    notes = []
    stats = {}
    if coin.get("pool_api"):
        try:
            stats = pool_network_stats(coin["pool_api"])
        except Exception as e:
            notes.append(f"pool_api failed: {e}")
    if not stats.get("network_hashrate") and coin.get("node_rpc"):
        try:
            stats = node_network_stats(coin["node_rpc"])
        except Exception as e:
            notes.append(f"node_rpc failed: {e}")
    try:
        reward = float(coin.get("reward") or 0)
    except ValueError:
        reward = 0.0
    network_hashrate = stats.get("network_hashrate")
    if not network_hashrate and coin.get("network_hashrate"):
        try:
            network_hashrate = float(coin["network_hashrate"])
            notes.append("using manual network_hashrate (no live source)")
        except ValueError:
            pass

    avg_bt = stats.get("avg_block_time")
    bpd = None
    if avg_bt and avg_bt > 0:
        bpd = 86400.0 / avg_bt
    elif stats.get("observed_blocks_per_day"):
        bpd = stats["observed_blocks_per_day"]
    elif coin.get("avg_block_time"):
        try:
            abt = float(coin["avg_block_time"])
            if abt > 0:
                bpd = 86400.0 / abt
                notes.append(f"using nominal avg_block_time={abt}s (no live timestamps)")
        except ValueError:
            pass

    confidence = "high"
    if not stats.get("avg_block_time") and coin.get("avg_block_time"):
        confidence = "low"
    # cross-check: pool-observed blocks/day vs 86400/measured avg block time
    if stats.get("observed_blocks_per_day") and bpd and stats.get("avg_block_time"):
        pool_bpd = stats["observed_blocks_per_day"]
        if pool_bpd > 0 and abs(bpd - pool_bpd) / pool_bpd > 0.20:
            confidence = "low"
            notes.append(f"block-time divergence: computed {bpd:.1f}/day vs pool observed "
                         f"{pool_bpd:.1f}/day")

    if reward <= 0 or not network_hashrate or not bpd:
        return {"error": "insufficient data", "notes": notes,
                "missing": [n for n, v in (("reward", reward), ("network_hashrate", network_hashrate),
                                           ("blocks_per_day", bpd)) if not v]}

    coins_per_day = bpd * reward
    yph = coins_per_day / network_hashrate
    price = price_lookup_local(coin)
    return {"yield_per_hash": yph, "coins_per_day_network": coins_per_day,
            "blocks_per_day": bpd, "reward": reward,
            "network_hashrate": network_hashrate, "price": price,
            "source": stats.get("source"), "confidence": confidence,
            "notes": notes}


def build_local_coin_rows(local_coins: dict, cost) -> dict:
    """Compute rows for every configured local coin.
    Returns {coin_key: {table_row, yield_rate, price, meta, per_gpu_profit}}.
    per_gpu_profit(H, W) computes a single GPU's day-profit for this coin, or
    is None when no price is known (coin still ranks by yield via live stats)."""
    out = {}
    for key, coin in local_coins.items():
        info = local_coin_yield(coin)
        if "error" in info:
            sys.stderr.write(f"minepick: local coin '{key}': {info['error']} "
                             f"(missing: {', '.join(info.get('missing', []))})\n")
            for n in info.get("notes", []):
                sys.stderr.write(f"minepick: local coin '{key}': {n}\n")
            continue
        yph = info["yield_per_hash"]
        price = info.get("price")
        label = coin.get("label") or key
        row = {
            "device_id": f"local:{key}", "device": f"{label} (local)",
            "brand": "local-coin", "view": "profit", "coin": key.upper(),
            "yield_day": None, "revenue_day": None, "profit_day": None,
            "cost": cost, "local_coin": True,
            "confidence": info.get("confidence"), "source": info.get("source"),
            "notes": info.get("notes", []),
        }
        if price is not None:
            def per_gpu_profit(H, W, _yph=yph, _price=price):
                return _yph * H * _price - W * 24 / 1000 * (cost if cost is not None else 0.10)
        else:
            per_gpu_profit = None
        out[key] = {
            "table_row": row,
            "yield_rate": yph,
            "price": price,
            "meta": info,
            "per_gpu_profit": per_gpu_profit,
        }
    return out


def coin_price_lookup_local(key: str, local_rows: dict):
    entry = local_rows.get(key.lower())
    if entry:
        return entry.get("price")
    return None


# ---------------- HiveOS inventory ----------------

def hive_inventory(farm_id=None, online_only=True, no_live_stats=False) -> list:
    key = os.environ.get("HIVEOS_API_KEY", "").strip()
    if not key:
        fail("HIVEOS_API_KEY not set in environment")
    headers = {"Authorization": f"Bearer {key}"}
    farms = rows(hive_fetch("/farms", headers)) or [{}]
    if farm_id:
        wanted = [s.strip().lower() for s in str(farm_id).split(",") if s.strip()]
        selected = [f for f in farms
                    if str(f.get("id")) in wanted
                    or any(w in (f.get("name") or "").lower() for w in wanted)]
        farms = selected or [{"id": farm_id}]  # fall back to raw id(s) if listing failed
    inventory = []
    skipped = []
    wanted_ids = None
    if farm_id:
        wanted_ids = {s.strip().lower() for s in str(farm_id).split(",") if s.strip()}
    for farm in farms:
        if wanted_ids and farm.get("id") is not None:
            ident = str(farm.get("id", "")).lower()
            name = (farm.get("name") or "").lower()
            if ident not in wanted_ids and not any(w in name for w in wanted_ids):
                skipped.append({"farm_id": farm.get("id"), "farm": farm.get("name"),
                                "reason": "not in FARMS filter"})
                continue
        fid = farm.get("id")
        try:
            gpu_rows = rows(hive_fetch(f"/farms/{fid}/workers/gpus", headers, quiet=True))
        except RuntimeError as exc:
            # 403 on /workers/gpus is normal for monitor-role keys; other errors are worth a warning
            if not _ignorable_hive_error(exc):
                note_failure(f"HiveOS /farms/{fid}/workers/gpus", exc)
            gpu_rows = []  # e.g. 403 for monitor-role farms — fall through to per-worker detail
        # one /workers call per farm: it carries flight sheets (current coin),
        # online state and names — used to be fetched twice per farm
        try:
            wlist = rows(hive_fetch(f"/farms/{fid}/workers", headers, quiet=True))
        except RuntimeError as exc:
            note_failure(f"HiveOS /farms/{fid}/workers", exc)
            wlist = []
        current_coins = {}
        online_map = {}
        worker_names = {}
        for w0 in wlist:
            wid0 = w0.get("id")
            fs = w0.get("flight_sheet") or {}
            current_coins[wid0] = [i.get("coin") for i in (fs.get("items") or []) if i.get("coin")]
            online_map[wid0] = (w0.get("stats") or {}).get("online")
            worker_names[wid0] = w0.get("name")
        if gpu_rows:
            # live gpu_stats for online rigs (worker detail), fetched in parallel
            live_map = {}
            if not no_live_stats:
                targets = [wid0 for wid0, online0 in online_map.items()
                           if online0 and wid0 is not None]

                def _worker_detail(wid0):
                    try:
                        return wid0, hive_fetch(f"/farms/{fid}/workers/{wid0}", headers, quiet=True)
                    except RuntimeError as exc:
                        note_failure(f"HiveOS /farms/{fid}/workers/{wid0}", exc)
                        return wid0, None

                for wid0, det0 in _parallel(_worker_detail, targets):
                    if not isinstance(det0, dict):
                        continue
                    live_map[wid0] = {
                        "gpu_stats": det0.get("gpu_stats") or [],
                        "power": (det0.get("stats") or {}).get("power_draw"),
                        "cpu": ((det0.get("hardware_info") or {}).get("cpu") or {}).get("model"),
                        # running miner's total hashrate in H/s (from miners_summary) —
                        # this is where CPU-only rigs report their live hashrate
                        "miner_hash": (sum((h.get("hash") or 0) for h in
                                           ((det0.get("miners_summary") or {}).get("hashrates") or []))
                                       or None),
                    }
            for g in gpu_rows:
                worker = g.get("worker") or {}
                wid = worker.get("id") or g.get("worker_id")
                online = online_map.get(wid)
                if online_only and online is False:
                    continue
                live = live_map.get(wid) or {}
                row = {
                    "farm_id": fid, "farm": farm.get("name", str(fid)),
                    "rig": worker.get("name") or g.get("worker_name"),
                    "rig_id": wid,
                    "gpu_index": g.get("index", g.get("gpu_index")),
                    "gpu": g.get("model") or g.get("name"),
                    "status": online, "gpu_status": g.get("status"),
                    "mining_coins": current_coins.get(wid) or [],
                    "rig_power_draw": live.get("power"),
                }
                st = next((s for s in live.get("gpu_stats", [])
                           if s.get("bus_number") == g.get("bus_number")
                           or s.get("index") == g.get("index", g.get("gpu_index"))), None)
                if st:
                    # HiveOS reports hash in ~1/1024 of H/s (verified vs hashrate.no benchmarks)
                    row["live_hash"] = (st.get("hash") or 0) * 1024 if st.get("hash") else None
                    row["live_power"] = st.get("power")
                inventory.append(row)
            # CPU-only workers have no rows in /workers/gpus (Verus CPU miners,
            # iGPU-only boxes, workers whose GPU inventory entry went stale).
            # Keep them in the fleet view with the coin they are mining.
            gpu_workers = {g.get("worker", {}).get("id") or g.get("worker_id") for g in gpu_rows}
            for wid0, online0 in online_map.items():
                if wid0 is None or wid0 in gpu_workers:
                    continue
                if online_only and online0 is False:
                    continue
                live = live_map.get(wid0) or {}
                row = {
                    "farm_id": fid, "farm": farm.get("name", str(fid)),
                    "rig": worker_names.get(wid0), "rig_id": wid0,
                    "gpu_index": None, "gpu": None, "cpu": live.get("cpu"),
                    "status": online0, "gpu_status": None,
                    "mining_coins": current_coins.get(wid0) or [],
                    "rig_power_draw": live.get("power") or None,
                }
                if live.get("miner_hash"):
                    row["cpu_hash"] = live["miner_hash"]
                inventory.append(row)
            continue
        # fallback: worker list + per-worker detail (works for monitor-role farms)
        workers = wlist  # already fetched once above
        if not workers:
            skipped.append({"farm_id": fid, "farm": farm.get("name", str(fid)),
                            "reason": "unauthorized/inaccessible"})
        # per-worker details fetched up front, in parallel, for workers whose
        # list entry carries no GPU inventory (one round trip instead of N)
        need_detail = [w.get("id") for w in workers
                       if w.get("id") and not (w.get("gpus") or [])
                       and not (online_only and (w.get("stats") or {}).get("online") is False)]

        def _fallback_detail(wid):
            try:
                return wid, hive_fetch(f"/farms/{fid}/workers/{wid}", headers, quiet=True)
            except RuntimeError as exc:
                note_failure(f"HiveOS /farms/{fid}/workers/{wid}", exc)
                return wid, None

        details = dict(_parallel(_fallback_detail, need_detail))
        for w in workers:
            wstats = w.get("stats") or {}
            online = wstats.get("online")
            if online_only and online is False:
                continue
            fs = w.get("flight_sheet") or {}
            coins = [i.get("coin") for i in (fs.get("items") or []) if i.get("coin")]
            gpus = w.get("gpus") or []
            gpu_stats = None
            rig_power = None
            cpu = None
            cpu_power = None
            miner_hash = None
            if not gpus and w.get("id"):
                det = details.get(w.get("id"))
                gpus = (det.get("gpu_info") or []) if isinstance(det, dict) else []
                if isinstance(det, dict):
                    cpu = ((det.get("hardware_info") or {}).get("cpu") or {}).get("model")
                    cpu_power = (det.get("stats") or {}).get("power_draw")
                    miner_hash = (sum((h.get("hash") or 0) for h in
                                      ((det.get("miners_summary") or {}).get("hashrates") or []))
                                  or None)
                if online and not no_live_stats and isinstance(det, dict):
                    gpu_stats = det.get("gpu_stats") or None
                    rig_power = (det.get("stats") or {}).get("power_draw")
            elif online and not no_live_stats:
                gpu_stats = w.get("gpu_stats") or None
                rig_power = wstats.get("power_draw")
            rows_added = 0
            for i, g in enumerate(gpus or []):
                if "model" in g or "name" in g:
                    row = {
                        "farm_id": fid, "farm": farm.get("name", str(fid)),
                        "rig": w.get("name"), "rig_id": w.get("id"),
                        "gpu_index": g.get("index", i),
                        "gpu": g.get("model") or g.get("name"),
                        "status": online, "gpu_status": g.get("status"),
                        "mining_coins": coins,
                        "rig_power_draw": rig_power,
                    }
                    if gpu_stats:
                        st = next((s for s in gpu_stats
                                   if s.get("bus_number") == g.get("bus_number")
                                   or s.get("index") == g.get("index", i)), None)
                        if st:
                            row["live_hash"] = (st.get("hash") or 0) * 1024 if st.get("hash") else None
                            row["live_power"] = st.get("power")
                    inventory.append(row)
                    rows_added += 1
            if not rows_added:
                # CPU-only worker (no usable GPU entries) — keep it visible
                row = {"farm_id": fid, "farm": farm.get("name", str(fid)),
                       "rig": w.get("name"), "rig_id": w.get("id"),
                       "gpu_index": None, "gpu": None, "cpu": cpu,
                       "status": online, "gpu_status": None,
                       "mining_coins": coins, "rig_power_draw": cpu_power or None}
                if miner_hash:
                    row["cpu_hash"] = miner_hash
                inventory.append(row)
    return inventory, skipped


# ---------------- Ranking ----------------

def rank_device_estimates(estimates: list, view: str = "profit") -> list:
    """estimates: output of parse_device_estimates; pick one view per device, rank."""
    per_device = {}
    for r in estimates:
        if r.get("view") != view:
            continue
        if r["device_id"] not in per_device or (r.get("profit_day") or 0) > (per_device[r["device_id"]].get("profit_day") or 0):
            # keep best coin within this view
            cur = per_device.get(r["device_id"])
            if cur is None or (r.get("profit_day") or float("-inf")) >= (cur.get("profit_day") or float("-inf")):
                per_device[r["device_id"]] = r
    out = list(per_device.values())
    return sorted(out, key=lambda o: o.get("profit_day") or o.get("revenue_day") or float("-inf"), reverse=True)


def device_ranking(args):
    payload = hr_fetch(f"/{KINDS[args.kind]}", {"device": args.device, "powerCost": args.cost})
    if args.raw:
        json.dump(payload, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return
    out = rank_device_estimates(rows(payload))
    out = out[:1] if args.top else out[: args.limit]
    json.dump(attach_fetch_warnings({"kind": args.kind, "device": args.device, "cost": args.cost,
                                     "count": len(out), "rows": out}), sys.stdout, indent=2)
    sys.stdout.write("\n")


def coin_ranking(args):
    payload = hr_fetch("/coins", {"coin": args.coin, "powerCost": args.cost})
    out = [r for r in rows(payload)
           if str(r.get("ticker", r.get("coin", ""))).upper() == args.coin.upper()]
    json.dump(attach_fetch_warnings({"kind": "coin", "coin": args.coin, "cost": args.cost,
                                     "count": len(out), "rows": out}), sys.stdout, indent=2)
    sys.stdout.write("\n")


def rig_watts_calc(rig: dict, is_octo: bool):
    """Rig power draw in watts: wall power for octo-style chassis rigs (fans/PSU
    included — matches the live-profit allocation), else the sum of per-GPU
    power readings when every GPU reports one. None = unknown (offline rig or
    missing readings) — never guess, or profit/watt would be overstated."""
    rp = next((g.get("rig_power_draw") for g in rig["gpus"] if g.get("rig_power_draw")), None)
    gpu_powers = [g.get("live_power") for g in rig["gpus"]]
    gpu_sum = sum(w for w in gpu_powers if w)
    if is_octo and rp and gpu_sum and rp > gpu_sum:
        return rp
    if gpu_powers and all(w is not None for w in gpu_powers):
        return gpu_sum
    return None


def mark_pareto(rig_rows):
    """Flag Pareto-optimal rigs on ($/day, $/day/W): a rig is optimal if no
    other rig beats it on BOTH axes. Rigs with unknown watts can't be
    evaluated on efficiency and get pareto=None (no star, not a judgment)."""
    cands = [r for r in rig_rows if r.get("profit_per_watt") is not None]
    for r in rig_rows:
        r["pareto"] = None if r.get("profit_per_watt") is None else False
    for a in cands:
        a_p, a_e = a["rig_best_profit_day"], a["profit_per_watt"]
        dominated = any(b is not a
                        and b["rig_best_profit_day"] >= a_p
                        and b["profit_per_watt"] >= a_e
                        and (b["rig_best_profit_day"] > a_p
                             or b["profit_per_watt"] > a_e)
                        for b in cands)
        a["pareto"] = not dominated


def rig_actual_profit_day(r) -> float:
    """What a rig actually earns per day: live-measured profit when HiveOS
    stats exist, else the estimator's profit for the coin it is mining,
    else 0. Never substitutes best-coin potential — a rig off its best coin
    earns what it mines, not what it could."""
    if r.get("has_live_stats") and isinstance(r.get("rig_live_profit_day"), (int, float)):
        return r["rig_live_profit_day"]
    mp = r.get("rig_mining_profit_day")
    return float(mp) if isinstance(mp, (int, float)) else 0.0


# hashrate.no benchmark-file hashrate units are NOT uniform across coins (each
# algo's benchmark set ships in its own scale). Verified against real-world
# hashrates: VRSC units are H/s×1000 (EPYC 7773X entry 145,290,000 ≈ 145.3
# kH/s real; 7945HX ~47 kH/s plausible) while XEL entries look like plain H/s
# (EPYC 9754 94,500 ≈ 94.5 kH/s). Coins without a verified entry default to 1 —
# extend the map only with an empirically verified anchor.
CPU_BENCHMARK_HASH_SCALES = {"vrsc": 1000}


def cpu_live_profit_day(cpu_hash, coin, yield_rates, cost, watts):
    """Net $/day for a CPU-only rig from its measured hashrate — same math as
    the GPU live path (yield-per-hash × hash × price − watts·24·$/kWh/1000).
    cpu_hash is plain H/s as HiveOS reports it in miners_summary; yield_rates
    are coins/day per the benchmark file's hashrate unit for that coin, which
    for VRSC is H/s×1000 (see CPU_BENCHMARK_HASH_SCALES — the CPU sibling of
    the GPU path's ×1024). None when the mined coin has no yield or price
    data — never guess. CPU boxes report no power sensors (power_draw=0), so
    watts is usually falsy: revenue-only, and the caller flags
    cpu_power_known=False so the UI can mark it with '+? power'."""
    if not cpu_hash or not coin:
        return None
    mcu = COIN_ALIASES.get(str(coin).lower(), str(coin).upper())
    yph = yield_rates.get(mcu)
    price = coin_price_lookup(mcu)
    if not (yph and price):
        return None
    rev = yph * cpu_hash * CPU_BENCHMARK_HASH_SCALES.get(mcu.lower(), 1) * price
    return rev - (watts or 0) * 24 / 1000 * (cost if cost is not None else 0.10)


def cpu_model_slug(cpu_model, cpu_table):
    """Resolve a HiveOS CPU name ("AMD Ryzen 9 7950X3D") to hashrate.no's CPU
    slug space. Longest containment match wins, so "7950x3d" beats "7950x" for
    an X3D box — sibling models benchmark differently and a greedy first
    substring match mis-anchors them. None when the model is unknown."""
    s = slug(cpu_model)
    if not s:
        return None
    fixed = SLUG_FIXES.get(s, s)
    if fixed in cpu_table:
        return fixed
    # user config aliases: "HiveOS Name=hashrate.no Model" pairs from MODEL_ALIASES
    for raw in (os.environ.get("MODEL_ALIASES") or "").split(","):
        if "=" in raw:
            hive_name, hr_model = raw.split("=", 1)
            if slug(hive_name) == s and slug(hr_model) in cpu_table:
                return slug(hr_model)
    best = None
    for cand in cpu_table:
        if cand and (cand in s or s in cand):
            if best is None or len(cand) > len(best):
                best = cand
    return best


def cpu_best_coin(cpu_model, cpu_table, cpu_per_coin):
    """Best-paying coin for a CPU-only rig, on hashrate.no's OWN per-model
    benchmark numbers (the site's calculator): every coin priced at its OWN
    algorithm's benchmark hashrate for this CPU model. NEVER price one coin
    with another algo's hashrate — a 7950X does ~60 kH/s VerusHash but only
    ~24.6 kH/s Xelis-Hash, and doing so overstated XEL ~2.5x ($2.02/day shown
    where the calculator says $0.83 revenue; caught live 2026-12-09).
    Returns (coin, profit, slug) or None when the model or its coin data is
    unknown — never guesses. The rig's measured hashrate stays reserved for
    its mined coin's live number (same algo, so the units match)."""
    anchor = cpu_model_slug(cpu_model, cpu_table)
    if not anchor:
        return None
    s = slug(cpu_model)
    fixed = SLUG_FIXES.get(s, s)
    candidates = {}
    for key_s in {anchor, s, fixed}:
        if not key_s:
            continue
        for k, profit in cpu_per_coin.items():
            if isinstance(profit, (int, float)) and k.startswith(f"{key_s}|"):
                coin = k.split("|", 1)[1]
                if coin not in candidates or profit > candidates[coin]:
                    candidates[coin] = profit
    if not candidates:
        return None
    coin = max(candidates, key=lambda c: candidates[c])
    return coin, candidates[coin], anchor


def hive(args):
    inventory, skipped = hive_inventory(args.farm, online_only=not args.offline,
                                       no_live_stats=args.no_live_stats)
    if args.rig:
        pat = re.compile(args.rig, re.I)
        inventory = [i for i in inventory if pat.search(i.get("rig") or "")]

    if args.inventory_only:
        gpu_only = [i for i in inventory if i.get("gpu")]
        inv = attach_fetch_warnings({"mode": "inventory", "count": len(gpu_only),
                                     "skipped_farms": skipped, "gpus": gpu_only})
        json.dump(inv, sys.stdout, indent=2)  # inventory stays JSON always
        sys.stdout.write("\n")
        return

    # ONE hashrate.no fetch for all devices, then local matching
    table, per_coin, yield_rates = hr_fetch_all_devices(args.kind, args.cost)
    # CPU-kind tables: per-H/s coin yield for CPU-only rigs' live earnings
    # (mined coin only — same algo as the measured hashrate) plus the per-model
    # per-coin profit table + best rows that power their best-coin comparison.
    # Failing here only leaves CPU rigs unpriced — the report still renders.
    cpu_table, cpu_per_coin, cpu_yield_rates = {}, {}, {}
    # only worth a CPU table (+ its benchmarks) when the fleet has CPU-only rows
    has_cpu_rows = any(not i.get("gpu") for i in inventory)
    if has_cpu_rows and not args.no_live_stats:
        try:
            cpu_table, cpu_per_coin, cpu_yield_rates = hr_fetch_all_devices("cpu", args.cost)
        except RuntimeError as exc:  # HashrateApiError is a RuntimeError; CPU rigs just stay unpriced
            note_failure("cpuEstimates", exc)
            cpu_table = cpu_per_coin = {}
            cpu_yield_rates = {}

    # LOCAL COINS (hashrate.no-unknown): merge their yields/prices into the
    # same dicts the rest of the pipeline reads, so live-stat profit, rig
    # rollups and switch suggestions work for them unchanged.
    lc_path = local_coins_file()
    if lc_path:
        global _local_rows
        _local_rows = build_local_coin_rows(load_local_coins(lc_path), args.cost)
        for key, entry in _local_rows.items():
            cu = key.upper()
            yield_rates[cu] = entry["yield_rate"]
            # mined-coin profit lookups: use live HiveOS hashrate at render time
            # is impossible here (table lookup is per model slug), so estimate
            # per-coin profits at the benchmark hashrate of each matched GPU
            # model is NOT available — instead the per-GPU live path below
            # computes exact profits from measured hashrates.
            per_coin[f"local:{cu}"] = entry  # exposes meta to JSON consumers
        local_meta = {k.upper(): e["meta"] for k, e in _local_rows.items()}
    else:
        _local_rows.clear()
        local_meta = {}

    # Rig-level breakout: best coin per rig via per-GPU model match
    rigs = {}
    unmatched = set()
    for inv in inventory:
        best = match_device(inv.get("gpu"), table) if inv.get("gpu") else None
        if best is None and inv.get("gpu"):
            unmatched.add(inv["gpu"])
        key = (inv.get("farm"), inv.get("rig"))
        rig = rigs.setdefault(key, {"farm": inv.get("farm"), "rig": inv.get("rig"),
                                    "status": inv.get("status"), "gpus": [],
                                    "mining_coins": inv.get("mining_coins") or [],
                                    "rig_best_profit_day": 0.0})
        if not inv.get("gpu"):
            # CPU-only worker row: no GPU math, but keep the box visible and
            # give it the same best-coin comparison GPU rigs get, priced from
            # its measured hashrate against every coin with a known CPU yield
            # (COINS-preferred coins ride in via the /coins yield fallback).
            rig["cpu_only"] = True
            if inv.get("cpu"):
                rig["cpu"] = inv["cpu"]
            if inv.get("cpu_hash"):
                rig["cpu_hash"] = max(rig.get("cpu_hash") or 0, inv["cpu_hash"])
                mc = (inv.get("mining_coins") or [None])[0]
                watts = inv.get("rig_power_draw")
                cp = cpu_live_profit_day(inv["cpu_hash"], mc, cpu_yield_rates,
                                         args.cost, watts)
                if cp is not None:
                    rig["cpu_live_profit_day"] = max(rig.get("cpu_live_profit_day") or 0.0, cp)
                    if not watts:
                        rig["cpu_power_known"] = False
                # best-coin comparison on hashrate.no's per-model benchmarks:
                # each coin priced at its OWN algo's hashrate for this CPU
                # (a measured VerusHash rate must never price another algo —
                # it overstated XEL ~2.5x, caught live 2026-12-09)
                cpu_best = cpu_best_coin(inv.get("cpu"), cpu_table, cpu_per_coin)
                if cpu_best:
                    rig["cpu_best_coin"] = cpu_best[0]
                    rig["cpu_best_profit_day"] = cpu_best[1]
                    # rank/count the box in the fleet's best-coin math
                    rig["rig_best_profit_day"] += cpu_best[1]
                    match = coin_matches([mc], cpu_best[0]) if mc else False
                    rig["already_mining"] = (match if "already_mining" not in rig
                                             else (rig["already_mining"] and match))
                    if mc:
                        # switch-gain basis: the mined coin's benchmark profit for
                        # this model — same estimator basis as the best coin, like
                        # the GPU path (the measured live number stays in the live
                        # column, priced only for its own algo)
                        mcu = COIN_ALIASES.get(str(mc).lower(), str(mc).upper())
                        s0 = slug(inv.get("cpu") or "")
                        mined_profit = next((cpu_per_coin[f"{k}|{mcu}"]
                                             for k in (cpu_best[2], s0, SLUG_FIXES.get(s0, s0))
                                             if k and isinstance(cpu_per_coin.get(f"{k}|{mcu}"), (int, float))),
                                            None)
                        if mined_profit is not None:
                            rig["rig_mining_profit_day"] = (rig.get("rig_mining_profit_day", 0.0) + mined_profit)
                        else:
                            rig["gain_known"] = False  # mined coin unpriced for this model
            continue
        # live-measured profit for the coin actually being mined (online rigs only)
        live_profit = None
        mc = (inv.get("mining_coins") or [None])[0]
        if mc and inv.get("live_hash"):
            mcu = COIN_ALIASES.get(str(mc).lower(), str(mc).upper())
            yph = yield_rates.get(mcu)
            price = coin_price_lookup(mcu)
            if yph and price:
                rev = yph * inv["live_hash"] * price
                watts = inv.get("live_power") or 0
                live_profit = rev - watts * 24 / 1000 * (args.cost if args.cost is not None else 0.10)
        # local coins compete for best-coin when live stats exist: their yield
        # comes from network math, profit from the GPU's measured hashrate/watts
        local_best = None
        if inv.get("live_hash"):
            for lkey, lentry in _local_rows.items():
                if not lentry.get("per_gpu_profit"):
                    continue
                lp = lentry["per_gpu_profit"](inv["live_hash"], inv.get("live_power") or 0)
                if lp is None:
                    continue
                if local_best is None or lp > local_best[1]:
                    local_best = (lkey.upper(), lp)
        if local_best and (best is None or not isinstance(best.get("profit_day"), (int, float))
                           or local_best[1] > best["profit_day"]):
            best = {"coin": local_best[0], "profit_day": local_best[1],
                    "revenue_day": None, "local_coin": True}
        rig["gpus"].append({"gpu": inv.get("gpu"),
                            "best_coin": best and best["coin"],
                            "best_profit_day": best and best.get("profit_day"),
                            "best_revenue_day": best and best.get("revenue_day"),
                            "live_profit_day": live_profit,
                            "live_hash": inv.get("live_hash"),
                            "live_power": inv.get("live_power")})
        if best is not None:
            match_this = coin_matches(inv.get("mining_coins"), best and best.get("coin"))
            rig["already_mining"] = match_this if "already_mining" not in rig else (rig["already_mining"] and match_this)
        # profit of the coin currently being mined, from the hashrate.no table
        if inv.get("mining_coins") and inv.get("gpu") and best is not None:
            s = slug(inv["gpu"])
            mcu = COIN_ALIASES.get(str(inv["mining_coins"][0]).lower(),
                                   str(inv["mining_coins"][0]).upper())
            local_entry = _local_rows.get(mcu.lower())
            if local_entry and inv.get("live_hash"):
                # local coin: profit from measured hashrate/watts, not the table
                lp = local_entry["per_gpu_profit"](inv["live_hash"], inv.get("live_power") or 0) if local_entry.get("per_gpu_profit") else None
                if isinstance(lp, (int, float)):
                    rig["rig_mining_profit_day"] = rig.get("rig_mining_profit_day", 0.0) + lp
                else:
                    rig["gain_known"] = False  # local coin without price
            elif str((best.get("coin") or "")).upper() == mcu:
                rig["rig_mining_profit_day"] = rig.get("rig_mining_profit_day", 0.0) + (best.get("profit_day") or 0)
            else:
                mc_profit = per_coin.get(f"{s}|{mcu}") or per_coin.get(f"{SLUG_FIXES.get(s, s)}|{mcu}")
                if isinstance(mc_profit, (int, float)):
                    rig["rig_mining_profit_day"] = rig.get("rig_mining_profit_day", 0.0) + mc_profit
                else:
                    # mined-coin profit unknown for this device -> gain can't be computed honestly
                    rig["gain_known"] = False
        if best and isinstance(best.get("profit_day"), (int, float)):
            rig["rig_best_profit_day"] += best["profit_day"]

    # Octominer-style chassis: rig wall power is authoritative. Recompute per-GPU
    # live profit with overhead allocated proportionally to each GPU's power share.
    octo_res = [s.strip().lower() for s in
                (os.environ.get("OCTOMINERS") or "").split(",") if s.strip()]
    import re as _re
    for key, rig in rigs.items():
        if not (octo_res and any(_re.search(r, str(key[-1]).lower()) for r in octo_res)):
            continue
        rp = next((g.get("rig_power_draw") for g in rig["gpus"] if g.get("rig_power_draw")), None)
        gs = sum(g.get("live_power") or 0 for g in rig["gpus"])
        if not (rp and gs and rp > gs):
            continue
        for g in rig["gpus"]:
            if not (g.get("live_hash") and g.get("live_power")):
                continue
            mc0 = (rig.get("mining_coins") or [None])[0]
            if not mc0:
                continue
            mcu0 = COIN_ALIASES.get(str(mc0).lower(), str(mc0).upper())
            yph0 = yield_rates.get(mcu0)
            price0 = coin_price_lookup(mcu0)
            if not (yph0 and price0):
                continue
            watts = g["live_power"] + (rp - gs) * (g["live_power"] / gs)
            g["live_profit_day"] = yph0 * g["live_hash"] * price0 - watts * 24 / 1000 * (
                args.cost if args.cost is not None else 0.10)

    # per-rig coin split: {COIN: gpu_count} over matched GPUs
    octo_res_check = [s.strip().lower() for s in
                      (os.environ.get("OCTOMINERS") or "").split(",") if s.strip()]
    for rig in rigs.values():
        split = {}
        for g in rig["gpus"]:
            if g.get("best_coin"):
                split[g["best_coin"]] = split.get(g["best_coin"], 0) + 1
        rig["coin_split"] = split
        # live-measured profit: GPUs with live stats (for the mined coin) plus
        # CPU-only rigs' measured-hashrate earnings
        gpu_live = sum(g["live_profit_day"] for g in rig["gpus"]
                       if isinstance(g.get("live_profit_day"), (int, float)))
        cpu_live = rig.get("cpu_live_profit_day")
        rig["rig_live_profit_day"] = gpu_live + (cpu_live or 0.0)
        rig["has_live_stats"] = (any(g.get("live_hash") for g in rig["gpus"])
                                 or cpu_live is not None)
        # rig power + efficiency: wall power for octo-style rigs, else the sum of
        # per-GPU readings (only when EVERY GPU reports one — no silent guessing)
        import re as _re2
        is_octo = bool(octo_res_check and
                       any(_re2.search(r, str(rig.get("rig") or "").lower()) for r in octo_res_check))
        rig["rig_watts"] = rig_watts_calc(rig, is_octo)
        bp = rig["rig_best_profit_day"]
        rig["profit_per_watt"] = (round(bp / rig["rig_watts"], 4)
                                  if rig["rig_watts"] and isinstance(bp, (int, float)) else None)

    rig_rows = sorted(rigs.values(), key=lambda r: r["rig_best_profit_day"], reverse=True)
    profitable = [r for r in rig_rows if r["rig_best_profit_day"] > 0]
    mark_pareto(rig_rows)

    # per-model rollup
    models = {}
    for inv in inventory:
        if not inv.get("gpu"):
            continue  # CPU-only workers are not GPU models
        best = match_device(inv.get("gpu"), table)
        m = models.setdefault(inv.get("gpu") or "unknown",
                              {"model": inv.get("gpu"), "count": 0,
                               "best_coin": best and best["coin"],
                               "profit_day_each": best and best.get("profit_day"),
                               "revenue_day_each": best and best.get("revenue_day")})
        m["count"] += 1

    if args.summary:
        summary = {
            "mode": "summary", "cost": args.cost,
            "farms_checked": sorted({r["farm"] for r in rig_rows}),
            "gpus_total": sum(1 for i in inventory if i.get("gpu")),
            "profitable_rigs": len(profitable),
            "skipped_farms": skipped,
            "unmatched_models": sorted(unmatched),
            "fleet_profit_day": round(sum(rig_actual_profit_day(r) for r in rig_rows), 2),
            "fleet_profit_month": round(sum(rig_actual_profit_day(r) for r in rig_rows) * 30, 2),
            "fleet_best_profit_day": round(sum(r["rig_best_profit_day"] for r in rig_rows), 2),
            "rigs": [{"farm": r["farm"], "rig": r["rig"],
                      "gpus": len(r["gpus"]),
                      "cpu": r.get("cpu"),
                      "cpu_hash": r.get("cpu_hash"),
                      "cpu_only": r.get("cpu_only", False),
                      "cpu_power_known": r.get("cpu_power_known"),
                      "pareto": r.get("pareto"),
                      "best_coin": (next((g["best_coin"] for g in r["gpus"] if g["best_coin"]), None)
                                    or r.get("cpu_best_coin")),
                      "coin_split": r.get("coin_split") or {},
                      "mining": r.get("mining_coins") or [],
                      "already_mining": r.get("already_mining", False),
                      "profit_day": round(r["rig_best_profit_day"], 2),
                      "rig_watts": r.get("rig_watts"),
                      "profit_per_watt": r.get("profit_per_watt"),
                      "live_profit_day": (round(r["rig_live_profit_day"], 2)
                                          if r.get("has_live_stats") and r["rig_live_profit_day"] else None),
                      "source": "live" if r.get("has_live_stats") else "estimate"}
                     for r in rig_rows],
            "switches": [{"farm": r["farm"], "rig": r["rig"],
                          "gpus": len(r["gpus"]),
                          "from": (r.get("mining_coins") or ["-"])[0],
                          "to": (next((g["best_coin"] for g in r["gpus"] if g["best_coin"]), None)
                                 or r.get("cpu_best_coin")),
                          "gain_day": (round(r["rig_best_profit_day"] - r.get("rig_mining_profit_day", 0.0), 2)
                                       if r.get("gain_known", True) else None),
                          "gain_month": (round((r["rig_best_profit_day"] - r.get("rig_mining_profit_day", 0.0)) * 30, 2)
                                         if r.get("gain_known", True) else None)}
                         for r in rig_rows
                         if not r.get("already_mining", False)
                         and r.get("mining_coins")
                         and (not r.get("cpu_only") or r.get("cpu_best_coin"))],
        }
        attach_fetch_warnings(summary)
        if args.format == "table":
            print_table(summary)
        else:
            json.dump(summary, sys.stdout, indent=2)
            sys.stdout.write("\n")
        return

    full = {"mode": "hive", "cost": args.cost,
            "gpus_total": sum(1 for i in inventory if i.get("gpu")),
            "skipped_farms": skipped,
            "profitable_rigs": len(profitable),
            "unmatched_models": sorted(unmatched),
            "rigs": rig_rows,
            "gpu_models": sorted(models.values(),
                                 key=lambda m: m.get("profit_day_each") or float("-inf"),
                                 reverse=True)}
    attach_fetch_warnings(full)
    if args.format == "table":
        print_table(full)
    else:
        json.dump(full, sys.stdout, indent=2)
        sys.stdout.write("\n")





ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def vpad(s: str, width: int, right: bool = False) -> str:
    """Pad a string to `width` visible columns, ignoring ANSI escapes."""
    vis = len(ANSI_RE.sub("", s))
    pad = " " * max(0, width - vis)
    return (pad + s) if right else (s + pad)

def print_table(payload: dict) -> None:
    """Render hive/summary payloads as an aligned ASCII table."""
    def row(cells, widths, sep=" | "):
        line = sep.join(str(c).ljust(w) for c, w in zip(cells, widths))
        return "  " + line

    if payload.get("mode") == "summary":
        cost = payload.get("cost")
        print(f"\nFleet: {', '.join(payload.get('farms_checked') or [])}  @ ${cost}/kWh")
        best_pot = payload.get("fleet_best_profit_day")
        best_s = (f"  |  best-coin potential: ${best_pot}/day"
                  if isinstance(best_pot, (int, float)) else "")
        print(f"Profit: ${payload['fleet_profit_day']}/day (mining now){best_s}"
              f"  |  {payload['profitable_rigs']} profitable rigs, {payload['gpus_total']} GPUs")
        if payload.get("unmatched_models"):
            print(f"Unmatched models: {', '.join(payload['unmatched_models'])}")
        print()
        hdr = ["Rig", "GPUs", "Mining", "Best", "Split", "Status", "$/day", "Watts", "$/day/W", "+$/day if switched"]
        rigs = sorted(payload["rigs"], key=lambda r: r["profit_day"], reverse=True)
        sw = {x["rig"]: x for x in payload.get("switches", [])}
        rows = [[(("\033[1m★\033[0m " if r.get("pareto") else "") +
                  r["rig"].replace(payload["farms_checked"][0] + " / ", "") if len(payload.get("farms_checked", [])) == 1 else
                 (("\033[1m★\033[0m " if r.get("pareto") else "") + r["rig"])),
                 r["gpus"],
                 (", ".join(r.get("mining") or []) or "-"),
                 r["best_coin"] or "-",
                 " ".join(f"{c}x{n}" for c, n in (r.get("coin_split") or {}).items()) or "-",
                 ("\033[32m● optimal\033[0m" if r.get("already_mining") else "\033[33m○ mixed/switch\033[0m"),
                 ((f"\033[1m\033[36m${r['live_profit_day']:.2f} live\033[0m"
                   if r.get("live_profit_day") is not None else f"\033[1m${r['profit_day']:.2f}\033[0m")),
                 (f"{r['rig_watts']:.0f}" if r.get("rig_watts") else "-"),
                 (f"{r['profit_per_watt']:.3f}" if r.get("profit_per_watt") is not None else "-"),
                 ((f"+${sw[r['rig']]['gain_day']:.2f}" if r["rig"] in sw and sw[r["rig"]]["gain_day"] is not None
                   else ("+? (coin data missing)" if r["rig"] in sw else "-")))]
                for r in rigs]
        widths = [max(len(ANSI_RE.sub("", str(row[c]))) for row in [hdr] + rows) for c in range(len(hdr))]
        print(row(hdr, widths))
        print("  " + "-+-".join("-" * w for w in widths))
        for j, r in enumerate(rows):
            # zebra striping: dim alternate rows so the eye tracks horizontally
            line = "  " + " | ".join(vpad(str(c), widths[i], right=(i in (1, 6, 7, 8, 9)))
                                     for i, c in enumerate(r))
            if j % 2 == 1:
                line = "\033[2m" + line + "\033[0m"
            print(line)
        print()
    elif payload.get("mode") == "hive":
        print(f"\nCost: ${payload.get('cost')}/kWh  |  {payload['gpus_total']} GPUs  |  "
              f"{payload['profitable_rigs']} profitable rigs")
        print("\nRIGS (whole-rig profit/day):")
        hdr = ["Farm", "Rig", "GPUs", "$/day"]
        rows = [[r["farm"], r["rig"] or "-", len(r["gpus"]), f"${r['rig_best_profit_day']:.2f}"]
                for r in payload["rigs"]]
        widths = [max(len(str(row[c])) for row in [hdr] + rows) for c in range(len(hdr))]
        print(row(hdr, widths))
        print("  " + "-+-".join("-" * w for w in widths))
        for r in rows:
            print("  " + " | ".join(vpad(str(c), widths[i], right=(i == 3))
                                    for i, c in enumerate(r)))
        print("\nMODELS (per-GPU profit/day):")
        hdr = ["Model", "Count", "Coin", "$/day"]
        rows = [[m["model"] or "unknown", m["count"], m.get("best_coin") or "-",
                 f"${m['profit_day_each']:.2f}" if m.get("profit_day_each") is not None else "-"]
                for m in payload["gpu_models"]]
        widths = [max(len(str(row[c])) for row in [hdr] + rows) for c in range(len(hdr))]
        print(row(hdr, widths))
        print("  " + "-+-".join("-" * w for w in widths))
        for r in rows:
            print("  " + " | ".join(vpad(str(c), widths[i], right=(i == 3))
                                    for i, c in enumerate(r)))
        print()


def main():
    ap = argparse.ArgumentParser(description="Rank hashrate.no estimates as JSON; optional HiveOS join")
    ap.add_argument("--kind", choices=sorted(KINDS), default="gpu", help="device class (default gpu)")
    ap.add_argument("--device", help="device name, e.g. '5090', 'CMP 170HX', '7950X3D'")
    ap.add_argument("--coin", help="limit to one coin ticker (e.g. BTC)")
    ap.add_argument("--cost", type=float, default=None, help="power cost $/kWh (0-1.00); forwarded as powerCost")
    ap.add_argument("--limit", type=int, default=50, help="max rows out (default 50)")
    ap.add_argument("--top", action="store_true", help="emit only the single best row")
    ap.add_argument("--hive", action="store_true", help="pull HiveOS inventory and join against hashrate.no")
    ap.add_argument("--farm", help="HiveOS farm id filter")
    ap.add_argument("--rig", help="HiveOS rig name regex filter")
    ap.add_argument("--inventory-only", action="store_true", help="with --hive: list GPUs only, no profitability join")
    ap.add_argument("--summary", action="store_true", help="with --hive: compact per-rig profit rollup (whole-rig totals)")
    ap.add_argument("--format", choices=["json", "table"], default="json", help="output format (default json)")
    ap.add_argument("--offline", action="store_true", help="include offline rigs too (default: online rigs only)")
    ap.add_argument("--no-live-stats", action="store_true", help="skip live hashrate/power measurement from online rigs")
    ap.add_argument("--raw", action="store_true", help="emit hashrate.no API payload unmodified")
    ap.add_argument("--refresh", action="store_true",
                    help="refresh prices/estimates/HiveOS live (benchmarks stay cached)")
    args = ap.parse_args()
    load_envfile()
    global FORCE_REFRESH, _quota_body_this_run, _refresh_memo, _fetch_failures, _stale_notes
    FORCE_REFRESH = bool(args.refresh)
    _quota_body_this_run = None   # fresh run: no quota block known yet
    _refresh_memo = {}            # --refresh fetches each URL once per run
    _fetch_failures = []          # swallowed failures, reported at the end
    _stale_notes = {}             # label -> oldest age/count of cached copies served
    if args.farm is None and os.environ.get("FARMS"):
        args.farm = os.environ["FARMS"]  # comma-separated farm ids or names
    if os.environ.get("LIVE_STATS", "1").strip().lower() in ("0", "false", "no"):
        args.no_live_stats = True
    args.offline = args.offline or os.environ.get("OFFLINE", "0").strip().lower() in ("1", "true", "yes")
    if args.cost is None and os.environ.get("POWER_COST"):
        try:
            args.cost = float(os.environ["POWER_COST"])
        except ValueError:
            pass

    try:
        if args.hive:
            hive(args)
        elif args.coin:
            coin_ranking(args)
        else:
            device_ranking(args)
    finally:
        # also runs when the run aborts, so swallowed failures never go unsaid
        report_fetch_failures()


if __name__ == "__main__":
    try:
        main()
    except HashrateApiError as e:
        print(json.dumps({"error": "hashrate_no_api", "detail": str(e),
                          "hint": "monthly API quota exceeded; wait for reset or upgrade plan"}))
        sys.exit(2)
    except RuntimeError as e:
        fail(_redact(str(e)))
