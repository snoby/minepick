import importlib
import sys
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


def test_failed_replace_cleans_temp_file(store, env_file, monkeypatch):
    def fail(source, target):
        raise OSError("replace failed")

    monkeypatch.setattr(store.os, "replace", fail)
    with pytest.raises(OSError, match="replace failed"):
        store.apply_changes(env_file, [{"key": "FARMS", "value": "123"}])
    assert env_file.read_text() == ""
    assert list(env_file.parent.iterdir()) == [env_file]
