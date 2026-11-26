"""Append-only JSONL audit of every acting call, refusals included."""
import contextvars
import json
import os
import time
from pathlib import Path

from clarvis_mcp import config
from clarvis_mcp.errors import ClarvisError


def _path() -> Path:
    return Path(os.environ.get("CLARVIS_AUDIT_PATH") or config.state_dir() / "audit.jsonl").expanduser()


def ensure_writable() -> None:
    """Fail closed before an act: the audit file must be creatable and appendable."""
    path = _path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.open("a", encoding="utf-8").close()
    except OSError as e:
        raise ClarvisError(f"audit log {path} is not writable: {e}") from e


current_source: contextvars.ContextVar = contextvars.ContextVar("clarvis_source", default=None)


def record(tool: str, tab, args: dict, result, source: str | None = None) -> None:
    """`source` names the chat that acted: the caller's, else the MCP session of this request, else $CLARVIS_AUDIT_SOURCE, else "local"."""
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    line = {"tool": tool, "tab": tab, "args": args, "result": result,
            "source": source or current_source.get() or os.environ.get("CLARVIS_AUDIT_SOURCE") or "local",
            "time": time.strftime("%Y-%m-%dT%H:%M:%S%z")}
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(line, default=str) + "\n")
