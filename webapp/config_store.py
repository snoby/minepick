"""Read and edit minepick env files without importing the CLI."""

import os
import tempfile
import threading
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
ENV_KEYS = (
    "HASHRATE_NO_API_KEY", "HIVEOS_API_KEY", "POWER_COST", "FARMS",
    "MODEL_ALIASES", "COINS", "OVERRIDES", "LIVE_STATS", "OFFLINE",
    "OCTOMINERS", "LOCAL_COINS_FILE",
)
SECRET_KEYS = {"HASHRATE_NO_API_KEY", "HIVEOS_API_KEY"}
_WRITE_LOCK = threading.Lock()


def discover_env_file() -> str:
    """Find the first existing env file in configured discovery order."""
    candidates = [os.environ.get("MINEPICK_ENV"), Path.home() / ".minepick.env",
                  REPO_DIR / ".minepick.env", Path.cwd() / ".minepick.env"]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    return ""


def read_raw(path) -> list[str]:
    """Read raw lines with original endings, or return an empty list if absent."""
    try:
        with open(path, encoding="utf-8", newline="") as stream:
            return stream.readlines()
    except FileNotFoundError:
        return []


def parse_value(v) -> str:
    """Strip surrounding whitespace and quotes from an env value."""
    return v.strip().strip("'\"")


def read_config(path) -> dict:
    """Read known keys with CLI first-nonempty precedence; retain unknown keys."""
    config = {}
    for line in read_raw(path):
        stripped = line.strip()
        if stripped and not stripped.startswith("#") and "=" in stripped:
            key, value = stripped.split("=", 1)
            key = key.strip()
            if key in ENV_KEYS and config.get(key):
                continue
            config[key] = parse_value(value)
    return config


def masked(key, value) -> str:
    """Mask secrets, exposing a suffix only for values longer than four characters."""
    if key in SECRET_KEYS:
        return "••••" if len(value) <= 4 else f"••••{value[-4:]}"
    return value


def apply_changes(path, changes) -> dict:
    """Serialize validation and atomic replacement of a private env file."""
    with _WRITE_LOCK:
        updates = {}
        for change in changes:
            key = change["key"]
            if key not in ENV_KEYS:
                raise ValueError(f"Unknown config key: {key}")
            if change.get("keep"):
                continue
            if change.get("clear"):
                updates[key] = None
                continue
            value = change.get("value")
            if value is None:
                raise ValueError(f"Missing value for {key}")
            if key in {"LIVE_STATS", "OFFLINE"}:
                enabled = value.strip().lower() not in {"", "0", "false", "no", "off"} if isinstance(value, str) else bool(value)
                value = "1" if enabled else "0"
            else:
                value = str(value)
            if "\n" in value or "\r" in value:
                raise ValueError(f"Multiline value not allowed for {key}")
            if key == "POWER_COST":
                try:
                    valid = 0 < float(value) <= 1
                except ValueError:
                    valid = False
                if not valid:
                    raise ValueError("POWER_COST must be a number in (0, 1]")
            updates[key] = value

        lines = read_raw(path)
        rewritten = []
        seen = set()
        for line in lines:
            stripped = line.strip()
            key = stripped.split("=", 1)[0].strip() if "=" in stripped and not stripped.startswith("#") else None
            if key not in updates:
                rewritten.append(line)
            elif updates[key] is not None and key not in seen:
                # Keep only the first definition when rewriting a duplicated key.
                ending = "\r\n" if line.endswith("\r\n") else "\n" if line.endswith("\n") else ""
                rewritten.append(f"{key}={updates[key]}{ending}")
            seen.add(key)
        for key, value in updates.items():
            if key not in seen and value is not None:
                if rewritten and not rewritten[-1].endswith(("\n", "\r")):
                    rewritten[-1] += "\n"
                rewritten.append(f"{key}={value}\n")

        target = Path(path).resolve()
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="",
                                             dir=target.parent, prefix=f".{target.name}.",
                                             suffix=".tmp", delete=False) as stream:
                temporary = Path(stream.name)
                os.fchmod(stream.fileno(), 0o600)
                stream.writelines(rewritten)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, target)
            os.chmod(target, 0o600)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return read_config(target)


def config_payload(path) -> dict:
    """Build editor metadata and values without exposing complete secrets."""
    config = read_config(path)
    explicit = os.environ.get("MINEPICK_ENV")
    is_explicit = bool(explicit and path and Path(explicit).resolve() == Path(path).resolve())
    return {
        "file": str(Path(path).resolve()) if path else "",
        "is_default": not is_explicit,
        "keys": [
            {"key": key, "value": masked(key, config[key]) if config.get(key) else "",
             "secret": key in SECRET_KEYS, "masked": key in SECRET_KEYS,
             "exists": key in config}
            for key in ENV_KEYS
        ],
    }
