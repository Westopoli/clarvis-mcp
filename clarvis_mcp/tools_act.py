"""Acting tools. Each: resolve tab, take the tab lock, refuse non-Claude / unknown layout, act,
verify, and write one audit line (refusals included). Refusals send no key."""
import asyncio
import os
import re
import secrets
import time
from pathlib import Path

from clarvis_mcp import allow, audit, config, menu, modes, pane, tmux
from clarvis_mcp.errors import ClarvisError

ALLOWED_KEYS = tmux.ALLOWED_KEYS
_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
_MODEL_ARG = re.compile(r"[A-Za-z0-9._\[\]-]+")
_FREE_ARG = re.compile(r"[\w .,:'\"?!/@#()+=-]*")
_MAX_ARGS = 500
_VERIFY_SECONDS = 2.0
_CONFIRM_SECONDS = 120
# Answering a question menu is not command input, and the menu hides the mode line: never held for confirmation.
_CONFIRM_EXEMPT = ("menu_next", "menu_submit")
_pending: dict[str, dict] = {}  # confirmation code -> held call (DESIGN 'Bypass confirm'); memory only


async def _needs_confirmation(tool: str, w) -> bool:
    """[confirm] bypass_tabs is on and the tab's mode line reads bypass (choose_option on a question menu exempt)."""
    if tool in _CONFIRM_EXEMPT or not config.load().bypass_tabs:
        return False
    styled = await tmux.capture_styled(w.index)
    if menu.parse_menu(pane.strip_ansi(styled), styled):
        return False
    box = pane.parse_input_box(styled)
    return box.recognised and modes.normalize_mode(box.mode_line) == "bypass"


def _hold(tool: str, w, args: dict, body) -> dict:
    """Store the call (its body closure holds every argument) for confirm_action; nothing is sent."""
    t = time.monotonic()
    for c in [c for c, p in _pending.items() if p["expires"] < t]:
        del _pending[c]
    code = f"{secrets.randbelow(1_000_000):06d}"
    while code in _pending:
        code = f"{secrets.randbelow(1_000_000):06d}"
    _pending[code] = {"tool": tool, "tab": w.index, "window_id": w.window_id, "args": args, "body": body,
                      "source": audit.current_source.get(), "expires": t + _CONFIRM_SECONDS}
    short = ", ".join(f"{k}={v!r}" for k, v in args.items())
    return {"needs_confirmation": True, "code": code,
            "summary": f"{tool} on tab {w.index}: {short if len(short) <= 120 else short[:117] + '...'}"}


async def _act(tool: str, tab, args: dict, body, window_id: str | None = None):
    """`window_id` is passed only by confirm_action: the confirmed call runs once, on the same window, unheld."""
    audit.ensure_writable()
    w = None
    try:
        w = await allow.window(tab)
        if window_id is not None and w.window_id != window_id:
            raise ClarvisError(f"tab {w.index} is no longer the window the code was issued for; nothing sent")
        if window_id is None and await _needs_confirmation(tool, w):
            result = _hold(tool, w, args, body)
        else:
            log = []
            token = tmux.cancel_log.set(log)  # tmux.press_key appends each key it pressed (its guard cancels a mode)
            try:
                async with tmux.tab_lock(w.window_id):
                    result = await body(w)
            finally:
                tmux.cancel_log.reset(token)
            if log and w.pane_mode != "none":  # best effort: the mode seen at tool start, reported once a key followed
                result = {**result, "cancelled_mode": w.pane_mode}
    except ClarvisError as e:
        audit.record(tool, w.index if w else None, args, {"refused": str(e)})
        raise
    audit.record(tool, w.index, args, result)
    return result


async def _send(w, key: str) -> None:
    if key not in ALLOWED_KEYS:
        raise ClarvisError(f"key {key!r} is not allowed")
    await tmux.press_key(w.index, key)


def _norm(s: str) -> str:
    # All whitespace is dropped: the box hard-wraps long tokens and drops the space at word wraps.
    return "".join(s.split())


async def _wait_draft(w, want: str, seconds: float | None = None) -> None:
    """Poll until the box draft equals `want` ('' = empty); else refuse."""
    end = asyncio.get_running_loop().time() + (_VERIFY_SECONDS if seconds is None else seconds)
    while True:
        box = await pane.read_box(w)
        draft = "" if box.is_placeholder else box.draft
        if _norm(draft) == _norm(want):
            return
        if asyncio.get_running_loop().time() > end:
            raise ClarvisError(f"tab {w.index}: box shows {draft!r}, expected {want!r}")
        await asyncio.sleep(0.05)


_check_text = tmux._check_text


async def _type_and_enter(w, text: str, allow_same: bool) -> dict:
    _check_text(text)
    box = await pane.read_box(w)
    if box.draft and not box.is_placeholder:
        if not (allow_same and _norm(box.draft) == _norm(text)):
            raise ClarvisError(f"tab {w.index} has an unsent draft {box.draft!r}; clear_draft first")
    else:
        await tmux.deliver_text(w.index, text)
        await _wait_draft(w, text)
    await _send(w, "Enter")
    return {"sent": text}


async def send_prompt(tab: int | str, text: str) -> dict:
    return await _act("send_prompt", tab, {"text": text}, lambda w: _type_and_enter(w, text, True))


async def _real_draft(w) -> str:
    """The box's real draft ('' when empty or ghost text); refuses while a permission prompt is up."""
    box = await pane.read_box(w)
    if pane.parse_permission(box.plain) is not None:
        raise ClarvisError(f"tab {w.index}: a permission prompt is up")
    return "" if box.is_placeholder else box.draft


async def _write(w, text: str) -> None:
    _check_text(text)
    draft = await _real_draft(w)
    if draft:
        raise ClarvisError(f"tab {w.index} has an unsent draft {draft!r}; clear_draft first")
    await tmux.deliver_text(w.index, text)
    await _wait_draft(w, text)


async def write_draft(tab: int | str, text: str) -> dict:
    async def body(w):
        await _write(w, text)
        return {"written": text}
    return await _act("write_draft", tab, {"text": text}, body)


async def _clear(w) -> None:
    """C-u in batches of 5, one quick check after each, 200 presses at most (a wrapped draft goes one line per press)."""
    for _ in range(40):
        for _ in range(5):
            await _send(w, "C-u")
        try:
            return await _wait_draft(w, "", min(_VERIFY_SECONDS, 0.3))
        except ClarvisError as e:
            last = e
    raise last


async def replace_draft(tab: int | str, text: str) -> dict:
    async def body(w):
        _check_text(text)
        await _real_draft(w)
        await _clear(w)
        await tmux.deliver_text(w.index, text)
        await _wait_draft(w, text)
        return {"replaced": text}
    return await _act("replace_draft", tab, {"text": text}, body)


async def append_draft(tab: int | str, text: str) -> dict:
    async def body(w):
        _check_text(text)
        draft = await _real_draft(w)
        if not draft:
            raise ClarvisError(f"tab {w.index} has no draft to append to; use write_draft")
        add = text if draft[-1].isspace() or text[0].isspace() else " " + text
        await tmux.deliver_text(w.index, add)
        await _wait_draft(w, draft + add)
        return {"appended": text}
    return await _act("append_draft", tab, {"text": text}, body)


async def submit_draft(tab: int | str, expected_text: str) -> dict:
    async def body(w):
        _check_text(expected_text)
        draft = await _real_draft(w)
        if not draft or re.match(r"\[Pasted text #\d+", draft):
            raise ClarvisError(f"tab {w.index}: the box holds no real draft ({draft!r}); nothing submitted")
        if _norm(draft) != _norm(expected_text):
            raise ClarvisError(f"tab {w.index}: the box holds {draft!r}, not the expected text; nothing submitted")
        await _send(w, "Enter")
        return {"submitted": expected_text}
    return await _act("submit_draft", tab, {"expected_text": expected_text}, body)


def _skill_installed(name: str) -> bool:
    home = Path(os.environ.get("CLARVIS_CLAUDE_HOME") or "~/.claude").expanduser()
    return (home / "skills" / name / "SKILL.md").is_file() or (home / "commands" / f"{name}.md").is_file()


def _check_slash(command) -> None:
    if not isinstance(command, str) or not command.startswith("/") or "\n" in command or "\r" in command:
        raise ClarvisError("slash command must be one line starting with '/'")
    name, _, arg = command[1:].partition(" ")
    if len(arg) > _MAX_ARGS:
        raise ClarvisError(f"arguments longer than {_MAX_ARGS} characters")
    if name == "model":
        ok = bool(_MODEL_ARG.fullmatch(arg))
    elif name == "effort":
        ok = arg in _EFFORTS
    elif name in ("compact", "clear"):
        ok = arg == ""
    elif name == "caveman:caveman":
        ok = bool(_FREE_ARG.fullmatch(arg))
    elif re.fullmatch(r"[\w.-]+", name) and _skill_installed(name):
        ok = "\n" not in arg
    else:
        raise ClarvisError(f"/{name} is not an allowed command or installed skill")
    if not ok:
        raise ClarvisError(f"arguments not allowed for /{name}: {arg!r}")


async def _slash_line(w, line: str, draft: bool) -> dict:
    """Type a checked slash line: draft only (write_draft's path, nothing submitted) or submit it."""
    if not draft:
        return await _type_and_enter(w, line, False)
    await _write(w, line)
    return {"drafted": line, "submitted": False}


async def send_slash(tab: int | str, command: str, draft: bool = True) -> dict:
    async def body(w):
        _check_slash(command)
        return await _slash_line(w, command, draft)
    return await _act("send_slash", tab, {"command": command}, body)


_CAVEMAN_LEVELS = ("lite", "full", "ultra", "wenyan-lite", "wenyan-full", "wenyan-ultra", "off")


async def set_caveman_mode(tab: int | str, level: str = "ultra", draft: bool = True) -> dict:
    async def body(w):
        if not isinstance(level, str) or level not in _CAVEMAN_LEVELS:
            raise ClarvisError(f"caveman level must be one of {', '.join(_CAVEMAN_LEVELS)}")
        line = f"/caveman:caveman {level}"
        _check_slash(line)
        return await _slash_line(w, line, draft)
    return await _act("set_caveman_mode", tab, {"level": level}, body)


async def set_manager_mode(tab: int | str, text: str, draft: bool = True) -> dict:
    async def body(w):
        if not isinstance(text, str) or not text.strip():
            raise ClarvisError("text must be a non-blank string")
        if not _skill_installed("manager-mode"):
            raise ClarvisError("manager-mode skill is not installed")
        line = f"/manager-mode {text}"
        _check_text(line)
        _check_slash(line)
        return await _slash_line(w, line, draft)
    return await _act("set_manager_mode", tab, {"text": text}, body)


async def interrupt(tab: int | str) -> dict:
    async def body(w):
        styled, m = await menu.read(w)
        if m is None and menu.unparsed(pane.strip_ansi(styled), styled) is None:  # Escape cancels a menu whole
            await pane.read_box(w)
        await _send(w, "Escape")
        return {"sent": "Escape"}
    return await _act("interrupt", tab, {}, body)


async def clear_draft(tab: int | str) -> dict:
    async def body(w):
        await pane.read_box(w)
        await _clear(w)
        return {"cleared": True}
    return await _act("clear_draft", tab, {}, body)


async def _require_prompt(w) -> None:
    if pane.parse_permission((await pane.read_box(w)).plain) is None:
        raise ClarvisError(f"tab {w.index}: no permission prompt is up")


async def answer_permission(tab: int | str, decision: str) -> dict:
    async def body(w):
        if decision not in ("allow", "deny"):
            raise ClarvisError("decision must be 'allow' or 'deny'")
        await _require_prompt(w)
        await _send(w, "Enter" if decision == "allow" else "Escape")
        return {"decision": decision}
    return await _act("answer_permission", tab, {"decision": decision}, body)


_REREAD = "the menu changed since it was read; nothing was pressed, read it again"


async def _until(w, want, what: str, seconds: float = _VERIFY_SECONDS) -> dict | None:
    """Poll the menu until want(menu) holds (menu is None once it has ended); else refuse."""
    end = asyncio.get_running_loop().time() + seconds
    while True:
        m = (await menu.read(w))[1]
        if want(m):
            return m
        if asyncio.get_running_loop().time() > end:
            raise ClarvisError(f"tab {w.index}: {what}")
        await asyncio.sleep(0.05)


def _pos(m: dict) -> tuple:
    return (m["current"], m["question"], m["step"])


def _row(m: dict | None, n: int) -> dict | None:
    return next((o for o in m["options"] if o["n"] == n), None) if m else None


def _cursor(m: dict) -> int:
    return next(i for i, o in enumerate(m["options"]) if o["cursor"])


async def _cursor_to(w, m: dict, target: int) -> None:
    """Up/Down to row `target` (an index into m["options"]) and confirm the cursor is there."""
    steps = target - _cursor(m)
    if steps:
        await tmux.send_keys(w.index, ["Down" if steps > 0 else "Up"] * abs(steps))
        await _until(w, lambda x: x and len(x["options"]) > target and x["options"][target]["cursor"],
                     f"cursor did not reach row {target + 1}")


async def _off_text_row(w, m: dict) -> None:
    """Digits and arrows are typed as text while the cursor is on the free-text row: step off it first."""
    here = _cursor(m)
    if m["options"][here]["kind"] == "free_text":
        await _cursor_to(w, m, here - 1 if here else here + 1)


async def _choose_in_menu(w, m1: dict, n, label, text) -> dict:
    if [n, label, text].count(None) != 2:
        raise ClarvisError("give exactly one of n, label or text")
    rows = [o for o in m1["options"] if o["n"] is not None]
    if text is not None:
        _check_text(text)
        target = next((o for o in rows if o["kind"] == "free_text"), None)
        if m1["step"] != "question" or target is None:
            raise ClarvisError(f"tab {w.index}: this menu has no free-text (Type something) row")
        if not target["label"].startswith("Type something"):
            raise ClarvisError(f"tab {w.index}: the free-text row already holds {target['label']!r}; "
                              "typing again would append to it")
    elif n is not None:
        target = next((o for o in rows if type(n) is int and o["n"] == n), None)
        if target is None:
            raise ClarvisError(f"option {n!r} is not a row of this menu; rows shown: "
                              + ", ".join(f"{o['n']} {o['label']}" for o in rows))
    else:
        want = label.strip().casefold() if isinstance(label, str) else None
        hits = [o for o in rows if o["label"].strip().casefold() == want]
        if len(hits) != 1:
            raise ClarvisError(f"label {label!r} matches {'no row' if not hits else 'several rows'}; rows shown: "
                              + ", ".join(f"{o['n']} {o['label']}" for o in rows))
        target = hits[0]
    if target["n"] > 9:
        raise ClarvisError(f"row {target['n']} has no digit key")
    if (await menu.read(w))[1] != m1:
        raise ClarvisError(f"tab {w.index}: {_REREAD}")
    multi = m1["multi_select"] and m1["step"] == "question"
    if text is not None:
        await _cursor_to(w, m1, m1["options"].index(target))
        await tmux.deliver_text(w.index, text)  # chunked by the delivery layer
        shown = lambda x: (r := _row(x, target["n"])) and _norm(r["label"] + r["description"]) == _norm(text)
        m3 = await _until(w, shown, f"typed text {text!r} never showed on the free-text row",
                          _VERIFY_SECONDS + len(text) * 0.02)
        if not multi:
            await _send(w, "Enter")
            m3 = await _until(w, lambda x: x is None or _pos(x) != _pos(m1), f"typed answer {text!r} was not taken")
        chosen = text
    else:
        await _off_text_row(w, m1)
        await tmux.send_keys(w.index, [str(target["n"])])
        if m1["step"] == "review" or target["kind"] == "chat":
            m3 = await _until(w, lambda x: x is None, f"row {target['n']} {target['label']!r} did not end the menu")
        elif multi:
            flip = not target["checked"]
            m3 = await _until(w, lambda x: (r := _row(x, target["n"])) and r["checked"] == flip,
                              f"row {target['n']} {target['label']!r} was not toggled")
        elif target["kind"] == "free_text":
            m3 = await _until(w, lambda x: x and x["options"][_cursor(x)]["n"] == target["n"],
                              "the free-text row did not take the cursor")
        else:
            m3 = await _until(w, lambda x: x is None or _pos(x) != _pos(m1),
                              f"row {target['n']} {target['label']!r} was not selected")
        chosen = target["label"]
    result = {"chosen": chosen, "n": target["n"]}
    if m1["single_question"] and m3 is None:  # a bare single-select menu ends on the answer: no review step
        result["finished"] = True
    if multi and m3:
        result["checked"] = [o["label"] for o in m3["options"] if o["checked"]]
    return result


async def choose_option(tab: int | str, n: int | None = None, label: str | None = None, text: str | None = None) -> dict:
    async def body(w):
        styled, m = await menu.read(w)
        if m:
            return await _choose_in_menu(w, m, n, label, text)
        box = pane.parse_input_box(styled)  # no menu: only the permission prompt's 1/2/3 remain
        if not box.recognised:
            raise pane.unrecognised(w, box)
        if pane.parse_permission(box.plain) is None:
            raise ClarvisError(f"tab {w.index}: no question menu or permission prompt is up")
        if label is not None or text is not None:
            raise ClarvisError("label and text need a question menu; a permission prompt takes n = 1, 2 or 3")
        if type(n) is not int or n not in (1, 2, 3):
            raise ClarvisError("option must be 1, 2 or 3")
        await _send(w, str(n))
        return {"option": n}
    return await _act("choose_option", tab, {"n": n, "label": label, "text": text}, body)


async def _need_menu(w) -> dict:
    styled, m = await menu.read(w)
    if m is None:
        if menu.unparsed(pane.strip_ansi(styled), styled):
            raise pane.unrecognised(w, pane.parse_input_box(styled))
        raise ClarvisError(f"tab {w.index}: no question menu is up")
    return m


async def menu_next(tab: int | str, direction: str = "next") -> dict:
    async def body(w):
        if not isinstance(direction, str) or direction not in ("next", "previous"):
            raise ClarvisError("direction must be 'next' or 'previous'")
        m1 = await _need_menu(w)
        if m1["single_question"]:
            raise ClarvisError(f"tab {w.index}: single-question menu: nothing to move to")
        await _off_text_row(w, m1)
        await _send(w, "Right" if direction == "next" else "Left")
        m3 = await _until(w, lambda x: x and _pos(x) != _pos(m1), f"the menu did not move to the {direction} tab")
        return {"moved": direction, "question": m3["question"], "step": m3["step"]}
    return await _act("menu_next", tab, {"direction": direction}, body)


async def menu_submit(tab: int | str, confirm: bool = False) -> dict:
    async def body(w):
        if not isinstance(confirm, bool):
            raise ClarvisError("confirm must be true or false")
        m = await _need_menu(w)
        if m["single_question"]:
            raise ClarvisError(f"tab {w.index}: single-select single-question menus submit when you choose an option; "
                              "use choose_option")
        if m["step"] == "question":
            if not m["multi_select"]:
                raise ClarvisError(f"tab {w.index}: a single-select question has no Submit row; answer it with "
                                  "choose_option (the last answer leaves the menu on the review step)")
            await _cursor_to(w, m, next(i for i, o in enumerate(m["options"]) if o["kind"] == "submit"))
            await _send(w, "Enter")
            await _until(w, lambda x: x and x["step"] == "review", "the review screen did not open")
        review = menu.screen_text(pane.strip_ansi((await menu.read(w))[0]))
        if not confirm:
            return {"review": review}
        await _send(w, "1")
        await _until(w, lambda x: x is None, "the menu did not end after Submit answers")
        return {"submitted": True, "review": review}
    return await _act("menu_submit", tab, {"confirm": confirm}, body)


async def set_mode(tab: int | str, target: str) -> dict:
    async def body(w):
        await pane.read_box(w)
        return await modes.cycle(w, target)
    return await _act("set_mode", tab, {"target": target}, body)


async def confirm_action(code: str) -> dict:
    """Run the call held behind a confirmation code (an acting tool on a bypass tab returned it): once, within 120 s,
    only from the chat session that got the code. Returns that call's own result."""
    audit.ensure_writable()
    p = _pending.get(code) if isinstance(code, str) else None
    if p is None or p["source"] != audit.current_source.get():  # wrong or other-session: not consumed
        why = "no pending call for this confirmation code in this chat; nothing sent"
    elif time.monotonic() > p["expires"]:
        del _pending[code]
        why = "confirmation code expired; nothing sent (call the tool again for a new code)"
    else:
        why = None
    if why:
        audit.record("confirm_action", None, {"code": code}, {"refused": why})
        raise ClarvisError(why)
    del _pending[code]
    audit.record("confirm_action", p["tab"], {"code": code}, {"confirmed": p["tool"], "args": p["args"]})
    return await _act(p["tool"], p["tab"], p["args"], p["body"], window_id=p["window_id"])
