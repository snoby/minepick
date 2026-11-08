import importlib
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


@pytest.fixture
def store():
    return importlib.import_module("config_store")


@pytest.fixture
def env_file(tmp_path, monkeypatch):
    path = tmp_path / ".minepick.env"
    path.touch(mode=0o600)
    monkeypatch.setenv("MINEPICK_ENV", str(path))
    return path


def test_masked_secrets(store):
    assert store.masked("HASHRATE_NO_API_KEY", "secret-abcd") == "••••abcd"
    assert store.masked("HIVEOS_API_KEY", "12345678") == "••••5678"
    assert store.masked("FARMS", "123") == "123"


@pytest.mark.parametrize("key", ["HASHRATE_NO_API_KEY", "HIVEOS_API_KEY"])
@pytest.mark.parametrize("value", ["abcd", "ab", ""])
def test_short_secrets_are_fully_masked(store, key, value):
    assert store.masked(key, value) == "••••"


def test_payload_covers_all_keys_without_exposing_secrets(store, env_file):
    env_file.write_text("HASHRATE_NO_API_KEY=secret-abcd\nPOWER_COST=0.1\n")
    payload = store.config_payload(env_file)
    assert payload["file"] == str(env_file)
    assert payload["is_default"] is False
    assert [item["key"] for item in payload["keys"]] == list(store.ENV_KEYS)
    assert len(payload["keys"]) == 11
    rows = {item["key"]: item for item in payload["keys"]}
    assert rows["HASHRATE_NO_API_KEY"] == {
        "key": "HASHRATE_NO_API_KEY", "value": "••••abcd", "secret": True,
        "masked": True, "exists": True,
    }
    assert rows["HIVEOS_API_KEY"]["value"] == ""
    assert rows["HIVEOS_API_KEY"]["exists"] is False
    assert rows["POWER_COST"]["masked"] is False
    assert "secret-abcd" not in str(payload)


def test_payload_fallback_is_default(store, env_file, monkeypatch):
    monkeypatch.delenv("MINEPICK_ENV")
    assert store.config_payload(env_file)["is_default"] is True


def test_discovery_honors_explicit_path(store, env_file):
    assert store.discover_env_file() == str(env_file)


def test_read_strips_quotes_preserves_raw_comments(store, env_file):
    text = '# keep me\n\nPOWER_COST="0.15"\nFARMS=\'123\'\nFOO=bar\n'
    env_file.write_text(text)
    assert store.read_raw(env_file) == text.splitlines(keepends=True)
    assert store.read_config(env_file) == {"POWER_COST": "0.15", "FARMS": "123", "FOO": "bar"}
    assert store.parse_value('  "quoted"  ') == "quoted"


@pytest.mark.parametrize("prefix", ["", 'POWER_COST=\nPOWER_COST=""\n'])
def test_read_duplicate_known_key_uses_first_nonempty_value(store, env_file, prefix):
    env_file.write_text(prefix + "POWER_COST=0.10\n# keep first value\nPOWER_COST=0.20\n")
    assert store.read_config(env_file)["POWER_COST"] == "0.10"
    rows = {item["key"]: item for item in store.config_payload(env_file)["keys"]}
    assert rows["POWER_COST"]["value"] == "0.10"
    assert rows["POWER_COST"]["exists"] is True


def test_discovery_fallback_order(store, tmp_path, monkeypatch):
    home, repo, cwd = (tmp_path / name for name in ("home", "repo", "cwd"))
    for directory in (home, repo, cwd):
        directory.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MINEPICK_ENV", str(tmp_path / "missing"))
    monkeypatch.setattr(store, "REPO_DIR", repo)
    monkeypatch.chdir(cwd)
    assert store.discover_env_file() == ""
    for directory in (cwd, repo, home):
        path = directory / ".minepick.env"
        path.touch()
        assert store.discover_env_file() == str(path)


def test_replace_in_place_preserves_unknowns_comments_and_blanks(store, env_file):
    env_file.write_text("# cost\nPOWER_COST=0.1\n\nFOO=bar\n# end\n")
    result = store.apply_changes(env_file, [{"key": "POWER_COST", "value": "0.2"}])
    assert env_file.read_text() == "# cost\nPOWER_COST=0.2\n\nFOO=bar\n# end\n"
    assert result["POWER_COST"] == "0.2"


def test_crlf_round_trip(store, env_file):
    env_file.write_bytes(b"# cost\r\nPOWER_COST=0.1\r\n\r\nFOO=bar\r\n")
    assert store.read_raw(env_file) == ["# cost\r\n", "POWER_COST=0.1\r\n", "\r\n", "FOO=bar\r\n"]
    result = store.apply_changes(env_file, [{"key": "POWER_COST", "value": "0.2"}])
    assert result == {"POWER_COST": "0.2", "FOO": "bar"}
    assert env_file.read_bytes() == b"# cost\r\nPOWER_COST=0.2\r\n\r\nFOO=bar\r\n"


def test_value_containing_equals_is_preserved(store, env_file):
    env_file.write_text("HIVEOS_API_KEY=old=token==\n")
    assert store.read_config(env_file)["HIVEOS_API_KEY"] == "old=token=="
    result = store.apply_changes(env_file, [{"key": "HIVEOS_API_KEY", "value": "new=token=="}])
    assert result["HIVEOS_API_KEY"] == "new=token=="
    assert env_file.read_text() == "HIVEOS_API_KEY=new=token==\n"


def test_empty_values_remain_present_until_cleared(store, env_file):
    env_file.write_text("FARMS=old\nHIVEOS_API_KEY=old\n")
    result = store.apply_changes(env_file, [{"key": key, "value": ""}
                                          for key in ("FARMS", "HIVEOS_API_KEY")])
    assert result == {"FARMS": "", "HIVEOS_API_KEY": ""}
    assert env_file.read_text() == "FARMS=\nHIVEOS_API_KEY=\n"
    rows = {item["key"]: item for item in store.config_payload(env_file)["keys"]}
    for key in ("FARMS", "HIVEOS_API_KEY"):
        assert rows[key]["value"] == ""
        assert rows[key]["exists"] is True
    assert store.apply_changes(env_file, [{"key": "FARMS", "clear": True}]) == {"HIVEOS_API_KEY": ""}


def test_duplicate_key_lines_collapse_on_rewrite(store, env_file):
    env_file.write_text("# farms\nFARMS=old\nFARMS=new\n# end\n")
    store.apply_changes(env_file, [{"key": "FARMS", "value": "123"}])
    assert env_file.read_text() == "# farms\nFARMS=123\n# end\n"


def test_append_new_key_after_unterminated_line(store, env_file):
    env_file.write_text("# comment")
    store.apply_changes(env_file, [{"key": "FARMS", "value": "123"}])
    assert env_file.read_text() == "# comment\nFARMS=123\n"


def test_clear_removes_all_matching_lines_keeps_comments(store, env_file):
    env_file.write_text("# farms\nFARMS=old\n\nFARMS=new\n# end\n")
    store.apply_changes(env_file, [{"key": "FARMS", "clear": True}])
    assert env_file.read_text() == "# farms\n\n# end\n"


def test_keep_skips_secret_even_with_clear(store, env_file):
    env_file.write_text("HIVEOS_API_KEY=test-secret\n")
    store.apply_changes(env_file, [{"key": "HIVEOS_API_KEY", "keep": True, "clear": True}])
    assert store.read_config(env_file)["HIVEOS_API_KEY"] == "test-secret"


@pytest.mark.parametrize("value", ["abc", "5.0", "0", "-0.1", "nan", "inf"])
def test_invalid_cost_is_rejected_without_modifying_file(store, env_file, value):
    env_file.write_text("POWER_COST=0.1\n")
    with pytest.raises(ValueError):
        store.apply_changes(env_file, [{"key": "FARMS", "value": "new"},
                                       {"key": "POWER_COST", "value": value}])
    assert env_file.read_text() == "POWER_COST=0.1\n"


def test_unknown_key_rejected(store, env_file):
    with pytest.raises(ValueError):
        store.apply_changes(env_file, [{"key": "FOO", "value": "bar"}])


@pytest.mark.parametrize("value, expected", [(True, "1"), (False, "0"), ("yes", "1"),
    ("true", "1"), ("1", "1"), ("false", "0"), ("no", "0"), ("0", "0"), ("", "0")])
def test_toggles_normalized(store, env_file, value, expected):
    store.apply_changes(env_file, [{"key": key, "value": value} for key in ("LIVE_STATS", "OFFLINE")])
    assert store.read_config(env_file) == {"LIVE_STATS": expected, "OFFLINE": expected}


def test_atomic_replace_private_mode_no_temp_left(store, env_file, monkeypatch):
    env_file.write_text("POWER_COST=0.1\n")
    original_replace = store.os.replace
    calls = []

    def replace(source, target):
        assert Path(source).parent == env_file.parent
        assert env_file.read_text() == "POWER_COST=0.1\n"
        assert Path(source).stat().st_mode & 0o777 == 0o600
        calls.append((source, target))
        original_replace(source, target)

    monkeypatch.setattr(store.os, "replace", replace)
    store.apply_changes(env_file, [{"key": "POWER_COST", "value": "1"}])
    assert len(calls) == 1
    assert env_file.stat().st_mode & 0o777 == 0o600
    assert list(env_file.parent.iterdir()) == [env_file]


def test_concurrent_changes_serialize_validation_read_and_write(store, env_file, monkeypatch):
    env_file.write_text("FARMS=old\nCOINS=old\n")
    first_read = threading.Event()
    release_first = threading.Event()
    second_started = threading.Event()
    second_validating = threading.Event()
    original_read = store.read_raw

    def paused_read(path):
        lines = original_read(path)
        if not first_read.is_set():
            first_read.set()
            assert release_first.wait(5)
        return lines

    def second_changes():
        second_validating.set()
        yield {"key": "COINS", "value": "new"}

    def second_writer():
        second_started.set()
        return store.apply_changes(env_file, second_changes())

    monkeypatch.setattr(store, "read_raw", paused_read)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(store.apply_changes, env_file, [{"key": "FARMS", "value": "123"}])
        try:
            assert first_read.wait(5)
            second = pool.submit(second_writer)
            assert second_started.wait(5)
            assert not second_validating.wait(0.2)
        finally:
            release_first.set()
        first.result(timeout=5)
        second.result(timeout=5)
    assert store.read_config(env_file) == {"FARMS": "123", "COINS": "new"}


def test_failed_replace_cleans_temp_file(store, env_file, monkeypatch):
    def fail(source, target):
        raise OSError("replace failed")

    monkeypatch.setattr(store.os, "replace", fail)
    with pytest.raises(OSError, match="replace failed"):
        store.apply_changes(env_file, [{"key": "FARMS", "value": "123"}])
    assert env_file.read_text() == ""
    assert list(env_file.parent.iterdir()) == [env_file]
