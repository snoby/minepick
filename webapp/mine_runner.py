"""Run the minepick CLI in an isolated subprocess."""
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

REPO_DIR = Path(__file__).resolve().parent.parent
_cache = {}
_cache_lock = threading.Lock()
# Fixed set of striped locks: a fill for one key never blocks a cached answer
# for another (colliding stripes only serialize unrelated fills). Fixed size
# means no pruning can drop a lock someone is holding.
_KEY_LOCK_STRIPES = 64
_key_locks = [threading.Lock() for _ in range(_KEY_LOCK_STRIPES)]


def _lock_for(key):
    return _key_locks[hash(key) % _KEY_LOCK_STRIPES]


def cached(endpoint, params, refresh=False):
    """Cache successful payloads; serialize fills per key to avoid duplicate
    CLI runs. refresh re-runs the CLI with --refresh (prices/estimates/HiveOS
    live; benchmarks keep their own TTL). A refresh that lands while another
    refresh of the same key is already running is reused — but a plain fill
    that happened to be running when the click arrived does not satisfy a
    refresh."""
    argv = build_argv(endpoint, params)
    key = (endpoint, tuple(argv))
    ttl = float(os.environ.get("MINEPICK_WEB_TTL", "60"))
    # _cache[key] = (landed_at, payload, was_refresh)

    def fresh():
        entry = _cache.get(key)
        if entry is not None and time.monotonic() - entry[0] < ttl:
            return entry[1]
        return None

    if not refresh:
        with _cache_lock:
            hit = fresh()
        if hit is not None:
            return hit
    requested_at = time.monotonic()
    with _lock_for(key):
        if not refresh:
            with _cache_lock:
                hit = fresh()
            if hit is not None:
                return hit
        else:
            with _cache_lock:
                entry = _cache.get(key)
            if entry is not None and entry[2] and entry[0] >= requested_at:
                return entry[1]   # another refresh already landed after we asked
        payload = run_cli(argv + (["--refresh"] if refresh else []))
        with _cache_lock:
            _cache.pop(key, None)
            _cache[key] = (time.monotonic(), payload, bool(refresh))
            while len(_cache) > 128:
                del _cache[next(iter(_cache))]
        return payload


class CliRunnerError(RuntimeError):
    """An upstream CLI failure with a JSON-safe HTTP response."""

    def __init__(self, payload, status=502):
        self.payload = payload
        self.status = status
        super().__init__(str(payload))


class CliError(CliRunnerError):
    pass


class QuotaError(CliRunnerError):
    def __init__(self, payload, status=429):
        super().__init__(payload, status)


class CliTimeoutError(CliRunnerError, TimeoutError):
    def __init__(self, payload=None, status=504):
        super().__init__(payload if payload is not None else {"error": "cli_timeout"}, status)


def build_argv(endpoint, params):
    """Translate explicit query overrides; leave config defaults to the CLI."""
    allowed = {
        "summary": {"cost", "farm", "rig", "offline", "no_live_stats"},
        "hive": {"cost", "farm", "rig", "offline", "no_live_stats"},
        "inventory": set(),
        "rankings/device": {"kind", "device", "cost"},
        "rankings/coin": {"coin", "cost"},
    }
    if endpoint not in allowed:
        raise ValueError(f"Unknown endpoint: {endpoint}")
    params = {key: value for key, value in params.items()
              if key in allowed[endpoint] and value not in ("", None)}
    if endpoint == "summary":
        argv = ["--hive", "--summary", "--format", "json"]
    elif endpoint == "hive":
        argv = ["--hive", "--format", "json"]
    elif endpoint == "inventory":
        argv = ["--hive", "--inventory-only", "--format", "json"]
    elif endpoint == "rankings/device":
        kind = str(params.get("kind", "gpu"))
        if kind not in ("gpu", "cpu", "asic", "fpga", "depin"):
            raise ValueError(f"Invalid kind: {kind}")
        argv = ["--kind", kind, "--device", str(params["device"])]
    elif endpoint == "rankings/coin":
        argv = ["--coin", str(params["coin"])]
    else:
        raise ValueError(f"Unknown endpoint: {endpoint}")
    for key in ("cost", "farm", "rig"):
        if key in params:
            if key == "cost":
                float(params[key])
            argv.extend([f"--{key}", str(params[key])])
    for key in ("offline", "no_live_stats"):
        if str(params.get(key, "")).lower() in ("1", "true", "yes"):
            argv.append("--" + key.replace("_", "-"))
    return argv


def run_cli(argv, timeout=None):
    if timeout is None:
        timeout = float(os.environ.get("MINEPICK_WEB_TIMEOUT", "240"))
    cli = Path(os.environ.get("MINEPICK_CLI", REPO_DIR / "minepick.py")).resolve()
    try:
        result = subprocess.run(
            [sys.executable, str(cli), *argv], cwd=REPO_DIR,
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise CliTimeoutError() from exc
    try:
        payload = json.loads(result.stdout)
    except ValueError:
        if result.returncode == 2:
            raise CliError({"error": "cli_failed", "detail": result.stderr[-2000:][:300]}, status=400)
        raise CliError({"error": "cli_failed", "detail": result.stderr[-2000:]})
    if result.returncode == 2:
        if isinstance(payload, dict) and "error" in payload:
            raise QuotaError(payload)
        raise CliError({"error": "cli_failed", "detail": result.stderr[-2000:][:300]}, status=400)
    if result.returncode != 0 or (isinstance(payload, dict) and "error" in payload):
        raise CliError(payload)
    return payload
