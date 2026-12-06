import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

WEBAPP_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(WEBAPP_DIR))

import config_store
import server
from server import app

client = TestClient(app)


@pytest.fixture(autouse=True)
def isolated_config(tmp_path, monkeypatch):
    """Never discover or read a developer's real credentials in API tests."""
    env = tmp_path / "test.env"
    env.touch()
    monkeypatch.setenv("MINEPICK_ENV", str(env))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(config_store, "REPO_DIR", tmp_path)
    monkeypatch.setattr(server, "REPO_DIR", tmp_path)
    monkeypatch.chdir(tmp_path)
    return env


def config_keys(payload):
    return {entry["key"]: entry for entry in payload["keys"]}


@pytest.fixture
def runner(monkeypatch):
    import mine_runner
    monkeypatch.setattr(mine_runner, "_cache", {})
    return mine_runner


@pytest.mark.parametrize("path,expected", [
    ("/api/summary?cost=0.1&farm=123", ["--hive", "--summary", "--format", "json", "--cost", "0.1", "--farm", "123"]),
    ("/api/hive", ["--hive", "--format", "json"]),
    ("/api/inventory", ["--hive", "--inventory-only", "--format", "json"]),
    ("/api/rankings/device?device=5090&kind=gpu", ["--kind", "gpu", "--device", "5090"]),
    ("/api/rankings/coin?coin=BTC", ["--coin", "BTC"]),
])
def test_data_endpoints(runner, monkeypatch, path, expected):
    calls = []
    def run_cli(argv):
        calls.append(argv)
        return {"mode": "summary", "rigs": []}
    monkeypatch.setattr(runner, "run_cli", run_cli)
    response = client.get(path)
    assert response.status_code == 200
    assert response.json() == {"mode": "summary", "rigs": []}
    assert calls == [expected]


@pytest.mark.parametrize("path", [
    "/api/rankings/device", "/api/rankings/device?device=",
    "/api/rankings/coin", "/api/rankings/coin?coin=",
    "/api/summary?cost=oops",
])
def test_invalid_data_params(runner, monkeypatch, path):
    def unexpected_cli(argv):
        pytest.fail("Invalid requests must not run the CLI")
    monkeypatch.setattr(runner, "run_cli", unexpected_cli)
    assert client.get(path).status_code == 400


@pytest.mark.parametrize("error_type,status,payload", [
    ("CliError", 502, {"error": "boom", "detail": "failed"}),
    ("QuotaError", 429, {"error": "quota"}),
    ("CliTimeoutError", 504, {"error": "cli_timeout"}),
])
def test_data_error_mapping(runner, monkeypatch, error_type, status, payload):
    def run_cli(argv):
        raise getattr(runner, error_type)(payload)
    monkeypatch.setattr(runner, "run_cli", run_cli)
    response = client.get("/api/summary")
    assert response.status_code == status
    assert response.json() == payload


def test_data_refresh_is_not_a_cache_parameter(runner, monkeypatch):
    calls = []
    def cached(endpoint, params, refresh=False):
        calls.append((endpoint, params, refresh))
        return {"ok": True}
    monkeypatch.setattr(runner, "cached", cached)
    assert client.get("/api/summary?cost=&refresh=1").status_code == 200
    assert client.get("/api/summary?refresh=0").status_code == 200
    assert calls == [("summary", {"cost": ""}, True), ("summary", {}, False)]


def test_config_round_trip(isolated_config):
    response = client.put("/api/config", json={"changes": [
        {"key": "POWER_COST", "value": "0.1"},
        {"key": "FARMS", "value": "123"},
    ]})
    assert response.status_code == 200
    assert response.json()["file"] == str(isolated_config)
    assert config_keys(response.json())["POWER_COST"]["value"] == "0.1"
    response = client.put("/api/config", json={"changes": [
        {"key": "POWER_COST", "value": "0.2"},
        {"key": "FARMS", "keep": True, "clear": True},
    ]})
    assert response.status_code == 200
    assert config_keys(response.json())["FARMS"]["value"] == "123"
    assert config_store.read_config(isolated_config)["POWER_COST"] == "0.2"
    response = client.put("/api/config", json={"changes": [
        {"key": "FARMS", "clear": True},
    ]})
    assert response.status_code == 200
    assert "FARMS" not in config_store.read_config(isolated_config)
    assert client.get("/api/config").json() == response.json()
    assert not config_keys(response.json())["FARMS"]["exists"]



def test_health_ok(tmp_path, monkeypatch):
    cli = tmp_path / "minepick.py"
    cli.touch()
    monkeypatch.setenv("MINEPICK_CLI", str(cli))

    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["minepick"] == str(cli)
    assert body["python"] == sys.version.split()[0]


def test_health_missing_cli(tmp_path, monkeypatch):
    cli = tmp_path / "nonexistent.py"
    monkeypatch.setenv("MINEPICK_CLI", str(cli))

    response = client.get("/api/health")
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    assert body["minepick"] == str(cli)


def test_index():
    response = client.get("/")
    assert response.status_code == 200
    assert "minepick" in response.text.lower()


@pytest.mark.parametrize("change,detail", [
    ({"key": "UNKNOWN", "value": "x"}, "Unknown config key: UNKNOWN"),
    ({"key": "POWER_COST", "value": "abc"}, "POWER_COST must be a number in (0, 1]"),
    ({"key": "COINS"}, "Missing value for COINS"),
])
def test_config_validation(change, detail, isolated_config):
    response = client.put("/api/config", json={"changes": [change]})
    assert response.status_code == 400
    assert response.json()["detail"] == detail
    assert isolated_config.read_text() == ""


def test_missing_config_and_first_write(isolated_config):
    isolated_config.unlink()
    response = client.get("/api/config")
    assert response.status_code == 200
    body = response.json()
    assert body["file"] is None
    assert len(body["keys"]) == 11
    assert all(not entry["exists"] and entry["value"] == "" for entry in body["keys"])
    assert client.get("/api/health").json()["config_file"] is None
    response = client.put("/api/config", json={"changes": [
        {"key": "POWER_COST", "value": "0.15"},
    ]})
    assert response.status_code == 200
    target = isolated_config.parent / ".minepick.env"
    assert response.json()["file"] == str(target)
    assert target.stat().st_mode & 0o777 == 0o600
    assert config_store.read_config(target) == {"POWER_COST": "0.15"}
    assert client.get("/api/config").json() == response.json()


@pytest.mark.parametrize("short", ["x", "abc", "abcd"])
def test_secret_masking(isolated_config, short):
    secret = "long-private-hashrate-key-9876"
    isolated_config.write_text(f"HASHRATE_NO_API_KEY={secret}\nHIVEOS_API_KEY={short}\n")
    response = client.get("/api/config")
    assert response.status_code == 200
    keys = config_keys(response.json())
    assert keys["HASHRATE_NO_API_KEY"]["value"] == "••••9876"
    assert keys["HIVEOS_API_KEY"]["value"] == "••••"
    assert secret not in response.text
    response = client.put("/api/config", json={"changes": []})
    assert config_keys(response.json())["HIVEOS_API_KEY"]["value"] == "••••"


def test_health_config_file(isolated_config):
    assert client.get("/api/health").json()["config_file"] == str(isolated_config)


def test_connections_unconfigured(isolated_config, monkeypatch):
    def unexpected_probe(*args, **kwargs):
        pytest.fail("Unconfigured services must not be probed")
    monkeypatch.setattr(server, "probe", unexpected_probe)
    response = client.post("/api/config/test")
    assert response.status_code == 200
    assert response.json() == {
        "hashrate_no": {"ok": False, "detail": "not configured"},
        "hiveos": {"ok": False, "detail": "not configured"},
    }


@pytest.mark.parametrize("code,body,ok,detail", [
    (200, [], True, "HTTP 200"),
    (200, {"title": "error", "detail": "bad"}, False, "HTTP 200 API error response"),
    (200, {"title": "not an error"}, True, "HTTP 200"),
    (401, {}, False, "HTTP 401 Unauthorized"),
    (403, {"detail": "private upstream text"}, False, "HTTP 403 Forbidden"),
])
def test_connections_status_mapping(isolated_config, monkeypatch, code, body, ok, detail):
    hashrate_key, hive_key = "hashrate-secret-token", "hive-private-token"
    isolated_config.write_text(f"HASHRATE_NO_API_KEY={hashrate_key}\nHIVEOS_API_KEY={hive_key}\n")
    calls = []
    def fake_probe(url, headers, timeout=15):
        calls.append((url, headers, timeout))
        return (200, {}) if "hashrate.no" in url else (code, body)
    monkeypatch.setattr(server, "probe", fake_probe)
    response = client.post("/api/config/test")
    assert response.status_code == 200
    assert response.json() == {
        "hashrate_no": {"ok": True, "detail": "HTTP 200"},
        "hiveos": {"ok": ok, "detail": detail},
    }
    assert calls == [
        (f"https://hashrate.no/api/v2/coins?apiKey={hashrate_key}", {}, 15),
        ("https://api2.hiveos.farm/api/v2/farms", {"Authorization": f"Bearer {hive_key}"}, 15),
    ]
    assert hashrate_key not in response.text and hive_key not in response.text


def test_connections_farm_scoped_key(isolated_config, monkeypatch):
    hive_key = "hive-private-token"
    isolated_config.write_text(f"HIVEOS_API_KEY={hive_key}\nFARMS=farmA,farmB\n")
    calls = []
    def fake_probe(url, headers, timeout=15):
        calls.append((url, headers, timeout))
        return (200, {"data": []}) if url.endswith("/farmA/workers") else (403, None)
    monkeypatch.setattr(server, "probe", fake_probe)
    response = client.post("/api/config/test")
    assert response.status_code == 200
    assert response.json()["hiveos"] == {
        "ok": True,
        "detail": "farm-scoped key: /farms 403, farm farmA accessible",
    }
    assert calls == [
        ("https://api2.hiveos.farm/api/v2/farms", {"Authorization": f"Bearer {hive_key}"}, 15),
        ("https://api2.hiveos.farm/api/v2/farms/farmA/workers", {"Authorization": f"Bearer {hive_key}"}, 15),
    ]
    assert hive_key not in response.text
    assert "farmB" not in response.text


@pytest.mark.parametrize("code,body", [
    (403, {"detail": "private upstream text"}),
    (200, {"title": "private title", "detail": "private upstream text"}),
    (200, server._NON_JSON),
    ("exception", None),
])
def test_connections_farm_scoped_probe_failed(isolated_config, monkeypatch, code, body):
    isolated_config.write_text("HIVEOS_API_KEY=hive-private-token\nFARMS=farmA,farmB\n")
    calls = []
    def fake_probe(url, headers, timeout=15):
        calls.append(url)
        if url.endswith("/workers"):
            if code == "exception":
                raise RuntimeError("hive-private-token private upstream text")
            return code, body
        return 403, None
    monkeypatch.setattr(server, "probe", fake_probe)
    response = client.post("/api/config/test")
    assert response.status_code == 200
    assert response.json()["hiveos"] == {
        "ok": False,
        "detail": "HTTP 403 Forbidden (farm-scoped probe also failed)",
    }
    assert calls == [
        "https://api2.hiveos.farm/api/v2/farms",
        "https://api2.hiveos.farm/api/v2/farms/farmA/workers",
    ]
    assert "private" not in response.text


def test_connections_exception_redacts(isolated_config, monkeypatch):
    from urllib.parse import quote, quote_plus
    secret = "private key/+?&value"
    isolated_config.write_text(f"HASHRATE_NO_API_KEY={secret}\n")
    def fake_probe(url, headers, timeout=15):
        raise RuntimeError(f"{url} {secret} {quote(secret, safe='')} {quote_plus(secret)} " + "x" * 300)
    monkeypatch.setattr(server, "probe", fake_probe)
    response = client.post("/api/config/test")
    assert response.status_code == 200
    result = response.json()["hashrate_no"]
    assert result["ok"] is False
    assert result["detail"] == "RuntimeError"
    assert len(result["detail"]) <= 200
    for value in (secret, quote(secret, safe=""), quote_plus(secret)):
        assert value not in result["detail"]


def test_connections_escaped_exception_redacts(isolated_config, monkeypatch):
    secret = r"private\key-material"
    isolated_config.write_text(f"HASHRATE_NO_API_KEY={secret}\n")
    def fake_probe(url, headers, timeout=15):
        raise KeyError(secret)
    monkeypatch.setattr(server, "probe", fake_probe)
    response = client.post("/api/config/test")
    assert response.status_code == 200
    result = response.json()["hashrate_no"]
    assert result["ok"] is False
    assert secret not in result["detail"]
    assert repr(secret) not in result["detail"]
    assert "key-material" not in result["detail"]
    assert result["detail"] == "KeyError"


@pytest.mark.parametrize("raw,ok,detail", [
    (b'<html>private upstream text</html>', False, "HTTP 200 non-JSON response"),
    (b'\xff', False, "HTTP 200 non-JSON response"),
    (b'null', True, "HTTP 200"),
    (b'{"title": "private title", "detail": "private key-material"}',
     False, "HTTP 200 API error response"),
])
def test_connections_hashrate_response_body(isolated_config, monkeypatch, raw, ok, detail):
    import io
    import urllib.request
    isolated_config.write_text("HASHRATE_NO_API_KEY=private-key-material\n")
    class Response(io.BytesIO):
        status = 200
    def fake_urlopen(request, timeout):
        assert request.full_url.startswith("https://hashrate.no/")
        return Response(raw)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    response = client.post("/api/config/test")
    assert response.status_code == 200
    assert response.json()["hashrate_no"] == {"ok": ok, "detail": detail}
    assert "private" not in response.text


def test_connections_http_error_safe_reason(isolated_config, monkeypatch):
    from email.message import Message
    import io
    import urllib.request
    from urllib.error import HTTPError
    isolated_config.write_text("HASHRATE_NO_API_KEY=private-key-material\n")
    body = io.BytesIO(b"private upstream body")
    def fake_urlopen(request, timeout):
        raise HTTPError(request.full_url, 401, "private-key-material", Message(), body)
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    response = client.post("/api/config/test")
    assert response.status_code == 200
    assert response.json()["hashrate_no"] == {"ok": False, "detail": "HTTP 401 Unauthorized"}
    assert "private" not in response.text
    assert body.closed


@pytest.mark.parametrize("headers,expected_ua", [
    ({}, "minepick-web/1.0"),
    ({"User-Agent": "custom-client/2.0"}, "custom-client/2.0"),
    ({"user-agent": "custom-client/3.0"}, "custom-client/3.0"),
])
def test_probe_sends_user_agent(monkeypatch, headers, expected_ua):
    import io
    import urllib.request
    class Response(io.BytesIO):
        status = 200
    def fake_urlopen(request, timeout):
        user_agent = request.get_header("User-agent")
        assert user_agent == expected_ua
        assert not user_agent.startswith("Python-urllib/")
        return Response(b'{}')
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    original_headers = headers.copy()
    assert server.probe("https://example.test", headers) == (200, {})
    assert headers == original_headers


def test_probe_uses_urllib(monkeypatch):
    import io
    from urllib.error import HTTPError
    import urllib.request
    calls = []
    class Response(io.BytesIO):
        status = 200
    def fake_urlopen(request, timeout):
        calls.append((request.full_url, request.get_header("Authorization"), timeout))
        return Response(b'{"farms": []}')
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    assert server.probe("https://example.test", {"Authorization": "Bearer test"}) == (200, {"farms": []})
    assert calls == [("https://example.test", "Bearer test", 15)]
    def http_error(request, timeout):
        raise HTTPError(request.full_url, 403, "Forbidden", {}, None)
    monkeypatch.setattr(urllib.request, "urlopen", http_error)
    assert server.probe("https://example.test", {})[0] == 403


def test_farms_endpoint_lists_hiveos_farms(isolated_config, monkeypatch):
    hive_key = "hive-private-token"
    isolated_config.write_text(f"HIVEOS_API_KEY={hive_key}\nFARMS=OctoOnly\n")
    calls = []
    def fake_probe(url, headers, timeout=15):
        calls.append((url, headers))
        return 200, {"data": [
            {"id": 2, "name": "GPU Datacenter"},
            {"id": 1, "name": "OctoOnly"},
            {"id": 3},  # id-only farm falls back to the id as its name
        ]}
    monkeypatch.setattr(server, "probe", fake_probe)
    response = client.get("/api/farms")
    assert response.status_code == 200
    assert response.json() == {
        "source": "hiveos",
        "farms": [{"id": 3, "name": "3"}, {"id": 2, "name": "GPU Datacenter"}, {"id": 1, "name": "OctoOnly"}],
        "configured": ["OctoOnly"],
    }
    assert calls == [(f"{server.HIVEOS_URL}/farms", {"Authorization": f"Bearer {hive_key}"})]
    assert hive_key not in response.text


def test_farms_endpoint_unconfigured(isolated_config, monkeypatch):
    def unexpected_probe(*args, **kwargs):
        pytest.fail("Without a HiveOS key the farm list must come from config")
    monkeypatch.setattr(server, "probe", unexpected_probe)
    response = client.get("/api/farms")
    assert response.status_code == 200
    assert response.json() == {"source": "config", "farms": [], "configured": []}


def test_farms_endpoint_falls_back_to_config_names(isolated_config, monkeypatch):
    isolated_config.write_text("FARMS=OctoOnly, 12345 ,GPU Datacenter\n")
    def unexpected_probe(*args, **kwargs):
        pytest.fail("Without a HiveOS key the farm list must come from config")
    monkeypatch.setattr(server, "probe", unexpected_probe)
    response = client.get("/api/farms")
    assert response.status_code == 200
    assert response.json() == {
        "source": "config",
        "farms": [{"id": None, "name": "OctoOnly"}, {"id": None, "name": "12345"},
                  {"id": None, "name": "GPU Datacenter"}],
        "configured": ["OctoOnly", "12345", "GPU Datacenter"],
    }


@pytest.mark.parametrize("code,body", [
    (403, None),  # farm-scoped key: /farms is forbidden
    (200, None),
    (200, server._NON_JSON),
    (200, {"data": "garbage"}),
    (200, []),
])
def test_farms_endpoint_falls_back_on_hiveos_failure(isolated_config, monkeypatch, code, body):
    isolated_config.write_text("HIVEOS_API_KEY=hive-private-token\nFARMS=OctoOnly\n")
    monkeypatch.setattr(server, "probe", lambda *args, **kwargs: (code, body))
    response = client.get("/api/farms")
    assert response.status_code == 200
    assert response.json() == {
        "source": "config",
        "farms": [{"id": None, "name": "OctoOnly"}],
        "configured": ["OctoOnly"],
    }


def test_farms_endpoint_skips_malformed_rows(isolated_config, monkeypatch):
    isolated_config.write_text("HIVEOS_API_KEY=hive-private-token\n")
    monkeypatch.setattr(server, "probe", lambda *args, **kwargs:
                        (200, {"data": ["junk", {"name": "  "}, {"id": 7, "name": "  Solo  "}]}))
    response = client.get("/api/farms")
    assert response.status_code == 200
    assert response.json()["source"] == "hiveos"
    assert response.json()["farms"] == [{"id": 7, "name": "Solo"}]
