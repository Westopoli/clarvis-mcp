"""Read tools. No audit line; Claude-specific reads refuse non-Claude panes and unknown layouts."""
import asyncio

from clarvis_mcp import allow, config, menu, pane, tmux
from clarvis_mcp.errors import ClarvisError
from clarvis_mcp.identity import is_claude_pane
from clarvis_mcp.modes import normalize_mode


async def _row(w) -> dict:
    row = {"index": w.index, "name": w.name, "cwd": w.cwd, "is_claude": False,
           "mode": None, "state": None, "draft": False, "pane_mode": w.pane_mode, "menu": None}
    if not is_claude_pane(w):
        return row
    styled = await tmux.capture_styled(w.index)
    box = pane.parse_input_box(styled)
    row["is_claude"] = True
    row["menu"] = menu.parse_menu(box.plain, styled) or menu.unparsed(box.plain, styled)
    row["state"] = "busy" if pane.is_busy(box) else "idle"
    if box.recognised:
        row["mode"] = normalize_mode(box.mode_line)
        row["draft"] = bool(box.draft) and not box.is_placeholder
    return row


async def roster() -> list[dict]:
    """Rows of the allowed tabs only, then {"hidden": n} when n tabs are not allowed (their names never leak)."""
    cfg, wins = config.load(), await tmux.list_windows()
    shown = [w for w in wins if allow.allowed(w, cfg)]
    rows = list(await asyncio.gather(*(_row(w) for w in shown)))
    return rows + ([{"hidden": len(wins) - len(shown)}] if len(shown) < len(wins) else [])


async def read_tab(tab: int | str, lines: int = 40) -> str:
    if isinstance(lines, bool) or not isinstance(lines, int) or lines < 1:
        raise ClarvisError("lines must be an integer >= 1")
    await allow.window(tab)
    raw = await tmux.capture(tab, min(lines, 100000))
    if is_claude_pane(await tmux.resolve_tab(tab)):
        raw = mark_suggestion(raw, await tmux.capture_styled(tab))
    text = pane.clean_lines(raw)
    mode = (await tmux.pane_mode(tab))["mode"]
    if mode == "none":
        return text
    return f"[pane is in tmux {mode}: this is a scrolled view, not live input]\n{text}"


def mark_suggestion(plain: str, styled: str) -> str:
    """Rewrite the input line of a recognised placeholder box as `❯ [suggestion, not typed] <ghost>`."""
    box = pane.parse_input_box(styled)
    if not (box.recognised and box.is_placeholder):
        return plain
    rows = plain.split("\n")
    rules = [i for i, l in enumerate(rows) if pane._is_rule(l)]
    if len(rules) < 2 or rules[-1] - rules[-2] < 2:
        return plain
    i = rules[-2] + 1
    if not rows[i].startswith("❯"):
        return plain
    rest = rows[i][1:]
    if rest[:1] in (" ", "\xa0"):
        rest = rest[1:]
    rows[i] = f"❯ [suggestion, not typed] {rest.rstrip()}"
    return "\n".join(rows)


async def _box(tab) -> pane.Box:
    return await pane.read_box(await tmux.resolve_tab(tab))


async def _menu(tab) -> dict | None:
    styled, m = await menu.read(await tmux.resolve_tab(tab))
    return m or menu.unparsed(pane.strip_ansi(styled), styled)


async def tab_status(tab: int | str) -> dict:
    await allow.window(tab)
    if m := await _menu(tab):  # a question menu replaces the input box
        return {"mode": None, "state": "idle", "draft": "", "model": None, "permission": None, "menu": m,
                "pane_mode": (await tmux.pane_mode(tab))["mode"]}
    box = await _box(tab)
    perm = pane.parse_permission(box.plain)
    return {"mode": normalize_mode(box.mode_line), "state": "busy" if pane.is_busy(box) else "idle",
            "draft": "" if box.is_placeholder else box.draft, "model": pane.model_line(box),
            "permission": perm[0] if perm else None, "menu": None, "pane_mode": (await tmux.pane_mode(tab))["mode"]}


async def read_draft(tab: int | str) -> dict:
    await allow.window(tab)
    box = await _box(tab)
    real = bool(box.draft) and not box.is_placeholder
    return {"draft": box.draft if real else "", "present": real, "pane_mode": (await tmux.pane_mode(tab))["mode"]}


async def pending_permission(tab: int | str) -> dict:
    await allow.window(tab)
    if m := await _menu(tab):
        return {"pending": False, "prompt": "", "options": [], "menu": m}
    perm = pane.parse_permission((await _box(tab)).plain)
    if perm is None:
        return {"pending": False, "prompt": "", "options": [], "menu": None}
    return {"pending": True, "prompt": perm[0], "options": perm[1], "menu": None}
