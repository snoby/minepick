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


def cached(endpoint, params, refresh=False):
    """Cache successful payloads; serialize fills to avoid duplicate CLI runs."""
    key = (endpoint, tuple(sorted(params.items())))
    ttl = float(os.environ.get("MINEPICK_WEB_TTL", "60"))
    with _cache_lock:
        entry = _cache.get(key)
        if not refresh and entry is not None and time.monotonic() - entry[0] < ttl:
            return entry[1]
        payload = run_cli(build_argv(endpoint, params))
        _cache[key] = (time.monotonic(), payload)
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


class CliTimeoutError(CliRunnerError):
    def __init__(self, payload=None, status=504):
        super().__init__(payload if payload is not None else {"error": "cli_timeout"}, status)


def build_argv(endpoint, params):
    """Translate explicit query overrides; leave config defaults to the CLI."""
    params = {key: value for key, value in params.items() if value not in ("", None)}
    if endpoint == "summary":
        argv = ["--hive", "--summary", "--format", "json"]
    elif endpoint == "hive":
        argv = ["--hive", "--format", "json"]
    elif endpoint == "inventory":
        argv = ["--hive", "--inventory-only", "--format", "json"]
    elif endpoint == "rankings/device":
        argv = ["--kind", str(params.get("kind", "gpu")), "--device", str(params["device"])]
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
        payload = {"error": "cli_failed", "detail": result.stderr[-2000:]}
        if result.returncode == 2:
            raise QuotaError(payload)
        raise CliError(payload)
    if result.returncode == 2:
        raise QuotaError(payload)
    if result.returncode != 0 or (isinstance(payload, dict) and "error" in payload):
        raise CliError(payload)
    return payload
