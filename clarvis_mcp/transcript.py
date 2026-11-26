"""read_transcript: a tab's conversation, read-only, from its session JSONL under <claude home>/projects."""
import asyncio
import json
import re
from pathlib import Path

from clarvis_mcp import allow
from clarvis_mcp.errors import ClarvisError
from clarvis_mcp.identity import is_claude_pane
from clarvis_mcp.plans import _SID, _session_id, claude_home

_CMD_NAME = re.compile(r"<command-name>\s*/?(.*?)\s*</command-name>", re.S)
_CMD_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
_MSG_CAP, _PAGE_CAP, _HOPS = 4000, 40000, 20


def _find(sid: str) -> Path | None:
    """The session's JSONL, only if it is a file that really lies under projects/."""
    root = (claude_home() / "projects").resolve()
    for p in sorted((claude_home() / "projects").glob(f"*/{sid}.jsonl")):
        real = p.resolve()
        if root in real.parents and real.is_file():
            return real
    return None


def _result_text(content) -> str:
    if isinstance(content, list):
        return "\n".join(b["text"] for b in content if isinstance(b, dict) and isinstance(b.get("text"), str))
    return content if isinstance(content, str) else ""


def _entries(obj: dict, include_tools: bool) -> list[tuple[str, str, str]]:
    """(role, time, text) entries of one user/assistant record, in order; [] if it is not a message."""
    msg = obj.get("message")
    if obj.get("type") not in ("user", "assistant") or obj.get("isSidechain") or obj.get("isMeta") \
            or not isinstance(msg, dict):
        return []
    role, when, content = obj["type"], str(obj.get("timestamp") or ""), msg.get("content")
    out, parts = [], []

    def text(t):
        if t.startswith("<local-command-caveat>"):
            return
        m = _CMD_NAME.search(t)
        if m:
            args = (_CMD_ARGS.search(t) or [None, ""])[1].strip()
            t = f"/{m[1]}" + (f" {args}" if args else "")
        parts.append(t)

    def flush():
        t = "\n".join(parts)
        parts.clear()
        if t.strip():
            out.append((role, when, t))

    for b in [content] if isinstance(content, str) else content if isinstance(content, list) else []:
        if isinstance(b, str):
            text(b)
        elif not isinstance(b, dict):
            continue
        elif b.get("type") == "text" and isinstance(b.get("text"), str):
            text(b["text"])
        elif include_tools and b.get("type") == "tool_use":
            flush()
            inp = json.dumps(b.get("input"), ensure_ascii=False, separators=(",", ":"))
            out.append((role, when, f"[tool: {b.get('name')}] {inp[:300]}"))
        elif include_tools and b.get("type") == "tool_result":
            flush()
            out.append((role, when, f"[result] {_result_text(b.get('content'))[:500]}"))
    flush()
    return out


def _scan(path: Path, include_tools: bool, want: bool):
    """-> (entries, id of the session this one was /clear-ed from or None); entries only if `want`."""
    entries, prev = [], None
    try:
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                derived = prev is None and '"derived-from"' in line
                if not (want or derived):
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                if derived and obj.get("type") == "derived-from" and isinstance(obj.get("sessions"), list):
                    for s in obj["sessions"]:
                        if isinstance(s, dict) and s.get("type") == "claude_code_session" and s.get("via") == "clear" \
                                and isinstance(s.get("id"), str) and _SID.fullmatch(s["id"]):
                            prev = s["id"]
                            break
                if want:
                    entries += _entries(obj, include_tools)
    except OSError as e:
        raise ClarvisError(f"cannot read the session transcript: {e.strerror or e}") from None
    return entries, prev


def _load(sid: str, include_tools: bool, include_cleared: bool):
    """-> (items oldest first as (role, time, text, boundary-before-id), previous session ids nearest first)."""
    path, cur, seen, chain = _find(sid), sid, {sid}, []
    if path is None:
        raise ClarvisError(f"session {sid} has no transcript under projects/ yet")
    while True:
        entries, prev = _scan(path, include_tools, cur == sid or include_cleared)
        chain.append((cur, entries))
        if prev is None or prev in seen or len(chain) > _HOPS:
            break
        seen.add(prev)
        path = _find(prev)
        if path is None:
            break
        cur = prev
    previous = [c[0] for c in chain[1:]]
    items, before = [], None
    for s, es in reversed(chain if include_cleared else chain[:1]):
        items += [(*e, before if i == 0 else None) for i, e in enumerate(es)]
        before = s
    return items, previous


async def read_transcript(tab: int | str, offset: int = 0, limit: int = 50, include_tools: bool = False,
                          search: str | None = None, include_cleared: bool = False) -> dict:
    for name, v in (("offset", offset), ("limit", limit)):
        if not isinstance(v, int) or isinstance(v, bool):
            raise ClarvisError(f"{name} must be an integer")
    if not 1 <= limit <= 200:
        raise ClarvisError("limit must be between 1 and 200")
    if search is not None and (not isinstance(search, str) or not search):
        raise ClarvisError("search must be a non-empty string (leave it out for no search)")
    w = await allow.window(tab)
    if not is_claude_pane(w):
        raise ClarvisError(f"tab {w.index} ({w.name}) is not a Claude pane")
    sid = _session_id(w)
    items, previous = await asyncio.to_thread(_load, sid, bool(include_tools), bool(include_cleared))
    out = {"session_id": sid, "previous_sessions": previous}
    pick = range(len(items))
    if search is not None:
        q = search.lower()
        hits = {i for i, it in enumerate(items) if q in it[2].lower()}
        pick = sorted(hits | {j for i in hits for j in (i - 1, i + 1) if 0 <= j < len(items)})
        out["matches"] = len(hits)
    total = len(pick)
    start = max(0, total + offset) if offset < 0 else offset
    msgs, pieces, body = [], [], 0
    for i in pick[start:start + limit]:
        role, when, t, before = items[i]
        if len(t) > _MSG_CAP:
            t = f"{t[:_MSG_CAP]}\n[truncated, {len(t) - _MSG_CAP} more chars]"
        m = {"n": i, "role": role, "time": when, "text": t}
        if search is not None and i not in hits:
            m["context"] = True
        msgs.append(m)
        if before:
            pieces.append(f"--- /clear boundary: previous session {before} ---")
        pieces.append(f"#{i} {role} {when}\n{t}")
        body += len(t)
        if body > _PAGE_CAP:
            break
    more = start + len(msgs) < total
    out.update(messages=msgs, text="\n\n".join(pieces), total=total, offset=start, has_more=more,
               next_offset=start + len(msgs) if more else None)
    return out
