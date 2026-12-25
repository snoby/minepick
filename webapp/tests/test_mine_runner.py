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


@pytest.mark.parametrize("endpoint,expected", [
    ("summary", ["--hive", "--summary", "--format", "json", "--cost", "0.1", "--farm", "123", "--rig", "test", "--offline", "--no-live-stats"]),
    ("hive", ["--hive", "--format", "json", "--cost", "0.1", "--farm", "123", "--rig", "test", "--offline", "--no-live-stats"]),
    ("inventory", ["--hive", "--inventory-only", "--format", "json"]),
    ("rankings/device", ["--kind", "cpu", "--device", "chip", "--cost", "0.1"]),
    ("rankings/coin", ["--coin", "BTC", "--cost", "0.1"]),
])
def test_endpoint_allowlists(fake_cli, endpoint, expected):
    import mine_runner
    params = {"kind": "cpu", "device": "chip", "coin": "BTC", "cost": "0.1",
              "farm": "123", "rig": "test", "offline": "true", "no_live_stats": "yes",
              "unknown": "ignored"}
    assert mine_runner.build_argv(endpoint, params) == expected
    mine_runner.run_cli(mine_runner.build_argv(endpoint, params))
    assert json.loads(fake_cli.with_suffix(".argv").read_text()) == expected


def test_inventory_ignores_invalid_overrides():
    import mine_runner
    assert mine_runner.build_argv("inventory", {"cost": "bad", "kind": "bad"}) == [
        "--hive", "--inventory-only", "--format", "json"]


@pytest.mark.parametrize("kind", ["GPU", "invalid", "cpu --offline"])
def test_invalid_kind(kind):
    import mine_runner
    with pytest.raises(ValueError):
        mine_runner.build_argv("rankings/device", {"kind": kind, "device": "chip"})


@pytest.mark.parametrize("kind", ["gpu", "cpu", "asic", "fpga", "depin"])
def test_valid_kind(kind):
    import mine_runner
    assert mine_runner.build_argv("rankings/device", {"kind": kind, "device": "chip"}) == [
        "--kind", kind, "--device", "chip"]


@pytest.mark.parametrize("endpoint,params", [
    ("summary", {}), ("hive", {}), ("rankings/device", {"device": "chip"}),
    ("rankings/coin", {"coin": "BTC"}),
])
def test_invalid_cost_for_endpoint(endpoint, params):
    import mine_runner
    with pytest.raises(ValueError):
        mine_runner.build_argv(endpoint, {**params, "cost": "invalid"})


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


@pytest.mark.parametrize("stdout", ["", "not json", "[]", '{"ok": true}'])
@pytest.mark.parametrize("padding", [0, 2100])
def test_exit_two_usage_error(fake_cli, stdout, padding):
    import mine_runner
    stderr = "usage: minepick [options]\n" + "x" * padding + " invalid argument\n"
    fake_cli.write_text(
        f"import sys\nsys.stdout.write({stdout!r})\nsys.stderr.write({stderr!r})\nsys.exit(2)\n")
    with pytest.raises(mine_runner.CliError) as caught:
        mine_runner.run_cli([])
    assert caught.value.status == 400
    assert caught.value.payload == {"error": "cli_failed", "detail": stderr[-2000:][:300]}


def test_exit_two_hashrate_quota(fake_cli):
    import mine_runner
    fake_cli.write_text('import sys\nprint(\'{"error":"hashrate_no_api"}\')\nsys.exit(2)\n')
    with pytest.raises(mine_runner.QuotaError) as caught:
        mine_runner.run_cli([])
    assert caught.value.status == 429
    assert caught.value.payload == {"error": "hashrate_no_api"}


@pytest.mark.parametrize("explicit", [True, False])
def test_cli_timeout(fake_cli, monkeypatch, explicit):
    import mine_runner
    monkeypatch.setenv("FAKE_MODE", "sleep")
    monkeypatch.setenv("MINEPICK_WEB_TIMEOUT", "0.1")
    with pytest.raises(mine_runner.CliTimeoutError) as caught:
        mine_runner.run_cli([], timeout=0.1 if explicit else None)
    assert isinstance(caught.value, TimeoutError)
    assert isinstance(caught.value, mine_runner.CliRunnerError)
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


def test_refresh_passes_cli_refresh_flag(fake_cli, clean_cache):
    """refresh=1 must reach the CLI as --refresh so it also bypasses the CLI's
    own disk cache; a plain cached hit must not carry the flag."""
    import mine_runner
    mine_runner.cached("summary", {"farm": "123"})
    assert json.loads(fake_cli.with_suffix(".argv").read_text()) == [
        "--hive", "--summary", "--format", "json", "--farm", "123"]
    mine_runner.cached("summary", {"farm": "123"}, refresh=True)
    assert "--refresh" in json.loads(fake_cli.with_suffix(".argv").read_text())
    assert len(mine_runner._cache) == 1, "refresh must replace the same key"


def test_cache_hit_not_blocked_by_other_key_fill(clean_cache, monkeypatch):
    """A cached answer for one endpoint must return while another endpoint's
    CLI subprocess is still running (per-key locks, no global stall)."""
    import threading
    import mine_runner
    started = threading.Event()
    release = threading.Event()

    def run_cli(argv):
        if "slow" in argv:
            started.set()
            release.wait(5)
        return {"ok": True, "argv": argv}

    monkeypatch.setattr(mine_runner, "run_cli", run_cli)
    mine_runner.cached("hive", {"farm": "fast"})          # warm one key
    slow = threading.Thread(target=mine_runner.cached, args=("summary", {"farm": "slow"}))
    slow.start()
    assert started.wait(3), "slow fill never started"
    # the warmed key must be served immediately while 'slow' is in flight
    assert mine_runner.cached("hive", {"farm": "fast"}) == {"ok": True, "argv": [
        "--hive", "--format", "json", "--farm", "fast"]}
    assert slow.is_alive(), "cached hit waited for the other key's CLI run"
    release.set()
    slow.join(3)


def test_refresh_not_satisfied_by_running_plain_fill(clean_cache, monkeypatch):
    """A Refresh clicked while a plain fill of the same key is still running
    must run `--refresh`: the plain payload cannot stand in for it."""
    import threading
    import mine_runner
    started, release = threading.Event(), threading.Event()
    calls = []

    def run_cli(argv):
        calls.append(list(argv))
        if "--refresh" not in argv:
            started.set()
            release.wait(5)
        return {"refresh": "--refresh" in argv, "n": len(calls)}

    monkeypatch.setattr(mine_runner, "run_cli", run_cli)
    slow = threading.Thread(target=mine_runner.cached, args=("hive", {"farm": "x"}))
    slow.start()
    assert started.wait(3), "plain fill never started"
    out = {}
    click = threading.Thread(
        target=lambda: out.setdefault("r", mine_runner.cached("hive", {"farm": "x"}, refresh=True)))
    click.start()
    release.set()
    slow.join(5)
    click.join(5)
    assert out["r"]["refresh"] is True, "refresh click was answered by the plain fill"
    assert sum(1 for c in calls if "--refresh" in c) == 1
    assert len(calls) == 2


def test_fills_on_different_stripes_run_concurrently(clean_cache, monkeypatch):
    """Fills of two keys that land on different stripes overlap (a single
    global fill lock would deadlock the barrier)."""
    import threading
    import mine_runner
    # pick two (endpoint, params) pairs whose keys land on different stripes
    pairs = [("hive", {"farm": f"f{i}"}) for i in range(40)]
    keys = [(e, tuple(mine_runner.build_argv(e, p))) for e, p in pairs]
    a, b = None, None
    for i in range(len(keys)):
        for j in range(i + 1, len(keys)):
            if mine_runner._lock_for(keys[i]) is not mine_runner._lock_for(keys[j]):
                a, b = pairs[i], pairs[j]
                break
        if a:
            break
    assert a and b, "no two stripes found"
    barrier = threading.Barrier(2, timeout=5)
    problems = []

    def run_cli(argv):
        try:
            barrier.wait()      # passes only if both fills are in flight at once
        except threading.BrokenBarrierError as exc:
            problems.append(str(exc))
        return {"argv": argv}

    monkeypatch.setattr(mine_runner, "run_cli", run_cli)
    t1 = threading.Thread(target=mine_runner.cached, args=a)
    t2 = threading.Thread(target=mine_runner.cached, args=b)
    t1.start()
    t2.start()
    t1.join(8)
    t2.join(8)
    assert problems == [], "fills on different stripes were serialized"
    assert not t1.is_alive() and not t2.is_alive()
    assert len(mine_runner._cache) == 2


@pytest.mark.parametrize("endpoint,params,ignored", [
    ("summary", {}, {"coin": "BTC", "kind": "bad", "device": "x"}),
    ("hive", {}, {"coin": "BTC", "unknown": "x"}),
    ("inventory", {}, {"cost": "invalid", "farm": "123", "offline": "1"}),
    ("rankings/device", {"device": "chip"}, {"farm": "123", "coin": "BTC", "offline": "1"}),
    ("rankings/coin", {"coin": "BTC"}, {"device": "x", "kind": "bad", "no_live_stats": "1"}),
])
def test_cache_ignores_unsupported_params(fake_cli, clean_cache, endpoint, params, ignored):
    import mine_runner
    mine_runner.cached(endpoint, params)
    mine_runner.cached(endpoint, {**params, **ignored})
    assert fake_cli.with_suffix(".runs").read_text().splitlines() == ["run"]
    assert len(mine_runner._cache) == 1


def test_cache_normalizes_equivalent_argv(fake_cli, clean_cache):
    import mine_runner
    mine_runner.cached("rankings/device", {"device": "chip"})
    mine_runner.cached("rankings/device", {"device": "chip", "kind": "gpu", "cost": ""})
    assert fake_cli.with_suffix(".runs").read_text().splitlines() == ["run"]


def test_cache_evicts_oldest(clean_cache, monkeypatch):
    import mine_runner
    calls = []
    def run_cli(argv):
        calls.append(argv)
        return {"ok": True}
    monkeypatch.setattr(mine_runner, "run_cli", run_cli)
    for farm in range(129):
        mine_runner.cached("summary", {"farm": str(farm)})
    assert len(mine_runner._cache) == 128
    mine_runner.cached("summary", {"farm": "1"})
    assert len(calls) == 129
    mine_runner.cached("summary", {"farm": "0"})
    assert len(calls) == 130
    assert len(mine_runner._cache) == 128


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
