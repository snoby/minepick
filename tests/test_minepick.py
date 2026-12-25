"""Unit tests for minepick.py — pure-logic tests against canned fixture data.

No network access: tests monkeypatch minepick's HTTP layer (cached_fetch) to
serve fixture files. Run with:  python3 -m pytest tests/ -v
"""
import contextlib
import hashlib
import io
import json
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import minepick as m  # noqa: E402

FIX = Path(__file__).resolve().parent / "fixtures"


def load(name):
    return json.load(open(FIX / name))


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    """Isolate tests from the real environment/env file and the real disk cache."""
    for k in m.ENV_KEYS:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("MINEPICK_ENV", "/nonexistent")
    monkeypatch.setattr(m, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(m, "_price_cache", {})
    monkeypatch.setattr(m, "_bench_cache", {})
    monkeypatch.setattr(m, "_all_coins_payload", None)
    monkeypatch.setattr(m, "_quota_body_this_run", None, raising=False)
    monkeypatch.setattr(m, "_refresh_memo", {}, raising=False)
    monkeypatch.setattr(m, "_fetch_failures", [], raising=False)
    monkeypatch.setattr(m, "_stale_notes", {}, raising=False)
    m.CACHE_TTL = 0  # never trust a developer's real disk cache in tests


@pytest.fixture
def fake_api(monkeypatch):
    """Route every hashrate.no URL to fixture data based on the path+params."""
    monkeypatch.setenv("HASHRATE_NO_API_KEY", "fake")  # hr_fetch checks it before fetching
    coins = load("coins.json")
    estimates = load("gpu_estimates.json")
    bench1 = load("benchmarks_coin1.json")
    bench2 = load("benchmarks_coin2.json")
    bench_iron = load("benchmarks_iron.json")
    calls = []

    def fake_fetch(url, headers, quiet=False):
        calls.append(url)
        # figure out which endpoint from the query string
        if "/coins" in url:
            # coin param present -> single-coin entry; otherwise full list
            parts = dict(p.split("=", 1) for p in url.split("?")[1].split("&")
                         if "=" in p)
            coin = parts.get("coin")
            if coin:
                return {coin: coins[coin]} if coin in coins else {}
            return coins
        if "/benchmarks" in url:
            parts = dict(p.split("=", 1) for p in url.split("?")[1].split("&")
                         if "=" in p)
            return {"coin1": bench1, "coin2": bench2,
                    "IRON": bench_iron}.get(parts.get("coin"), {})
        # estimates endpoint: generic (no coin param) payload only
        return estimates

    monkeypatch.setattr(m, "cached_fetch", fake_fetch)
    return calls


# ---------------------------------------------------------------- parsing

def test_parse_device_estimates_shape():
    rows = m.parse_device_estimates(load("gpu_estimates.json"))
    assert rows, "fixture should parse into rows"
    r = next(x for x in rows if x["device_id"] == "1070" and x["view"] == "profit")
    assert r["coin"] == "EPIC-ProgPow"
    assert r["device"] == "GTX 1070"
    assert r["brand"] == "NVIDIA"
    assert isinstance(r["profit_day"], float)
    assert isinstance(r["yield_day"], float)


def test_parse_skips_malformed_entries():
    payload = {"bad": {"device": {"name": "X"}},  # no profit/revenue views
               "ok": {"device": {"name": "Y"},
                      "profit": {"ticker": "PRL", "yield": 1, "revenue": 2, "profit": 3}}}
    rows = m.parse_device_estimates(payload)
    assert [r["device_id"] for r in rows] == ["ok"]


# ---------------------------------------------------------------- slugs

@pytest.mark.parametrize("name,expected", [
    ("NVIDIA GeForce RTX 4090", "4090"),
    ("CMP 170HX 8GB", "cmp170hx8gb"),
    ("RTX A2000", "a2000"),
    ("Radeon RX 7900 XTX", "7900xtx"),
    (None, ""),
])
def test_slug(name, expected):
    assert m.slug(name) == expected


def test_slug_fixes_resolve_known_hiveos_names():
    # HiveOS name -> hashrate.no slug via the built-in table
    assert m.SLUG_FIXES["cmp170hx8gb"] == "cmp170"
    assert m.SLUG_FIXES["geforcertx5090"] == "5090"


# ---------------------------------------------------------------- matching

def _table():
    rows = m.parse_device_estimates(load("gpu_estimates.json"))
    return {r["device_id"]: r for r in m.rank_device_estimates(rows)}


def test_match_device_exact():
    t = _table()
    assert m.match_device("GTX 1070", t)["device_id"] == "1070"


def test_match_device_slug_fix():
    t = _table()
    t["cmp170"] = dict(t["1070"], device_id="cmp170")
    assert m.match_device("CMP 170HX 8GB", t)["device_id"] == "cmp170"


def test_match_device_substring_fallback():
    t = _table()
    assert m.match_device("Zotac GTX 1070 Mini", t)["device_id"] == "1070"


def test_match_device_alias_env(monkeypatch):
    t = _table()
    t["weirdslug"] = dict(t["1080ti"], device_id="weirdslug")
    monkeypatch.setenv("MODEL_ALIASES", "Some Odd OEM Name=Weird Slug")
    assert m.match_device("Some Odd OEM Name", t)["device_id"] == "weirdslug"


def test_match_device_miss_returns_none():
    assert m.match_device("Totally Unknown GPU 9999", _table()) is None


# ---------------------------------------------------------------- ranking

def test_rank_device_estimates_best_coin_per_device_sorted():
    rows = m.parse_device_estimates(load("gpu_estimates.json"))
    ranked = m.rank_device_estimates(rows)
    profits = [r.get("profit_day") or float("-inf") for r in ranked]
    assert profits == sorted(profits, reverse=True)
    # one row per device
    assert len({r["device_id"] for r in ranked}) == len(ranked)


# ---------------------------------------------------------------- coin utils

def test_coin_aliases():
    assert m.COIN_ALIASES["pearl"] == "PRL"
    assert m.COIN_ALIASES["quantus"] == "QUAN"


def test_coin_matches_case_and_alias():
    assert m.coin_matches(["pearl"], "PRL")
    assert m.coin_matches(["PRL"], "PRL")
    assert m.coin_matches(["Quantus"], "QUAN")
    assert not m.coin_matches(["ETHW"], "PRL")
    assert not m.coin_matches([], "PRL")
    assert not m.coin_matches(["PRL"], None)


# ---------------------------------------------------------------- live math

def test_live_profit_math():
    # yield_per_H * hash * price - watts*24/1000*cost
    yph, h, price, watts, cost = 1e-9, 1e9, 1.0, 400, 0.10
    rev = yph * h * price
    profit = rev - watts * 24 / 1000 * cost
    assert pytest.approx(profit, abs=1e-9) == 1.0 - 0.96


# ---------------------------------------------------------------- full pipeline

def test_hr_fetch_all_devices_end_to_end(fake_api, monkeypatch):
    monkeypatch.setenv("COINS", "IRON")
    monkeypatch.setenv("OVERRIDES", "Test 5090=IRON=1000000000=300")
    table, per_coin, yield_rates = m.hr_fetch_all_devices("gpu", 0.10)
    assert table, "estimate table built from fixture payload"
    assert per_coin, "per-coin profit table built"
    assert isinstance(yield_rates, dict)
    assert "IRON" in yield_rates, "yield-per-hashrate derived for the aligned coin"
    # override lands with computed profit: yph*hash*price - watts*24/1000*cost
    s = m.slug("Test 5090")
    assert s in table and table[s]["override"] is True
    assert table[s]["coin"] == "IRON"
    yph = yield_rates["IRON"]
    price = float(json.load(open(FIX / "coins.json"))["IRON"]["price"]["USD"])
    expected = yph * 1000000000 * price - 300 * 24 / 1000 * 0.10
    assert table[s]["profit_day"] == pytest.approx(expected)
    # override profit = yph*hash*price - watts*24/1000*cost (if yield known)
    # legacy 3-part form works even without yield data
    monkeypatch.setenv("OVERRIDES", "Test 5090=PRL=12.50")
    table, per_coin, _ = m.hr_fetch_all_devices("gpu", 0.10)
    assert table[m.slug("Test 5090")]["profit_day"] == 12.50


def test_hr_fetch_all_devices_no_coins_no_overrides(fake_api):
    table, per_coin, yph = m.hr_fetch_all_devices("gpu", 0.10)
    assert table and per_coin is not None


def test_hive_inventory_includes_cpu_only_workers(monkeypatch):
    """Workers without GPUs (Verus CPU miners) still appear in the fleet."""
    def fake_fetch(path, headers, quiet=False):
        if path == "/farms":
            return [{"id": 1, "name": "Farm"}]
        if path == "/farms/1/workers/gpus":
            return [{"worker": {"id": 7, "name": "gpu-rig"}, "index": 0,
                     "model": "Test 5090", "bus_number": 0}]
        if path == "/farms/1/workers":
            return [{"id": 7, "name": "gpu-rig", "stats": {"online": True},
                     "flight_sheet": {"items": [{"coin": "BTC"}]}},
                    {"id": 9, "name": "cpu-rig", "stats": {"online": True},
                     "flight_sheet": {"items": [{"coin": "VRSC"}]}}]
        if path == "/farms/1/workers/7":
            return {"gpu_stats": [{"bus_number": 0, "hash": 100, "power": 300}],
                    "stats": {"power_draw": 320},
                    "hardware_info": {"cpu": {"model": "X"}},
                    "miners_summary": {"hashrates": [{"coin": "BTC", "hash": 1000}]}}
        if path == "/farms/1/workers/9":
            return {"gpu_stats": [], "stats": {"power_draw": 150},
                    "hardware_info": {"cpu": {"model": "AMD Ryzen 9 7945HX"}},
                    "miners_summary": {"hashrates": [
                        {"miner": "custom", "algo": "verushash", "coin": "VRSC",
                         "hash": 46872}]}}
        raise AssertionError(f"unexpected fetch {path}")
    monkeypatch.setenv("HIVEOS_API_KEY", "fake")
    monkeypatch.setattr(m, "hive_fetch", fake_fetch)
    inventory, skipped = m.hive_inventory(1, online_only=True, no_live_stats=False)
    assert skipped == []
    cpu = [i for i in inventory if i.get("rig") == "cpu-rig"]
    assert len(cpu) == 1
    assert cpu[0]["gpu"] is None
    assert cpu[0]["cpu"] == "AMD Ryzen 9 7945HX"
    assert cpu[0]["cpu_hash"] == 46872  # H/s straight from miners_summary
    assert cpu[0]["mining_coins"] == ["VRSC"]
    assert cpu[0]["rig_power_draw"] == 150  # flows into the cost math when present
    gpu = [i for i in inventory if i.get("rig") == "gpu-rig"]
    assert len(gpu) == 1 and gpu[0]["gpu"] == "Test 5090"


def test_cpu_live_profit_day_math_and_missing_data(monkeypatch):
    """CPU earnings use the GPU live-profit math; missing data → None, never guessed."""
    yield_rates = {"VRSC": 1e-6}  # coins/day per hashrate.no benchmark unit (H/s×1000)
    monkeypatch.setattr(m, "coin_price_lookup",
                        lambda coin: 2.0 if coin in ("VRSC", "XEL") else None)
    # revenue 1e-6 × 1_000_000 H/s × 1000 (benchmark unit) × $2.00 = $2000.00
    # power 1000 W × 24 h × $0.10/kWh = $2.40
    with_power = m.cpu_live_profit_day(1_000_000, "VRSC", yield_rates, 0.10, 1000)
    assert with_power is not None and abs(with_power - 1997.6) < 1e-6
    # no power sensor (the normal CPU-only case) → revenue-only
    rev_only = m.cpu_live_profit_day(1_000_000, "VRSC", yield_rates, 0.10, None)
    assert rev_only is not None and abs(rev_only - 2000.0) < 1e-6
    # mined coin without a price → None, never a guessed profit
    assert m.cpu_live_profit_day(1_000_000, "NOPE", yield_rates, 0.10, None) is None
    # nothing measured → None
    assert m.cpu_live_profit_day(None, "VRSC", yield_rates, 0.10, None) is None
    assert m.cpu_live_profit_day(1_000_000, None, yield_rates, 0.10, None) is None
    # benchmark units vary per coin: unlisted coins default to scale 1 (XEL's
    # benchmark file looks like plain H/s, unlike VRSC's H/s×1000)
    xel = m.cpu_live_profit_day(1_000_000, "XEL", {"XEL": 1e-6}, 0.10, None)
    assert xel is not None and abs(xel - 2.0) < 1e-6


def test_cpu_model_slug_longest_match_beats_sibling():
    """Sibling CPU models benchmark differently — an X3D box must anchor to
    7950x3d, never the shorter 7950x substring."""
    table = {"7950x": {}, "7950x3d": {}}
    assert m.cpu_model_slug("AMD Ryzen 9 7950X3D", table) == "7950x3d"
    assert m.cpu_model_slug("AMD Ryzen 9 7950X", table) == "7950x"
    assert m.cpu_model_slug("Totally Unknown CPU", table) is None
    assert m.cpu_model_slug(None, table) is None


def test_cpu_best_coin_benchmark_basis_not_measured_hash():
    """Best coin comes from per-model benchmarks in each coin's OWN algo —
    never the rig's measured VerusHash hashrate (doing so overstated XEL
    ~2.5x: 7950x XEL is $0.29/day, not $2.02)."""
    cpu_table = {"7950x": {"device_id": "7950x", "coin": "XEL", "profit_day": 0.294},
                 "7950x3d": {"device_id": "7950x3d", "coin": "XTM-RX", "profit_day": 0.31}}
    cpu_per_coin = {"7950x|XEL": 0.294, "7950x|VRSC": 0.26}
    # X3D anchors to its own slug: XEL has no X3D benchmark there, so VRSC wins
    x3d_per_coin = {"7950x|XEL": 0.294, "7950x|VRSC": 0.26, "7950x3d|VRSC": 0.20}
    assert m.cpu_best_coin("AMD Ryzen 9 7950X", cpu_table,
                           cpu_per_coin) == ("XEL", pytest.approx(0.294), "7950x")
    assert m.cpu_best_coin("AMD Ryzen 9 7950X3D", cpu_table,
                           x3d_per_coin) == ("VRSC", pytest.approx(0.20), "7950x3d")
    # unknown model / no benchmark data → None, never guessed
    assert m.cpu_best_coin("Totally Unknown CPU", cpu_table, cpu_per_coin) is None
    assert m.cpu_best_coin("AMD Ryzen 9 7950X", {}, {}) is None


def test_hive_summary_cpu_best_coin_and_switch(monkeypatch):
    """CPU-only rigs get the same Best / +if-switched comparison as GPU rigs,
    priced from per-model benchmarks in each coin's own algorithm."""
    inventory = [{"farm": "f", "rig": "cpu-rig", "status": "online", "gpu": None,
                  "cpu": "AMD Ryzen 9 7950X", "cpu_hash": 100_000,
                  "mining_coins": ["VRSC"], "rig_power_draw": None}]
    monkeypatch.setattr(m, "hive_inventory",
                        lambda farm, online_only=True, no_live_stats=False: (inventory, []))
    monkeypatch.setattr(m, "local_coins_file", lambda: "")
    cpu_table = {"7950x": {"device_id": "7950x", "coin": "XEL", "profit_day": 0.29}}
    cpu_per_coin = {"7950x|XEL": 0.29, "7950x|VRSC": 0.26}

    def fake_hrad(kind, cost):
        if kind == "cpu":
            return cpu_table, cpu_per_coin, {"VRSC": 1e-9, "XEL": 2e-6}
        return {}, {}, {}

    monkeypatch.setattr(m, "hr_fetch_all_devices", fake_hrad)
    monkeypatch.setattr(m, "coin_price_lookup",
                        lambda coin: {"VRSC": 0.30}.get(coin))
    args = SimpleNamespace(farm=None, rig=None, offline=False, no_live_stats=False,
                           inventory_only=False, kind="gpu", cost=0.10,
                           summary=True, format="json")

    def run_summary():
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            m.hive(args)
        return json.loads(buf.getvalue())

    # mining VRSC; the measured VerusHash hash prices the LIVE column only
    s = run_summary()
    rig = next(r for r in s["rigs"] if r["rig"] == "cpu-rig")
    assert rig["cpu_only"] is True
    assert rig["best_coin"] == "XEL"
    assert rig["already_mining"] is False
    assert rig["live_profit_day"] == pytest.approx(0.03, abs=1e-9)  # measured VRSC
    assert rig["profit_day"] == pytest.approx(0.29)                 # benchmark best
    # the XEL yield_rate × 100 kH/s measured hash would be $4.00 — must NOT leak in
    assert rig["profit_day"] < 1.0
    assert s["profitable_rigs"] == 1
    assert s["fleet_best_profit_day"] == pytest.approx(0.29)
    sw = next(s for s in s["switches"] if s["rig"] == "cpu-rig")
    assert (sw["from"], sw["to"]) == ("VRSC", "XEL")
    assert sw["gain_day"] == pytest.approx(0.03, abs=1e-9)   # 0.29 − 0.26, benchmark basis
    assert sw["gain_month"] == pytest.approx(0.90, abs=1e-9)

    # mined coin absent from the benchmark table → gain honestly unknown
    inventory[0]["mining_coins"] = ["NOPE"]
    s = run_summary()
    rig = next(r for r in s["rigs"] if r["rig"] == "cpu-rig")
    assert rig["best_coin"] == "XEL" and rig["live_profit_day"] is None
    sw = next(s for s in s["switches"] if s["rig"] == "cpu-rig")
    assert sw["gain_day"] is None and sw["gain_month"] is None

    # already mining the best coin → optimal, no switch row
    inventory[0]["mining_coins"] = ["XEL"]
    s = run_summary()
    rig = next(r for r in s["rigs"] if r["rig"] == "cpu-rig")
    assert rig["already_mining"] is True
    assert not [x for x in s["switches"] if x["rig"] == "cpu-rig"]

    # no benchmark data at all → no best coin, no phantom switch row
    inventory[0]["mining_coins"] = ["VRSC"]
    monkeypatch.setattr(m, "hr_fetch_all_devices",
                        lambda kind, cost: ({}, {}, {}))
    s = run_summary()
    rig = next(r for r in s["rigs"] if r["rig"] == "cpu-rig")
    assert rig["best_coin"] is None
    assert not [x for x in s["switches"] if x["rig"] == "cpu-rig"]


def test_hr_fetch_all_devices_coins_fallback_for_missing_preferred(monkeypatch):
    """hashrate.no dropped the ?coin= filter on estimates — coins that are
    nobody's best coin get their yield from /coins estimate.yield instead."""
    def fake_hr(path, params):
        if path == "/cpuEstimates" and "coin" not in params:
            return {"9754": {"device": {"name": "EPYC 9754", "brand": "AMD"},
                             "profit": {"ticker": "XEL", "yield": 21.4,
                                        "revenue": 2.55, "profit": 1.68}}}
        if path == "/coins":
            return {"107": {"ticker": "VRSC",
                            "estimate": {"yield": "7.88e-8"}}}
        return {}
    monkeypatch.setenv("COINS", "VRSC")
    monkeypatch.setattr(m, "hr_fetch", fake_hr)
    table, per_coin, yr = m.hr_fetch_all_devices("cpu", 0.09)
    assert abs(yr["VRSC"] - 7.88e-8) < 1e-12
    assert any(v.get("coin") == "XEL" for v in table.values())


def test_hive_inventory_skips_offline_cpu_workers(monkeypatch):
    """online_only (default) keeps offline CPU boxes out of the fleet view."""
    def fake_fetch(path, headers, quiet=False):
        if path == "/farms":
            return [{"id": 1, "name": "Farm"}]
        if path == "/farms/1/workers/gpus":
            return []
        if path == "/farms/1/workers":
            return [{"id": 9, "name": "cpu-rig", "stats": {"online": False},
                     "flight_sheet": {"items": [{"coin": "VRSC"}]}}]
        if path == "/farms/1/workers/9":
            return {"gpu_info": [],
                    "hardware_info": {"cpu": {"model": "AMD Ryzen 9 7950X"}},
                    "miners_summary": {"hashrates": [
                        {"miner": "custom", "algo": "verushash", "coin": "VRSC",
                         "hash": 55000}]}}
        raise AssertionError(f"unexpected fetch {path}")
    monkeypatch.setenv("HIVEOS_API_KEY", "fake")
    monkeypatch.setattr(m, "hive_fetch", fake_fetch)
    inventory, _ = m.hive_inventory(1, online_only=True, no_live_stats=True)
    assert [i for i in inventory if i.get("rig") == "cpu-rig"] == []
    inventory, _ = m.hive_inventory(1, online_only=False, no_live_stats=True)
    assert [i for i in inventory if i.get("rig") == "cpu-rig"]


def test_coins_list_single_call(fake_api, monkeypatch):
    """Unfiltered /coins should be fetched once; prices come from the list."""
    m._all_coins_payload = None
    m._price_cache.clear()
    p1 = m.coin_price_lookup("PRL")
    p2 = m.coin_price_lookup("PRL")   # process cache
    p3 = m.coin_price_lookup("QTC")   # same list, no second fetch
    assert p1 == p2
    coins_calls = [u for u in fake_api if "/coins" in u]
    assert len(coins_calls) == 1, "one unfiltered /coins call should serve all prices"


def test_per_coin_fallback_when_list_lacks_ticker(fake_api, monkeypatch):
    m._all_coins_payload = None
    m._price_cache.clear()
    # request a ticker that is in the per-coin fixtures but simulate a list
    # missing it: shrink the unfiltered payload
    monkeypatch.setattr(m, "_all_coins_payload", {"PRL": None}, raising=False)
    # coin_price_lookup falls back to /coins?coin=X
    price = m.coin_price_lookup("QUAN")
    assert price is not None
    assert any("coin=QUAN" in u for u in fake_api)


def test_error_body_not_cached(monkeypatch, tmp_path):
    """HTTP-200 {title, detail} error bodies must never be written to cache."""
    monkeypatch.setattr(m, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(m, "http_json", lambda *a, **k: {"title": "An error occurred",
                                                         "detail": "Monthly usage exceeded"})
    monkeypatch.setenv("HASHRATE_NO_API_KEY", "fake")
    with pytest.raises(m.HashrateApiError):
        m.hr_fetch("/gpuEstimates", {"powerCost": 0.1})
    assert list(tmp_path.glob("*.json")) == [], "error body poisoned the cache"


def test_stale_cache_served_on_failure(monkeypatch, tmp_path):
    """When the API fails, the last good cached copy is served stale."""
    monkeypatch.setattr(m, "CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("HASHRATE_NO_API_KEY", "fake")
    good = {"1050ti": {"profit": {"ticker": "PRL", "yield": 1, "revenue": 2, "profit": 3}}}
    url = "https://hashrate.no/api/v2/gpuEstimates?apiKey=fake&powerCost=0.1"
    m.cache_put(m.cache_path(url), good)
    def boom(*a, **k):
        raise RuntimeError("down")
    monkeypatch.setattr(m, "http_json", boom)
    data = m.hr_fetch("/gpuEstimates", {"powerCost": 0.1})
    assert data == good


def test_print_table_summary_smoke(capsys):
    summary = {"mode": "summary", "cost": 0.08, "farms_checked": ["testfarm"],
               "gpus_total": 2, "profitable_rigs": 1, "skipped_farms": [],
               "unmatched_models": [], "fleet_profit_day": 10.0, "fleet_profit_month": 300.0,
               "rigs": [{"farm": "testfarm", "rig": "r1", "gpus": 2, "best_coin": "PRL",
                         "coin_split": {"PRL": 2}, "mining": ["PRL"], "already_mining": True,
                         "profit_day": 10.0, "profit_month": 300.0,
                         "live_profit_day": None, "source": "estimate"}],
               "switches": []}
    m.print_table(summary)
    out = capsys.readouterr().out
    assert "testfarm" in out and "r1" in out and "PRL" in out


# ---------------------------------------------------------------- local coins

LC_INI = """
[civiclight]
label = Civiclight
algorithm = yespower
reward = 100
price = 0.42
pool_api =
node_rpc = http://user:pass@10.0.0.55:9332
avg_block_time = 600
network_hashrate =

[typocoin]
rewrd = 100
price = 1
"""


def test_load_local_coins_parses_and_warns_on_unknown_keys(capfd):
    import tempfile, os as _os
    with tempfile.NamedTemporaryFile("w", suffix=".ini", delete=False) as fh:
        fh.write(LC_INI)
        path = fh.name
    try:
        coins = m.load_local_coins(path)
    finally:
        _os.unlink(path)
    assert set(coins) == {"civiclight", "typocoin"}
    c = coins["civiclight"]
    assert c["reward"] == "100" and c["price"] == "0.42"
    assert c["algorithm"] == "yespower"
    # typo'd key produces a warning, not silent zero-data
    err = capfd.readouterr().err
    assert "typocoin" in err and "rewrd" in err


def test_local_coin_yield_insufficient_data():
    info = m.local_coin_yield({"reward": "100"})
    assert "error" in info
    assert set(info["missing"]) == {"reward", "network_hashrate", "blocks_per_day"} or \
           "network_hashrate" in info["missing"]


def test_local_coin_yield_with_node_rpc(monkeypatch):
    """Full node path with canned RPC responses: getmininginfo + getblockstats."""
    coin = {"label": "Test", "reward": "100", "price": "0.42",
            "node_rpc": "http://user:pass@n:9332"}

    def fake_rpc(url, method, params, timeout=20):
        if method == "getmininginfo":
            return {"networkhashps": 5933.537}
        if method == "getblockstats":
            # 100-block window with 1362.8s avg block time (real civiclight shape)
            t0 = 1_000_000
            return {"time": [t0 + i * 1362.8 for i in range(101)]}
        raise RuntimeError(f"unexpected {method}")

    monkeypatch.setattr(m, "_node_rpc", fake_rpc)
    info = m.local_coin_yield(coin)
    assert info["source"] == "node_rpc"
    assert info["confidence"] == "high"
    assert info["blocks_per_day"] == pytest.approx(86400 / 1362.8)
    assert info["network_hashrate"] == 5933.537
    expected_yph = (86400 / 1362.8) * 100 / 5933.537
    assert info["yield_per_hash"] == pytest.approx(expected_yph)
    assert info["price"] == 0.42


def test_local_coin_yield_block_walk_fallback(monkeypatch):
    """getblockstats with scalar 'time' (fork quirk) -> two-block timestamp walk."""
    coin = {"reward": "50", "node_rpc": "http://n:9332"}

    def fake_rpc(url, method, params, timeout=20):
        if method == "getmininginfo":
            return {"networkhashps": 1000.0}
        if method == "getblockstats":
            return {"time": 1_234_567}  # scalar, not a list
        if method == "getblockcount":
            return 83_047
        if method == "getblockhash":
            return "hash_old" if params[0] == 82_947 else "hash_tip"
        if method == "getblock":
            return {"time": 1_900_000 if params[0] == "hash_tip" else 1_763_720}
        raise RuntimeError(method)

    monkeypatch.setattr(m, "_node_rpc", fake_rpc)
    info = m.local_coin_yield(coin)
    assert info["blocks_per_day"] == pytest.approx(86400 / ((1_900_000 - 1_763_720) / 100))


def test_local_coin_yield_nominal_blocktime_is_low_confidence(monkeypatch):
    coin = {"reward": "100", "price": "0.5", "avg_block_time": "600",
            "network_hashrate": "1000"}
    # no sources reachable: stats empty; nominal fallback engages
    monkeypatch.setattr(m, "pool_network_stats", lambda url: (_ for _ in ()).throw(RuntimeError("x")))
    info = m.local_coin_yield(coin)
    assert info["confidence"] == "low"
    assert any("nominal" in n for n in info["notes"])
    assert info["blocks_per_day"] == pytest.approx(144.0)


def test_local_coin_yield_no_price_ranks_by_yield_only(monkeypatch):
    coin = {"reward": "100", "node_rpc": "http://n:9332"}

    def fake_rpc(url, method, params, timeout=20):
        if method == "getmininginfo":
            return {"networkhashps": 1000.0}
        if method == "getblockstats":
            return {"time": [0, 864]}  # 100 blocks/day
        raise RuntimeError(method)

    monkeypatch.setattr(m, "_node_rpc", fake_rpc)
    info = m.local_coin_yield(coin)
    assert info["price"] is None
    assert info["yield_per_hash"] == pytest.approx(100 * 100 / 1000)


def test_build_local_coin_rows_per_gpu_profit(monkeypatch):
    coins = {"c": {"reward": "100", "price": "1.0", "avg_block_time": "600",
                   "network_hashrate": "1000"}}
    rows = m.build_local_coin_rows(coins, 0.10)
    e = rows["c"]
    # yph = (144 blocks * 100 coins)/1000H = 14.4 coins/day per H/s
    # H=1 hashes/s, free power -> $14.40/day
    assert e["per_gpu_profit"](1.0, 0) == pytest.approx(14.4)
    # with watts: 100W -> 0.1kWh*24*0.10 = $0.24 cost
    assert e["per_gpu_profit"](1.0, 100) == pytest.approx(14.4 - 0.24)


def test_price_lookup_falls_back_to_local_rows():
    m._local_rows.clear()
    m._local_rows["mycoin"] = {"price": 0.123, "yield_rate": 1.0}
    try:
        assert m.coin_price_lookup_local("mycoin", m._local_rows) == 0.123
        assert m.coin_price_lookup("MYCOIN") == 0.123
    finally:
        m._local_rows.clear()
        m._price_cache.clear()


def test_mark_pareto():
    rigs = [
        {"rig": "big", "rig_best_profit_day": 20.0, "profit_per_watt": 0.010},
        {"rig": "best", "rig_best_profit_day": 25.0, "profit_per_watt": 0.021},
        {"rig": "small", "rig_best_profit_day": 2.0, "profit_per_watt": 0.017},
        {"rig": "unknown", "rig_best_profit_day": 9.0, "profit_per_watt": None},
    ]
    m.mark_pareto(rigs)
    assert {r["rig"]: r["pareto"] for r in rigs} == {
        "big": False, "best": True, "small": False, "unknown": None}
    # exact tie on both axes: neither dominates the other
    tie = [{"rig": "a", "rig_best_profit_day": 10, "profit_per_watt": 0.02},
           {"rig": "b", "rig_best_profit_day": 10, "profit_per_watt": 0.02}]
    m.mark_pareto(tie)
    assert all(r["pareto"] for r in tie)


# ---------------------------------------------------------------- caching

def test_cache_key_drops_api_key_and_cost_noise():
    """apiKey rotates the caller, not prices/benchmarks — but the *Estimates
    payloads carry the account's custom hashrates, so a key hash stays in the
    key there. powerCost only changes the Estimates payloads."""
    a = "https://hashrate.no/api/v2/gpuEstimates?apiKey=AAA&powerCost=0.09"
    b = "https://hashrate.no/api/v2/gpuEstimates?apiKey=BBB&powerCost=0.09"
    ka, kb = m.cache_key(a), m.cache_key(b)
    assert ka == m.cache_key(a), "key must be stable"
    assert ka != kb, "account-scoped estimates must not share an entry"
    assert ka.startswith("https://hashrate.no/api/v2/gpuEstimates?")
    assert "powerCost=0.09" in ka and "AAA" not in ka, "raw key never in the cache key"
    assert "apiKey" not in ka
    p1 = "https://hashrate.no/api/v2/coins?apiKey=AAA&coin=QUAN&powerCost=0.09"
    p2 = "https://hashrate.no/api/v2/coins?apiKey=BBB&coin=QUAN"
    assert m.cache_key(p1) == m.cache_key(p2) == \
        "https://hashrate.no/api/v2/coins?coin=QUAN"
    bm1 = "https://hashrate.no/api/v2/benchmarks?apiKey=AAA&coin=PRL"
    bm2 = "https://hashrate.no/api/v2/benchmarks?coin=PRL&apiKey=BBB"
    assert m.cache_key(bm1) == m.cache_key(bm2) == \
        "https://hashrate.no/api/v2/benchmarks?coin=PRL"


def test_refresh_keeps_benchmarks_cached(monkeypatch, tmp_path):
    """--refresh makes prices/estimates live but leaves near-static benchmarks
    on their long TTL (one call per coin; a click must not re-buy them)."""
    monkeypatch.setattr(m, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(m, "CACHE_TTL", 1800)
    monkeypatch.setattr(m, "BENCH_TTL", 21600)
    monkeypatch.setattr(m, "FORCE_REFRESH", True)
    monkeypatch.setenv("HASHRATE_NO_API_KEY", "fake")
    bench = "https://hashrate.no/api/v2/benchmarks?apiKey=fake&coin=PRL"
    price = "https://hashrate.no/api/v2/coins?apiKey=fake&coin=PRL"
    m.cache_put(m.cache_path(bench), {"b": 1})
    m.cache_put(m.cache_path(price), {"p": 1})
    calls = []

    def http(url, headers, quiet=False):
        calls.append(url)
        return {"live": True}

    monkeypatch.setattr(m, "http_json", http)
    assert m.cached_fetch(bench, {}) == {"b": 1}, "benchmark must stay cached on refresh"
    assert calls == []
    assert m.cached_fetch(price, {}) == {"live": True}, "price must go live on refresh"
    assert len(calls) == 1


def test_tiered_ttl_browser(monkeypatch, tmp_path):
    """Benchmarks outlive prices: a 1000 s-old benchmark is still served while
    a 1000 s-old price entry has expired."""
    monkeypatch.setattr(m, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(m, "CACHE_TTL", 1800)
    monkeypatch.setattr(m, "PRICE_TTL", 180)
    monkeypatch.setattr(m, "BENCH_TTL", 21600)
    monkeypatch.setattr(m, "FORCE_REFRESH", False)
    price = "https://hashrate.no/api/v2/coins?apiKey=k&coin=PRL"
    bench = "https://hashrate.no/api/v2/benchmarks?apiKey=k&coin=PRL"
    m.cache_put(m.cache_path(price), {"p": 1})
    m.cache_put(m.cache_path(bench), {"b": 2})
    old = time.time() - 1000
    os.utime(m.cache_path(price), (old, old))
    os.utime(m.cache_path(bench), (old, old))
    assert m.cache_get(price)[0] is None, "price entry should be expired"
    assert m.cache_get(bench)[0] == {"b": 2}, "benchmark entry should still be served"


def test_refresh_flag_ignores_cache(monkeypatch, tmp_path):
    """--refresh (FORCE_REFRESH) must reach past a fresh disk entry."""
    monkeypatch.setattr(m, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(m, "CACHE_TTL", 1800)
    monkeypatch.setenv("HASHRATE_NO_API_KEY", "fake")
    url = "https://hashrate.no/api/v2/coins?apiKey=fake&coin=PRL"
    m.cache_put(m.cache_path(url), {"stale": True})
    live = {"fresh": True}
    monkeypatch.setattr(m, "http_json", lambda *a, **k: live)
    assert m.cached_fetch(url, {}) == {"stale": True}     # warm cache wins
    monkeypatch.setattr(m, "FORCE_REFRESH", True)
    assert m.cached_fetch(url, {}) == live                # refresh goes live
    assert m.cached_fetch(url, {}) == live


def test_quota_error_body_backoff(monkeypatch, tmp_path):
    """One quota error body stops the retry storm: the last good copy is
    served stale (no exception) and the API is not hit again."""
    monkeypatch.setattr(m, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(m, "CACHE_TTL", 1800)
    monkeypatch.setattr(m, "PRICE_TTL", 0)       # force the cached row stale
    monkeypatch.setattr(m, "QUOTA_BACKOFF", 60)
    monkeypatch.setattr(m, "FORCE_REFRESH", False)
    monkeypatch.setattr(m, "_quota_body_this_run", None)
    monkeypatch.setenv("HASHRATE_NO_API_KEY", "fake")
    url = "https://hashrate.no/api/v2/coins?apiKey=fake&coin=PRL"
    good = {"PRL": {"price": {"USD": 1.0}}}
    m.cache_put(m.cache_path(url), good)
    calls = []
    err = {"title": "An error occurred", "detail": "Monthly usage exceeded"}

    def http(url, headers, quiet=False):
        calls.append(url)
        return err

    monkeypatch.setattr(m, "http_json", http)
    assert m.hr_fetch("/coins", {"coin": "PRL"}) == good, "stale copy beats an error body"
    assert len(calls) == 1
    assert m.hr_fetch("/coins", {"coin": "PRL"}) == good   # stale, no API call
    assert len(calls) == 1, "blocked run must not re-hit the API"
    # the block is persisted too: a later run (in-run memory cleared) stays blocked
    assert os.path.exists(m._quota_sentinel_path()), "block must be written to disk"
    monkeypatch.setattr(m, "_quota_body_this_run", None)
    assert m.quota_blocked_body() == err


def test_hashrate_stale_copy_older_than_cap_is_ignored(monkeypatch, tmp_path):
    """A cached hashrate.no copy older than MINEPICK_STALE_MAX is not served;
    the failure surfaces instead of passing off ancient prices as current."""
    monkeypatch.setattr(m, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(m, "CACHE_TTL", 1800)
    monkeypatch.setattr(m, "PRICE_TTL", 0)
    monkeypatch.setattr(m, "STALE_MAX", 600)
    monkeypatch.setenv("HASHRATE_NO_API_KEY", "fake")
    url = "https://hashrate.no/api/v2/coins?apiKey=fake&coin=PRL"
    m.cache_put(m.cache_path(url), {"old": True})
    old = time.time() - 3600
    os.utime(m.cache_path(url), (old, old))
    monkeypatch.setattr(m, "http_json",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("dead")))
    with pytest.raises(RuntimeError):
        m.cached_fetch(url, {})


def test_swallowed_failure_is_recorded_and_reported(monkeypatch, tmp_path, capsys):
    """A hashrate.no failure that a helper swallows is no longer silent: it is
    listed in the run's warnings (stderr + summary JSON field)."""
    monkeypatch.setattr(m, "CACHE_DIR", str(tmp_path))   # no real cache to fall back on
    monkeypatch.setenv("HASHRATE_NO_API_KEY", "fake")
    monkeypatch.setattr(m, "http_json",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    m._fetch_failures.clear()
    assert m.benchmarks_for("PRL") == {}
    assert len(m._fetch_failures) == 1 and "benchmarks PRL" in m._fetch_failures[0][0]
    m.report_fetch_failures()
    err = capsys.readouterr().err
    assert "minepick: warning:" in err and "benchmarks:" in err and "(x1)" not in err
    payload = m.attach_fetch_warnings({"mode": "summary"})
    assert payload["fetch_warnings"]


def test_stale_serve_is_reported_in_stale_warnings(monkeypatch, tmp_path, capsys):
    """Serving an old cache copy must reach the JSON output (web banner), not
    just stderr, so 'Updated now' never sits above hours-old numbers."""
    monkeypatch.setattr(m, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(m, "CACHE_TTL", 1800)
    monkeypatch.setattr(m, "PRICE_TTL", 0)
    monkeypatch.setattr(m, "STALE_MAX", 86400)
    monkeypatch.setenv("HASHRATE_NO_API_KEY", "fake")
    url = "https://hashrate.no/api/v2/coins?apiKey=fake&coin=PRL"
    m.cache_put(m.cache_path(url), {"PRL": {"price": {"USD": 1}}})
    old = time.time() - 7200
    os.utime(m.cache_path(url), (old, old))
    monkeypatch.setattr(m, "http_json",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    assert m.hr_fetch("/coins", {"coin": "PRL"}) == {"PRL": {"price": {"USD": 1}}}
    assert any("hashrate.no/coins" in k for k in m._stale_notes)
    payload = m.attach_fetch_warnings({"mode": "summary"})
    assert payload["stale_warnings"] and "cached copy" in payload["stale_warnings"][0]
    assert "warning:" in capsys.readouterr().err


def test_stale_copy_over_cap_does_not_warn_when_fetch_succeeds(monkeypatch, tmp_path, capsys):
    """A too-old cached entry is only mentioned when the live fetch fails."""
    monkeypatch.setattr(m, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(m, "CACHE_TTL", 1800)
    monkeypatch.setattr(m, "PRICE_TTL", 0)
    monkeypatch.setattr(m, "STALE_MAX", 60)
    monkeypatch.setenv("HASHRATE_NO_API_KEY", "fake")
    url = "https://hashrate.no/api/v2/coins?apiKey=fake&coin=PRL"
    m.cache_put(m.cache_path(url), {"old": True})
    old = time.time() - 3600
    os.utime(m.cache_path(url), (old, old))
    monkeypatch.setattr(m, "http_json", lambda *a, **k: {"fresh": True})
    assert m.cached_fetch(url, {}) == {"fresh": True}
    assert capsys.readouterr().err == ""


def test_api_key_is_redacted_from_warnings_and_errors(monkeypatch, tmp_path):
    """Key text must never reach stderr, JSON or error messages."""
    monkeypatch.setattr(m, "CACHE_DIR", str(tmp_path))
    monkeypatch.setenv("HASHRATE_NO_API_KEY", "super-secret-key-123")
    assert "super-secret-key-123" not in m._redact("fetch failed https://x/apiKey=super-secret-key-123&a=1")
    assert "apiKey=***" in m._redact("https://x/apiKey=anything")
    err = RuntimeError("bad url https://hashrate.no/api/v2/coins?apiKey=super-secret-key-123&coin=PRL")
    m._fetch_failures.clear()
    m.note_failure("coins PRL", err)
    assert "super-secret-key-123" not in m._fetch_failures[0][1]
    payload = m.attach_fetch_warnings({"mode": "summary"})
    assert "super-secret-key-123" not in json.dumps(payload)


def test_cache_files_and_dir_are_private(monkeypatch, tmp_path):
    """HiveOS payloads are cached on disk: dir 0700, files 0600."""
    cache = tmp_path / "cache"
    monkeypatch.setattr(m, "CACHE_DIR", str(cache))
    m.cache_put(str(cache / "x.json"), {"a": 1})
    assert (cache.stat().st_mode & 0o777) == 0o700
    assert ((cache / "x.json").stat().st_mode & 0o777) == 0o600


def test_hive_fetch_raises_not_exits_when_cache_off(monkeypatch, tmp_path):
    """With caching off, a HiveOS error must raise RuntimeError (so the caller
    can degrade), never sys.exit from http_json — i.e. it is always fetched
    quietly."""
    monkeypatch.setattr(m, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(m, "CACHE_TTL", 0)
    seen = {}

    def http(url, headers, quiet=False):
        seen["quiet"] = quiet
        raise RuntimeError("HTTP 403")

    monkeypatch.setattr(m, "http_json", http)
    with pytest.raises(RuntimeError):
        m.hive_fetch("/farms", {"Authorization": "Bearer x"})
    assert seen["quiet"] is True


def test_per_coin_miss_is_not_a_quota_block(monkeypatch, tmp_path):
    """{"detail": "Coin not found"} for a delisted ticker must not suppress the
    rest of the run; a real quota body still blocks."""
    monkeypatch.setattr(m, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(m, "CACHE_TTL", 1800)
    monkeypatch.setattr(m, "FORCE_REFRESH", False)
    monkeypatch.setattr(m, "_quota_body_this_run", None)
    monkeypatch.setenv("HASHRATE_NO_API_KEY", "fake")
    calls = []

    def http(url, headers, quiet=False):
        calls.append(url)
        if "coin=EPIC" in url:
            return {"title": "An error occurred", "detail": "Coin not found"}
        return {"ok": True}

    monkeypatch.setattr(m, "http_json", http)
    ep = "https://hashrate.no/api/v2/benchmarks?apiKey=fake&coin=EPIC"
    other = "https://hashrate.no/api/v2/benchmarks?apiKey=fake&coin=PRL"
    assert m.cached_fetch(ep, {}) == {"title": "An error occurred", "detail": "Coin not found"}
    assert m.cached_fetch(other, {}) == {"ok": True}, "a missing coin must not block other calls"
    assert m.quota_blocked_body() is None
    assert len(calls) == 2


def test_quota_error_without_stale_raises_and_stays_blocked(monkeypatch, tmp_path):
    """No cached copy -> HashrateApiError (exit 2), and the block still costs
    one API call, not one per endpoint. A different key is not blocked."""
    monkeypatch.setattr(m, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(m, "CACHE_TTL", 1800)
    monkeypatch.setattr(m, "QUOTA_BACKOFF", 60)
    monkeypatch.setattr(m, "FORCE_REFRESH", False)
    monkeypatch.setattr(m, "_quota_body_this_run", None)
    monkeypatch.setenv("HASHRATE_NO_API_KEY", "fake")
    calls = []
    err = {"title": "An error occurred", "detail": "Monthly usage exceeded"}
    monkeypatch.setattr(m, "http_json", lambda url, headers, quiet=False: (calls.append(url), err)[1])
    with pytest.raises(m.HashrateApiError):
        m.hr_fetch("/coins", {"coin": "PRL"})
    with pytest.raises(m.HashrateApiError):
        m.hr_fetch("/coins", {"coin": "QUAN"})
    assert len(calls) == 1, "the block should be remembered for QUOTA_BACKOFF"
    monkeypatch.setenv("HASHRATE_NO_API_KEY", "other-key")
    assert m.quota_blocked_body() is None, "fixing/changing the key clears the block"


def test_benchmarks_prefetched_once_per_coin(fake_api, monkeypatch):
    """Every coin the run prices gets exactly one /benchmarks call, issued
    concurrently (not one after another), and the yields still derive."""
    monkeypatch.setenv("COINS", "IRON")
    m._bench_cache.clear()
    active, peak = [0], [0]
    lock = threading.Lock()
    real = m.benchmarks_for

    def slow_bench(coin):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.05)
        try:
            return real(coin)
        finally:
            with lock:
                active[0] -= 1

    monkeypatch.setattr(m, "benchmarks_for", slow_bench)
    m.hr_fetch_all_devices("gpu", 0.10)
    bench_calls = [u for u in fake_api if "/benchmarks" in u]
    coins = [u.split("coin=")[1] for u in bench_calls]
    assert len(coins) == len(set(coins)), f"benchmark fetched twice: {coins}"
    assert "IRON" in coins and "EPIC-PROGPOW" in coins
    assert peak[0] >= 2, "benchmarks were fetched sequentially"


def test_hive_fallback_detail_failure_does_not_crash(monkeypatch):
    """A worker whose detail fetch fails in the monitor-role fallback branch
    must still come through (no GPU rows, no live stats) instead of raising."""
    def fake_fetch(path, headers, quiet=False):
        if path == "/farms":
            return [{"id": 1, "name": "Farm"}]
        if path == "/farms/1/workers/gpus":
            raise RuntimeError("403 monitor role")
        if path == "/farms/1/workers":
            return [{"id": 5, "name": "mon-rig", "stats": {"online": True},
                     "flight_sheet": {"items": [{"coin": "PRL"}]}}]
        if path == "/farms/1/workers/5":
            raise RuntimeError("detail failed")
        raise AssertionError(f"unexpected fetch {path}")

    monkeypatch.setenv("HIVEOS_API_KEY", "fake")
    monkeypatch.setattr(m, "hive_fetch", fake_fetch)
    inventory, skipped = m.hive_inventory(1, online_only=True, no_live_stats=False)
    assert skipped == []
    assert len(inventory) == 1
    assert inventory[0]["rig"] == "mon-rig" and inventory[0]["gpu"] is None
    assert inventory[0]["mining_coins"] == ["PRL"]


def test_cpu_kind_not_fetched_for_gpu_only_fleet(monkeypatch):
    """A GPU-only fleet must not pay for the CPU estimate table + benchmarks."""
    inventory = [{"farm": "f", "rig": "gpu-rig", "status": "online", "gpu": "Test 5090",
                  "mining_coins": ["BTC"], "rig_power_draw": 300}]
    monkeypatch.setattr(m, "hive_inventory",
                        lambda farm, online_only=True, no_live_stats=False: (inventory, []))
    monkeypatch.setattr(m, "local_coins_file", lambda: "")
    kinds = []

    def fake_hrad(kind, cost):
        kinds.append(kind)
        return {}, {}, {}

    monkeypatch.setattr(m, "hr_fetch_all_devices", fake_hrad)
    args = SimpleNamespace(farm=None, rig=None, offline=False, no_live_stats=False,
                           inventory_only=False, kind="gpu", cost=0.10,
                           summary=True, format="json")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        m.hive(args)
    assert kinds == ["gpu"], f"cpu table fetched for a GPU-only fleet: {kinds}"


def test_hive_fetch_cached_and_refresh(monkeypatch, tmp_path):
    """HiveOS responses are cached briefly, --refresh fetches live and writes
    the fresh copy through, and a failure older than HIVE_STALE_MAX raises."""
    monkeypatch.setattr(m, "CACHE_DIR", str(tmp_path))
    monkeypatch.setattr(m, "CACHE_TTL", 1800)
    monkeypatch.setattr(m, "HIVE_TTL", 120)
    monkeypatch.setattr(m, "HIVE_STALE_MAX", 900)
    monkeypatch.setattr(m, "FORCE_REFRESH", False)
    calls = []

    def http(url, headers, quiet=False):
        calls.append(url)
        return {"n": len(calls)}

    monkeypatch.setattr(m, "http_json", http)
    headers = {"Authorization": "Bearer fake"}
    assert m.hive_fetch("/farms", headers) == {"n": 1}
    assert m.hive_fetch("/farms", headers) == {"n": 1}   # cached, no second call
    monkeypatch.setattr(m, "FORCE_REFRESH", True)
    assert m.hive_fetch("/farms", headers) == {"n": 2}   # refresh goes live
    assert len(calls) == 2
    monkeypatch.setattr(m, "FORCE_REFRESH", False)
    assert m.hive_fetch("/farms", headers) == {"n": 2}, "refresh write-through must refresh the cache"
    assert len(calls) == 2
    # failure: a copy inside HIVE_STALE_MAX is served, an older one raises
    def boom(url, headers, quiet=False):
        raise RuntimeError("hive down")
    monkeypatch.setattr(m, "http_json", boom)
    # age the cached copy past HIVE_TTL (120 s) so hive_fetch tries to fetch
    aged = time.time() - 600
    path = m.cache_path(f"hive:{hashlib.sha256(b'Bearer fake').hexdigest()[:8]}"
                        f"{m.HIVE}/farms")
    os.utime(path, (aged, aged))
    monkeypatch.setattr(m, "HIVE_STALE_MAX", 900)
    assert m.hive_fetch("/farms", headers) == {"n": 2}   # 600s old, under the cap
    monkeypatch.setattr(m, "HIVE_STALE_MAX", 300)
    with pytest.raises(RuntimeError):
        m.hive_fetch("/farms", headers)   # 600s old, over the cap


def test_failures_group_by_endpoint_with_count(monkeypatch):
    """An outage is one warning line per endpoint, not one per coin/worker."""
    monkeypatch.setattr(m, "_fetch_failures", [], raising=False)
    for coin in ("PRL", "EPIC", "QTC", "QUAN"):
        m.note_failure(f"benchmarks {coin}", RuntimeError("HTTP 503 Service Unavailable"))
    lines = m.attach_fetch_warnings({"mode": "summary"})["fetch_warnings"]
    assert lines == ["benchmarks: RuntimeError: HTTP 503 Service Unavailable (x4)"]


def test_stale_notes_group_by_endpoint_with_oldest_age(monkeypatch):
    monkeypatch.setattr(m, "_stale_notes", {}, raising=False)
    m.note_stale("hashrate.no/coins coin=PRL", 300)
    m.note_stale("hashrate.no/coins coin=PRL", 900)
    m.note_stale("hashrate.no/coins coin=EPIC", 500)
    out = m.attach_fetch_warnings({"mode": "summary"})["stale_warnings"]
    assert out == ["hashrate.no/coins: coin=EPIC, coin=PRL: serving 900s-old cached copy (x3)"]


def test_coin_not_found_miss_is_not_a_warning(monkeypatch):
    """'Coin not found' is a per-coin miss, not a failure: it must not put a
    warning banner on every run for an unlisted ticker."""
    monkeypatch.setattr(m, "_fetch_failures", [], raising=False)
    m.note_failure("benchmarks EPIC", m.HashrateApiError("hashrate.no error body (HTTP 200): "
                                                         '{"title": "An error occurred", "detail": "Coin not found"}'))
    assert m._fetch_failures == []
    assert "fetch_warnings" not in m.attach_fetch_warnings({"mode": "summary"})


def test_only_leading_http_403_counts_as_monitor_role():
    """The monitor-role case is a real HTTP 403 status; an error that merely
    mentions 403 in its body (a 429 note, a farm id) is still a failure."""
    assert m._ignorable_hive_error(RuntimeError("HTTP 403 Forbidden from https://example/farms/9/workers/gpus")) is True
    assert m._ignorable_hive_error(RuntimeError('HTTP 429 Too Many Requests from x\n body: {"id": 403}')) is False
    assert m._ignorable_hive_error(RuntimeError("HTTP 500 Internal Server Error from x\n body: 403 workers")) is False


def test_hive_failures_group_across_worker_urls(monkeypatch):
    """Per-worker HiveOS failures (URLs differ only by id) collapse to one line."""
    monkeypatch.setattr(m, "_fetch_failures", [], raising=False)
    for wid in ("aaa111", "bbb222", "ccc333"):
        m.note_failure(f"HiveOS /farms/1147851/workers/{wid}",
                       RuntimeError(f"HTTP 503 Service Unavailable from https://api.hiveos.farm/api/v2/farms/1147851/workers/{wid}\n body: busy"))
    out = m.attach_fetch_warnings({"mode": "summary"})["fetch_warnings"]
    assert len(out) == 1
    assert out[0].startswith("HiveOS /farms/*/workers/*: RuntimeError: HTTP 503")
    assert out[0].endswith("(x3)")
    assert "aaa111" not in out[0] and "1147851" not in out[0]


def test_hive_5xx_body_saying_no_results_is_still_recorded(monkeypatch):
    """Only a hashrate.no error body gets the coin-miss pass."""
    monkeypatch.setattr(m, "_fetch_failures", [], raising=False)
    m.note_failure("HiveOS /farms/1/workers", RuntimeError('HTTP 502 Bad Gateway from x\n body: "no results"'))
    assert len(m._fetch_failures) == 1


def test_gpus_list_endpoint_label_is_kept_distinct(monkeypatch):
    """A failed /workers/gpus farm GPU list must not merge with per-worker
    detail failures in the warning grouping."""
    monkeypatch.setattr(m, "_fetch_failures", [], raising=False)
    err = RuntimeError("HTTP 503 Service Unavailable from https://x/y")
    m.note_failure("HiveOS /farms/1147851/workers/gpus", err)
    m.note_failure("HiveOS /farms/1147851/workers/abc123", err)
    out = m.attach_fetch_warnings({"mode": "summary"})["fetch_warnings"]
    assert len(out) == 2
    assert any(line.startswith("HiveOS /farms/*/workers/gpus:") for line in out)
    assert any(line.startswith("HiveOS /farms/*/workers/*:") for line in out)
