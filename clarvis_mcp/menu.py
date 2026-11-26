"""Parse an AskUserQuestion menu from a Claude Code pane (DESIGN.md "Question menus", real fixtures
tests/fixtures/menu_*). The menu replaces the input box: tab header row, question, numbered rows (each with a
description line), a rule, then "Chat about this"; a multi-select question has an unnumbered "Submit" row. The
review step lists the answers and offers "1. Submit answers" / "2. Cancel". Anything else is not a menu."""
import re

from clarvis_mcp import identity, pane, tmux
from clarvis_mcp.errors import ClarvisError

_CELL = re.compile(r"([☐☒✔])\s(.+?)(?=\s+[☐☒✔]\s|\s*$)")
_ROW = re.compile(r"^(❯| ) (\d+)\.\s+(\S.*)$")
_CHECK = re.compile(r"^\[( |✔)\]\s*(.*)$")
_REVIEW = "Review your answers"
_FOOTER = "Enter to "
_BARE = re.compile(r"^[☐☒]\s\S")
_BG = re.compile(r"\x1b\[48;[0-9;]*m")


def _lines(plain: str) -> list[str]:
    return [l.replace("\xa0", " ").rstrip() for l in plain.splitlines()]


def _header(lines: list[str]) -> int | None:
    """The tab bar of a multi-question menu, or the bare `☐ Title` row (under a rule) of a one-question single-select."""
    for i in range(len(lines) - 1, -1, -1):
        s = lines[i].strip()
        if s.startswith("←") and "Submit" in s and re.search(r"[☐☒]|✔ Submit", s):
            return i
        if _BARE.match(s) and len(_CELL.findall(s)) == 1 and i and pane._is_rule(lines[i - 1]):
            return i
    return None


def _tabs(head: str, styled: str) -> tuple[list[dict], int | None]:
    """Question tabs (the Submit tab is not listed) and the index of the active one (len(tabs) = Submit)."""
    flat = head.replace("←", " ").replace("→", " ")
    cells = list(_CELL.finditer(flat))
    tabs = [{"name": c.group(2).strip(), "answered": c.group(1) == "☒"} for c in cells if c.group(1) != "✔"]
    current = None
    for raw in reversed(styled.replace("\xa0", " ").splitlines()):
        if pane.strip_ansi(raw).rstrip() == head and (bg := _BG.search(raw)):
            off = len(pane.strip_ansi(raw[: bg.start()]))
            current = next((i for i, c in enumerate(cells) if c.start() >= off), None)
            break
    return tabs, current


def parse_menu(plain: str, styled: str) -> dict | None:
    lines = _lines(plain)
    h = _header(lines)
    if h is None:
        return None
    bare = not lines[h].strip().startswith("←")
    tabs, current = _tabs(lines[h], styled)
    if bare:
        current = 0
    body = []
    for l in lines[h + 1 :]:
        if l.lstrip().startswith(_FOOTER):
            break
        if l.strip():
            body.append(l)
    review = bool(body) and body[0].strip() == _REVIEW
    entries, question = [], []  # entries: ("row", cur, n, rest) | ("rule",) | ("text", cur, stripped)
    for l in body[1:] if review else body:
        if pane._is_rule(l):
            entries.append(("rule",))
        elif m := _ROW.match(l):
            entries.append(("row", m.group(1) == "❯", int(m.group(2)), m.group(3)))
        elif entries:
            entries.append(("text", l.startswith("❯"), l.lstrip("❯").strip()))
        elif not review:
            question.append(l.strip().removeprefix("│").strip())
    rows = []
    multi = False
    for i, e in enumerate(entries):
        if e[0] == "row":
            box = _CHECK.match(e[3])
            multi = multi or bool(box)
            label, checked = (box.group(2), box.group(1) == "✔") if box else (e[3], False)
            rows.append({"n": e[2], "label": label.strip(), "description": "", "checked": checked,
                         "cursor": e[1], "kind": "chat" if label.strip() == "Chat about this" else "option"})
        elif e[0] == "text" and rows:
            last = i + 1 == len(entries) or entries[i + 1][0] == "rule"
            if multi and e[2] == "Submit" and last:
                rows.append({"n": None, "label": "Submit", "description": "", "checked": False,
                             "cursor": e[1], "kind": "submit"})
            else:
                rows[-1]["description"] = f"{rows[-1]['description']} {e[2]}".strip()
    if not rows or sum(r["cursor"] for r in rows) != 1:
        return None
    if not review:
        opts = [r for r in rows if r["n"] is not None and r["kind"] == "option"]
        tail = opts[-1] if opts else None
        if tail and (tail["label"].startswith("Type something") or (
                len(opts) > 1 and not tail["description"] and all(o["description"] for o in opts[:-1]))):
            tail["kind"] = "free_text"
    return {"question": _REVIEW if review else " ".join(question), "step": "review" if review else "question",
            "multi_select": multi, "tabs": tabs, "current": len(tabs) if review else current, "options": rows,
            "single_question": bare}


def footer_line(plain: str) -> str | None:
    """The screen row holding both "Enter to select" and "Esc to cancel" (a question menu's footer), else None."""
    return next((l.strip() for l in _lines(plain) if "Enter to select" in l and "Esc to cancel" in l), None)


def unparsed(plain: str, styled: str) -> dict | None:
    """A question menu parse_menu cannot read (footer on screen, no input box): {"unparsed": True, "footer": row}."""
    if (footer := footer_line(plain)) and parse_menu(plain, styled) is None and not pane.parse_input_box(styled).recognised:
        return {"unparsed": True, "footer": footer}
    return None


def screen_text(plain: str) -> str:
    """The menu part of a screen as plain text (header row excluded, rules and blank runs dropped)."""
    lines = _lines(plain)
    h = _header(lines)
    out = []
    for l in lines[(h or -1) + 1 :]:
        if pane._is_rule(l) or (not l.strip() and (not out or not out[-1])):
            continue
        out.append(l)
    while out and not out[-1]:
        out.pop()
    return "\n".join(out)


async def read(window) -> tuple[str, dict | None]:
    """(styled capture, menu or None) of a Claude pane; refuses a pane that is not Claude."""
    if not identity.is_claude_pane(window):
        raise ClarvisError(f"tab {window.index} ({window.name}) is not a Claude pane")
    styled = await tmux.capture_styled(window.index)
    return styled, parse_menu(pane.strip_ansi(styled), styled)
