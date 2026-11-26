"""Local artifact registry (CLARVIS_ARTIFACTS_FILE). Source files: regular, under $HOME, no symlinks."""
import json
import os
import time
import uuid
from pathlib import Path

from clarvis_mcp import config
from clarvis_mcp.errors import ClarvisError

CAP = 20000


def _file() -> Path:
    return Path(os.environ.get("CLARVIS_ARTIFACTS_FILE") or config.config_dir() / "artifacts.json").expanduser()


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _save(rows: list[dict]) -> None:
    f = _file()
    f.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as h:
        json.dump(rows, h, indent=1)
    f.chmod(0o600)


def _load() -> list[dict]:
    f = _file()
    if not f.exists():
        return []
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ClarvisError(f"artifact registry {f} is unreadable: {e}") from e


def _check_source(source_path: str) -> Path:
    home = Path(os.path.normpath(os.path.expanduser("~")))
    p = Path(os.path.normpath(source_path))
    if not p.is_absolute() or home not in p.parents:
        raise ClarvisError(f"source {source_path!r} must be a file under {home}")
    cur = home
    for part in p.relative_to(home).parts:
        cur = cur / part
        if cur.is_symlink():
            raise ClarvisError(f"source {source_path!r} passes through a symlink; refused")
    if not p.is_file():
        raise ClarvisError(f"source {source_path!r} is not an existing regular file")
    return p


def register_artifact(url: str, title: str, source_path: str | None, description: str) -> dict:
    if not isinstance(url, str) or not url.strip() or not isinstance(title, str) or not title.strip():
        raise ClarvisError("url and title are required")
    if source_path:
        _check_source(source_path)
    rows = _load()
    row = {"id": uuid.uuid4().hex[:8], "url": url, "title": title, "source_path": source_path or None,
           "updated": _now(), "description": description or ""}
    _save(rows + [row])
    return {"id": row["id"]}


def list_artifacts() -> list[dict]:
    return _load()


def read_artifact(id: str) -> dict:
    row = next((r for r in _load() if r["id"] == id), None)
    if row is None:
        raise ClarvisError(f"no artifact {id!r}")
    text = ""
    if row.get("source_path"):
        p = _check_source(row["source_path"])
        with open(p, encoding="utf-8", errors="replace") as h:
            text = h.read(CAP)
    return {"id": row["id"], "url": row["url"], "title": row["title"],
            "description": row["description"], "text": text}
