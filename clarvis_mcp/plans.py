"""read_plan: the tab's latest plan_mode attachment in its session JSONL, only under <claude home>/plans."""
import json
import os
import re
import subprocess
from pathlib import Path

from clarvis_mcp import allow
from clarvis_mcp.errors import ClarvisError
from clarvis_mcp.identity import is_claude_pane

_SID = re.compile(r"[\w-]+")


def claude_home() -> Path:
    return Path(os.environ.get("CLARVIS_CLAUDE_HOME") or "~/.claude").expanduser()


def _pids(w) -> list[int]:
    pids = [w.pane_pid]
    r = subprocess.run(["ps", "--ppid", str(w.pane_pid), "-o", "pid="], capture_output=True, text=True, check=False)
    return pids + [int(x) for x in r.stdout.split()]


def _session_id(w) -> str:
    for pid in _pids(w):
        f = claude_home() / "sessions" / f"{pid}.json"
        if f.is_file():
            try:
                sid = json.loads(f.read_text(encoding="utf-8")).get("sessionId")
            except (OSError, ValueError):
                continue
            if isinstance(sid, str) and _SID.fullmatch(sid):
                return sid
    raise ClarvisError(f"tab {w.index}: no session registry entry; cannot find its session")


def _latest_plan_path(jsonl: Path) -> str | None:
    found = None
    for line in jsonl.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            att = json.loads(line).get("attachment")
        except (ValueError, AttributeError):
            continue
        if isinstance(att, dict) and att.get("type") == "plan_mode" and isinstance(att.get("planFilePath"), str):
            found = att["planFilePath"]
    return found


async def read_plan(tab: int | str) -> dict:
    w = await allow.window(tab)
    if not is_claude_pane(w):
        raise ClarvisError(f"tab {w.index} ({w.name}) is not a Claude pane")
    sid = _session_id(w)
    files = sorted((claude_home() / "projects").glob(f"*/{sid}.jsonl"))
    if not files:
        raise ClarvisError(f"tab {w.index}: no session transcript yet; no plan")
    path = _latest_plan_path(files[0])
    if path is None:
        raise ClarvisError(f"tab {w.index}: no plan in this session")
    root = (claude_home() / "plans").resolve()
    real = Path(path).resolve()
    if root not in real.parents:
        raise ClarvisError(f"tab {w.index}: plan file is outside the plans directory; refused")
    if not real.is_file():
        raise ClarvisError(f"tab {w.index}: plan file is gone")
    return {"path": path, "text": real.read_text(encoding="utf-8", errors="replace")}
