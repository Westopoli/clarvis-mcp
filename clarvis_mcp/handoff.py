"""Handoff tools: compact_chat saves a validated markdown summary, list_handoffs and load_handoff read them back.
Files live in $CLARVIS_SUMMARIES_DIR (default <state dir>/summaries), dir 0700, files 0600, newest 20 kept."""
import json
import os
import re
import subprocess
import time
import unicodedata
from pathlib import Path

from clarvis_mcp import audit, config, tools_read
from clarvis_mcp.errors import ClarvisError

_KEEP = 20
_MAX_ITEM = 2000
_MAX_TOTAL = 40000
_FACT_AUDIT_LINES = 30
_TOKEN = re.compile(r"[A-Za-z0-9_-]{32,}")


def _dir() -> Path:
    return Path(os.environ.get("CLARVIS_SUMMARIES_DIR") or config.state_dir() / "summaries").expanduser()


def _passphrase() -> str:
    try:
        return config.passphrase_file().read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _check_text(label: str, text, secret: str) -> str:
    if not isinstance(text, str):
        raise ClarvisError(f"{label} must be a string")
    if len(text) > _MAX_ITEM:
        raise ClarvisError(f"{label} is longer than {_MAX_ITEM} characters; shorten it")
    if any(unicodedata.category(c) == "Cc" and c != "\n" for c in text):
        raise ClarvisError(f"{label} contains control characters")
    if secret and secret in text:
        raise ClarvisError(f"{label} contains the passphrase; it is never saved")
    if _TOKEN.search(text):
        raise ClarvisError(f"{label} contains a token-like string of 32 or more characters; remove it")
    return text


def _validate(goal, recap, lists: dict) -> None:
    secret = _passphrase()
    for label, text in (("goal", goal), ("recap", recap)):
        if not _check_text(label, text, secret).strip():
            raise ClarvisError(f"{label} must not be empty")
    total = len(goal) + len(recap)
    for label, items in lists.items():
        if not isinstance(items, list):
            raise ClarvisError(f"{label} must be a list of strings")
        for item in items:
            total += len(_check_text(f"an item of {label}", item, secret))
    if total > _MAX_TOTAL:
        raise ClarvisError(f"summary is {total} characters, over the {_MAX_TOTAL} limit; shorten it")


def _slug(goal: str) -> str:
    ascii_goal = unicodedata.normalize("NFKD", goal).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_goal.lower()).strip("-")[:40].strip("-") or "handoff"


async def _facts(source) -> str:
    from clarvis_mcp import server  # lazy: server imports this module
    try:
        rows = [f"- tab {r['index']} {r['name']}: "
                + (f"mode={r['mode']} state={r['state']} draft={'yes' if r['draft'] else 'no'}"
                   if r["is_claude"] else "not claude")
                for r in await tools_read.roster() if "hidden" not in r]
    except ClarvisError as e:
        rows = [f"- roster unavailable: {e}"]
    repo = Path(__file__).resolve().parent.parent
    sha = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short=7", "HEAD"],
                         capture_output=True, text=True).stdout.strip() or "unknown"
    lines = []
    try:
        for raw in audit._path().read_text(encoding="utf-8").splitlines():
            try:
                lines.append(json.loads(raw))
            except ValueError:
                pass
    except OSError:
        pass
    if source is not None:
        lines = [l for l in lines if l.get("source") == source]
    quoted = [f"- {l.get('time')} {l.get('tool')} tab={l.get('tab')}"
              + (" (refused)" if "refused" in str(l.get("result")) else "")
              for l in lines[-_FACT_AUDIT_LINES:]]
    scope = "all sources" if source is None else f"this chat ({source})"
    return "\n".join(["Tabs:", *rows, "", f"clarvis-mcp: {len(server._TOOLS)} tools, git {sha}", "",
                      f"Last {_FACT_AUDIT_LINES} acting calls, {scope}:", *(quoted or ["- none"])])


def _bullets(items: list) -> str:
    return "\n".join("- " + item.replace("\n", "\n  ") for item in items) or "(none)"


def _mds(d: Path) -> list[Path]:
    """Regular *.md files in d, newest first."""
    if not d.is_dir():
        return []
    files = [p for p in d.glob("*.md") if p.is_file() and not p.is_symlink()]
    return sorted(files, key=lambda p: (p.stat().st_mtime_ns, p.name), reverse=True)


async def compact_chat(goal: str, decisions: list[str], open_items: list[str], tab_notes: list[str], bugs: list[str],
                       recap: str, source: str | None = None) -> dict:
    lists = {"decisions": decisions, "open_items": open_items, "tab_notes": tab_notes, "bugs": bugs}
    _validate(goal, recap, lists)
    audit.ensure_writable()
    md = "\n\n".join([
        "# Handoff",
        f"## Goal and current state\n\n{goal.strip()}",
        f"## Decisions\n\n{_bullets(decisions)}",
        f"## Open items and pending approvals\n\n{_bullets(open_items)}",
        f"## What each tab is doing\n\n{_bullets(tab_notes)}",
        f"## Known bugs\n\n{_bullets(bugs)}",
        f"## Facts at save time\n\n{await _facts(source)}",
    ]) + "\n"
    d = _dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    d.chmod(0o700)
    stem = f"{time.strftime('%Y-%m-%d-%H%M')}-{_slug(goal)}"
    n = 1
    while True:
        path = d / (f"{stem}.md" if n == 1 else f"{stem}-{n}.md")
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            break
        except FileExistsError:
            n += 1
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(md)
    for old in _mds(d)[_KEEP:]:
        old.unlink()
    size = path.stat().st_size
    audit.record("compact_chat", None, {}, {"path": str(path), "bytes": size}, source)
    return {"path": str(path), "bytes": size, "sections": 5, "recap": recap}


def list_handoffs() -> list[dict]:
    return [{"name": p.name, "bytes": p.stat().st_size,
             "modified": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(p.stat().st_mtime))}
            for p in _mds(_dir())]


def load_handoff(name: str = "latest", offset: int = 0, limit: int = 8000) -> dict:
    for label, v, low in (("offset", offset, 0), ("limit", limit, 1)):
        if isinstance(v, bool) or not isinstance(v, int) or v < low:
            raise ClarvisError(f"{label} must be an integer >= {low}")
    d = _dir()
    if name == "latest":
        files = _mds(d)
        if not files:
            raise ClarvisError("no handoffs saved")
        path = files[0]
    else:
        if (not isinstance(name, str) or not name.endswith(".md")
                or any(c in name for c in "/\\\x00")):
            raise ClarvisError("name must be a bare .md file name from list_handoffs")
        path = d / name
        if path.is_symlink() or not path.is_file():
            raise ClarvisError(f"no handoff named {name!r}")
    text = path.read_bytes().decode("utf-8")
    end = min(offset + limit, len(text))
    return {"name": path.name, "text": text[offset:end], "offset": offset, "next_offset": end,
            "has_more": end < len(text), "total": len(text)}
