"""minepick web UI — FastAPI backend wrapping the minepick CLI."""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import config_store
import mine_runner

REPO_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"

app = FastAPI(title="minepick web")


@app.get("/api/health")
def health() -> dict[str, bool | str | None]:
    """Report CLI file availability and the running Python version."""
    minepick_cli = Path(os.environ.get("MINEPICK_CLI", REPO_DIR / "minepick.py"))
    return {
        "ok": bool(minepick_cli.is_file()),
        "minepick": str(minepick_cli),
        "python": sys.version.split()[0],
        "config_file": config_store.discover_env_file() or None,
    }


class Change(BaseModel):
    key: str
    value: str | None = None
    clear: bool = False
    keep: bool = False


class ConfigChanges(BaseModel):
    changes: list[Change]


@app.get("/api/config")
def get_config() -> dict:
    payload = config_store.config_payload(config_store.discover_env_file())
    payload["file"] = payload["file"] or None
    return payload


@app.put("/api/config")
def put_config(body: ConfigChanges) -> dict:
    path = config_store.discover_env_file() or REPO_DIR / ".minepick.env"
    try:
        config_store.apply_changes(path, [change.model_dump() for change in body.changes])
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return config_store.config_payload(path)


def probe(url, headers, timeout=15):
    """Return HTTP status and decoded JSON without exposing response error text."""
    request = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            try:
                body = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                body = None
            return response.status, body
    except urllib.error.HTTPError as exc:
        code = exc.code
        exc.close()
        return code, None


@app.post("/api/config/test")
def test_connections() -> dict:
    config = config_store.read_config(config_store.discover_env_file())
    hashrate_key = config.get("HASHRATE_NO_API_KEY", "")
    hiveos_key = config.get("HIVEOS_API_KEY", "")
    services = (
        ("hashrate_no", hashrate_key,
         "https://hashrate.no/api/v2/coins?" + urllib.parse.urlencode({"apiKey": hashrate_key}), {}),
        ("hiveos", hiveos_key, "https://api2.hiveos.farm/api/v2/farms",
         {"Authorization": f"Bearer {hiveos_key}"}),
    )
    # Redact before truncation so a boundary cannot expose a partial key.
    secrets = set()
    for key in (hashrate_key, hiveos_key):
        if key:
            secrets.update((key, urllib.parse.quote(key, safe=""), urllib.parse.quote_plus(key)))
    results = {}
    for service, key, url, headers in services:
        if not key:
            results[service] = {"ok": False, "detail": "not configured"}
            continue
        try:
            code, body = probe(url, headers)
            ok = code == 200 and not (isinstance(body, dict) and "title" in body and "detail" in body)
            detail = f"HTTP {code}"
        except Exception as exc:
            ok = False
            detail = f"{type(exc).__name__}: {exc}"
            for secret in sorted(secrets, key=len, reverse=True):
                detail = detail.replace(secret, "[redacted]")
            detail = detail[:200]
        results[service] = {"ok": ok, "detail": detail}
    return results


@app.get("/api/summary")
@app.get("/api/hive")
@app.get("/api/inventory")
@app.get("/api/rankings/device")
@app.get("/api/rankings/coin")
def get_data(request: Request):
    """Pass query overrides through to the CLI and preserve upstream errors."""
    endpoint = request.url.path.removeprefix("/api/")
    params = dict(request.query_params)
    refresh = params.pop("refresh", None) == "1"
    required = {"rankings/device": "device", "rankings/coin": "coin"}.get(endpoint)
    if required and not params.get(required):
        raise HTTPException(status_code=400, detail=f"{required} is required")
    try:
        return mine_runner.cached(endpoint, params, refresh=refresh)
    except mine_runner.CliRunnerError as exc:
        return JSONResponse(status_code=exc.status, content=exc.payload)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# Keep the root mount last so API routes take precedence.
app.mount("/", StaticFiles(directory=str(STATIC_DIR), html=True), name="static")
