"""Runner tests execute only a temporary fake CLI, never the real CLI."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture
def fake_cli(tmp_path, monkeypatch):
    script = tmp_path / "fake_minepick.py"
    script.write_text('''import json, os, sys, time
from pathlib import Path
base = Path(__file__)
with base.with_suffix(".runs").open("a") as f:
    f.write("run\\n")
base.with_suffix(".argv").write_text(json.dumps(sys.argv[1:]))
base.with_suffix(".cwd").write_text(os.getcwd())
mode = os.environ.get("FAKE_MODE", "ok")
if mode == "sleep":
    time.sleep(5)
if mode == "plain":
    print("not json")
    print("x" * 3000 + "failure tail", file=sys.stderr)
    sys.exit(3)
if mode in ("error", "quota"):
    print(json.dumps({"error": "quota" if mode == "quota" else "boom"}))
    sys.exit(2 if mode == "quota" else 0)
print(json.dumps({"mode": "summary" if "--summary" in sys.argv else "other"}))
''')
    monkeypatch.setenv("MINEPICK_CLI", str(script))
    monkeypatch.delenv("FAKE_MODE", raising=False)
    return script


@pytest.mark.parametrize("endpoint,params,expected", [
    ("summary", {}, ["--hive", "--summary", "--format", "json"]),
    ("hive", {}, ["--hive", "--format", "json"]),
    ("inventory", {}, ["--hive", "--inventory-only", "--format", "json"]),
    ("rankings/device", {"kind": "cpu", "device": "test chip"}, ["--kind", "cpu", "--device", "test chip"]),
    ("rankings/device", {"device": "5090"}, ["--kind", "gpu", "--device", "5090"]),
    ("rankings/coin", {"coin": "BTC"}, ["--coin", "BTC"]),
    ("summary", {"cost": "0.1", "farm": "123", "rig": "a.*", "offline": "1", "no_live_stats": "1"},
     ["--hive", "--summary", "--format", "json", "--cost", "0.1", "--farm", "123", "--rig", "a.*", "--offline", "--no-live-stats"]),
    ("hive", {"cost": "", "farm": "", "rig": "", "offline": "", "no_live_stats": ""}, ["--hive", "--format", "json"]),
    ("hive", {"offline": "0", "no_live_stats": "false"}, ["--hive", "--format", "json"]),
])
def test_exact_argv(fake_cli, endpoint, params, expected):
    import mine_runner
    argv = mine_runner.build_argv(endpoint, params)
    assert argv == expected
    mine_runner.run_cli(argv)
    assert json.loads(fake_cli.with_suffix(".argv").read_text()) == expected


def test_invalid_cost():
    import mine_runner
    with pytest.raises(ValueError):
        mine_runner.build_argv("summary", {"cost": "not-a-number"})


@pytest.mark.parametrize("mode,error_type,status,payload", [
    ("error", "CliError", 502, {"error": "boom"}),
    ("quota", "QuotaError", 429, {"error": "quota"}),
    ("plain", "CliError", 502, None),
])
def test_cli_errors(fake_cli, monkeypatch, mode, error_type, status, payload):
    import mine_runner
    monkeypatch.setenv("FAKE_MODE", mode)
    with pytest.raises(getattr(mine_runner, error_type)) as caught:
        mine_runner.run_cli([])
    assert isinstance(caught.value, mine_runner.CliRunnerError)
    assert caught.value.status == status
    if payload is not None:
        assert caught.value.payload == payload
    else:
        assert caught.value.payload["error"] == "cli_failed"
        assert caught.value.payload["detail"].endswith("failure tail\n")
        assert len(caught.value.payload["detail"]) <= 2000


@pytest.mark.parametrize("explicit", [True, False])
def test_cli_timeout(fake_cli, monkeypatch, explicit):
    import mine_runner
    monkeypatch.setenv("FAKE_MODE", "sleep")
    monkeypatch.setenv("MINEPICK_WEB_TIMEOUT", "0.1")
    with pytest.raises(mine_runner.CliTimeoutError) as caught:
        mine_runner.run_cli([], timeout=0.1 if explicit else None)
    assert caught.value.status == 504
    assert caught.value.payload["error"] == "cli_timeout"


@pytest.fixture
def clean_cache(monkeypatch):
    import mine_runner
    monkeypatch.setattr(mine_runner, "_cache", {}, raising=False)
    monkeypatch.setenv("MINEPICK_WEB_TTL", "60")


def test_cache_refresh_and_key(fake_cli, clean_cache):
    import mine_runner
    assert mine_runner.cached("summary", {"farm": "123", "cost": "0.1"}) == {"mode": "summary"}
    mine_runner.cached("summary", {"cost": "0.1", "farm": "123"})
    assert fake_cli.with_suffix(".runs").read_text().splitlines() == ["run"]
    mine_runner.cached("summary", {"farm": "123", "cost": "0.1"}, refresh=True)
    assert len(fake_cli.with_suffix(".runs").read_text().splitlines()) == 2
    mine_runner.cached("summary", {"farm": "456"})
    mine_runner.cached("hive", {"farm": "456"})
    assert len(fake_cli.with_suffix(".runs").read_text().splitlines()) == 4


def test_cache_expiry(fake_cli, clean_cache, monkeypatch):
    import mine_runner
    clock = [100.0]
    monkeypatch.setattr(mine_runner.time, "monotonic", lambda: clock[0])
    mine_runner.cached("summary", {})
    clock[0] += 59
    mine_runner.cached("summary", {})
    assert len(fake_cli.with_suffix(".runs").read_text().splitlines()) == 1
    clock[0] += 2
    mine_runner.cached("summary", {})
    assert len(fake_cli.with_suffix(".runs").read_text().splitlines()) == 2
    monkeypatch.setenv("MINEPICK_WEB_TTL", "0")
    mine_runner.cached("summary", {})
    assert len(fake_cli.with_suffix(".runs").read_text().splitlines()) == 3


def test_cache_concurrent_calls(fake_cli, clean_cache):
    from concurrent.futures import ThreadPoolExecutor
    import mine_runner
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda _: mine_runner.cached("summary", {}), range(4)))
    assert results == [{"mode": "summary"}] * 4
    assert len(fake_cli.with_suffix(".runs").read_text().splitlines()) == 1


def test_cache_does_not_store_errors(fake_cli, clean_cache, monkeypatch):
    import mine_runner
    monkeypatch.setenv("FAKE_MODE", "error")
    with pytest.raises(mine_runner.CliError):
        mine_runner.cached("summary", {})
    monkeypatch.setenv("FAKE_MODE", "ok")
    assert mine_runner.cached("summary", {}) == {"mode": "summary"}
    assert len(fake_cli.with_suffix(".runs").read_text().splitlines()) == 2


def test_run_cli_happy_path(fake_cli):
    import mine_runner
    assert mine_runner.run_cli(["--hive", "--summary", "--format", "json"]) == {"mode": "summary"}
    assert fake_cli.with_suffix(".cwd").read_text() == str(mine_runner.REPO_DIR)
