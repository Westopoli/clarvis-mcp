"""Project aliases from config.toml [projects] (or, replacing them, the projects.toml named by CLARVIS_PROJECTS_FILE),
read at call time, or any existing absolute dir."""
import os
import tomllib
from pathlib import Path

from clarvis_mcp import config
from clarvis_mcp.errors import ClarvisError

_KEYS = ("mode", "model", "effort", "prompt")


def load() -> dict[str, dict]:
    if not os.environ.get("CLARVIS_PROJECTS_FILE"):
        return config.load().projects
    f = Path(os.environ["CLARVIS_PROJECTS_FILE"]).expanduser()
    if not f.exists():
        return {}
    try:
        data = tomllib.loads(f.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ClarvisError(f"projects file {f} is unreadable: {e}") from e
    rows = data.get("projects", {})
    return rows if isinstance(rows, dict) else {}


def _row(alias, path, entry: dict) -> dict:
    return {"alias": alias, "path": str(path), **{k: entry.get(k) for k in _KEYS}}


def resolve(project) -> dict:
    if not isinstance(project, str) or not project.strip():
        raise ClarvisError("a project (alias or absolute directory) is required")
    entry = load().get(project)
    if isinstance(entry, dict) and entry.get("path"):
        path = Path(str(entry["path"])).expanduser()
        if not path.is_dir():
            raise ClarvisError(f"project {project!r}: directory {str(path)!r} does not exist")
        return _row(project, path, entry)
    if project.startswith("/"):
        if not os.path.isdir(project):
            raise ClarvisError(f"project directory {project!r} does not exist")
        return _row(None, project, {})
    raise ClarvisError(f"unknown project {project!r}; use an alias from config.toml [projects] or an absolute directory")


def listing() -> list[dict]:
    out = []
    for alias, entry in load().items():
        if isinstance(entry, dict) and entry.get("path"):
            row = _row(alias, Path(str(entry["path"])).expanduser(), entry)
            out.append({k: v for k, v in row.items() if v is not None})
    return out
