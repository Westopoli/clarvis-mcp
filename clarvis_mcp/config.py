"""Directories and config.toml, resolved at call time (DESIGN 'Release setup'). Env beats the file."""
import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from clarvis_mcp.errors import ClarvisError

_TOP = {"public_url": str, "host": str, "port": int, "tmux_session": str}
_PROJECT_KEYS = ("path", "mode", "model", "effort", "prompt")
# DESIGN 'Security posture': [limits] keys and defaults, [confirm] keys and types.
LIMITS = {"per_address": 5, "global": 20, "window_seconds": 900, "lockout_seconds": 900,
          "access_token_seconds": 900, "refresh_token_days": 30}
_CONFIRM = {"bypass_tabs": bool}
_ENV = {"public_url": "CLARVIS_PUBLIC_URL", "host": "CLARVIS_HOST", "port": "CLARVIS_PORT",
        "tmux_session": "CLARVIS_TMUX_SESSION"}


def _xdg(var: str, fallback: str) -> Path:
    return Path(os.environ.get(var) or Path.home() / fallback) / "clarvis-mcp"


def config_dir() -> Path:
    return Path(os.environ["CLARVIS_CONFIG_DIR"]) if os.environ.get("CLARVIS_CONFIG_DIR") \
        else _xdg("XDG_CONFIG_HOME", ".config")


def state_dir() -> Path:
    return Path(os.environ["CLARVIS_STATE_DIR"]) if os.environ.get("CLARVIS_STATE_DIR") \
        else _xdg("XDG_STATE_HOME", ".local/state")


def passphrase_file() -> Path:
    return Path(os.environ.get("CLARVIS_PASSPHRASE_FILE") or config_dir() / "passphrase").expanduser()


@dataclass(frozen=True)
class Config:
    public_url: str | None = None
    host: str = "127.0.0.1"
    port: int = 8766
    tmux_session: str = "main"
    projects: dict = field(default_factory=dict)
    allow_tabs: tuple = ()  # window names or fnmatch globs
    allow_dirs: tuple = ()  # `~` expanded, not resolved
    limits: dict = field(default_factory=lambda: dict(LIMITS))
    bypass_tabs: bool = False


def _check_type(key: str, value, typ) -> None:
    if not isinstance(value, typ) or isinstance(value, bool):
        raise ClarvisError(f"config.toml: {key} must be a {typ.__name__}, not {value!r}")


def _projects(rows) -> dict:
    if not isinstance(rows, dict):
        raise ClarvisError("config.toml: projects must be a table of [projects.<alias>] tables")
    for alias, entry in rows.items():
        if not isinstance(entry, dict):
            raise ClarvisError(f"config.toml: projects.{alias} must be a table")
        for k, v in entry.items():
            if k not in _PROJECT_KEYS:
                raise ClarvisError(f"config.toml: unknown key {k!r} in [projects.{alias}] "
                                   f"(known: {', '.join(_PROJECT_KEYS)})")
            _check_type(f"projects.{alias}.{k}", v, str)
    return rows


def _table(name: str, rows, known) -> dict:
    if not isinstance(rows, dict):
        raise ClarvisError(f"config.toml: {name} must be a table")
    for k in rows:
        if k not in known:
            raise ClarvisError(f"config.toml: unknown key {k!r} in [{name}] (known: {', '.join(known)})")
    return rows


def _allow(rows) -> dict:
    out = {}
    for k, v in _table("allow", rows, ("tabs", "dirs")).items():
        if k == "tabs" and isinstance(v, list) and any(type(x) is int or str(x).strip().isdigit() for x in v):
            raise ClarvisError("config.toml: allow.tabs holds a bare window index; indexes shift, use window names")
        if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
            raise ClarvisError(f"config.toml: allow.{k} must be a list of strings, not {v!r}")
        out[f"allow_{k}"] = tuple(os.path.expanduser(x) for x in v) if k == "dirs" else tuple(v)
    return out


def _limits(rows) -> dict:
    for k, v in _table("limits", rows, LIMITS).items():
        _check_type(f"limits.{k}", v, int)
        if v < 1:
            raise ClarvisError(f"config.toml: limits.{k} must be at least 1, not {v!r}")
    return {"limits": {**LIMITS, **rows}}


def _confirm(rows) -> dict:
    for k, v in _table("confirm", rows, _CONFIRM).items():
        if not isinstance(v, bool):
            raise ClarvisError(f"config.toml: confirm.{k} must be true or false, not {v!r}")
    return {"bypass_tabs": rows.get("bypass_tabs", False)}


_TABLES = {"allow": _allow, "limits": _limits, "confirm": _confirm}


def load() -> Config:
    f = config_dir() / "config.toml"
    try:
        data = tomllib.loads(f.read_text(encoding="utf-8")) if f.exists() else {}
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ClarvisError(f"config file {f} is unreadable: {e}") from e
    values = {}
    for k, v in data.items():
        if k == "projects":
            values[k] = _projects(v)
        elif k in _TABLES:
            values.update(_TABLES[k](v))
        elif k in _TOP:
            _check_type(k, v, _TOP[k])
            values[k] = v
        else:
            raise ClarvisError(f"config.toml: unknown key {k!r} (known: {', '.join([*_TOP, 'projects', *_TABLES])})")
    for k, var in _ENV.items():
        if os.environ.get(var):
            values[k] = os.environ[var]
    if isinstance(values.get("port"), str):
        try:
            values["port"] = int(values["port"])
        except ValueError:
            raise ClarvisError(f"CLARVIS_PORT must be an integer, not {values['port']!r}") from None
    return Config(**values)
