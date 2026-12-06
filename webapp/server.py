"""minepick web UI — FastAPI backend wrapping the minepick CLI."""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from http import HTTPStatus
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

import config_store
import mine_runner

REPO_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = Path(__file__).resolve().parent / "static"
_NON_JSON = object()
HIVEOS_URL = "https://api2.hiveos.farm/api/v2"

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
    request = urllib.request.Request(
        url, headers={"User-Agent": "minepick-web/1.0", **headers}, method="GET"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            try:
                body = json.loads(raw)
            except (ValueError, UnicodeDecodeError):
                body = _NON_JSON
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
         f"https://hashrate.no/api/v2/coins?{urllib.parse.urlencode({'apiKey': hashrate_key})}", {}),
        ("hiveos", hiveos_key, f"{HIVEOS_URL}/farms",
         {"Authorization": f"Bearer {hiveos_key}"}),
    )
    results = {}
    for service, key, url, headers in services:
        if not key:
            results[service] = {"ok": False, "detail": "not configured"}
            continue
        try:
            code, body = probe(url, headers)
            if service == "hiveos" and code == 403 and config.get("FARMS", ""):
                fid = config["FARMS"].split(",", 1)[0]
                try:
                    farm_code, farm_body = probe(f"{url}/{fid}/workers", headers)
                    farm_error = (isinstance(farm_body, dict)
                                  and "title" in farm_body and "detail" in farm_body)
                    ok = farm_code == 200 and farm_body is not _NON_JSON and not farm_error
                except Exception:
                    ok = False
                detail = (f"farm-scoped key: /farms 403, farm {fid} accessible" if ok
                          else "HTTP 403 Forbidden (farm-scoped probe also failed)")
                results[service] = {"ok": ok, "detail": detail}
                continue
            api_error = isinstance(body, dict) and "title" in body and "detail" in body
            ok = code == 200 and body is not _NON_JSON and not api_error
            if code != 200:
                try:
                    reason = HTTPStatus(code).phrase
                except ValueError:
                    reason = "Unknown Status"
                detail = f"HTTP {code} {reason}"
            elif body is _NON_JSON:
                detail = "HTTP 200 non-JSON response"
            elif api_error:
                detail = "HTTP 200 API error response"
            else:
                detail = "HTTP 200"
        except Exception as exc:
            ok = False
            # Exception messages can contain arbitrary encodings of credentials.
            detail = type(exc).__name__
        results[service] = {"ok": ok, "detail": detail}
    return results


@app.get("/api/farms")
def list_farms() -> dict:
    """Farm choices for filter dropdowns: HiveOS farms, else configured FARMS names."""
    config = config_store.read_config(config_store.discover_env_file())
    configured = [name.strip() for name in config.get("FARMS", "").split(",") if name.strip()]
    key = config.get("HIVEOS_API_KEY", "")
    if key:
        code, body = probe(f"{HIVEOS_URL}/farms", {"Authorization": f"Bearer {key}"})
        farms = farm_choices(body)
        if code == 200 and body is not _NON_JSON and farms:
            return {"source": "hiveos", "farms": farms, "configured": configured}
    return {"source": "config",
            "farms": [{"id": None, "name": name} for name in configured],
            "configured": configured}


def farm_choices(body) -> list[dict]:
    """Extract {id, name} pairs from a HiveOS /farms payload; [] when unusable."""
    if isinstance(body, dict):
        body = body.get("data") or body.get("results") or []
    if not isinstance(body, list):
        return []
    choices = []
    for item in body:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        farm_id = item.get("id")
        if farm_id is None and not name:
            continue
        choices.append({"id": farm_id, "name": name or str(farm_id)})
    choices.sort(key=lambda choice: choice["name"].lower())
    return choices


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
