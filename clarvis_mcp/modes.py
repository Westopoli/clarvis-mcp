"""Mode names and Shift+Tab cycling with verify."""
import asyncio
import re

from clarvis_mcp import tmux
from clarvis_mcp.errors import ClarvisError
from clarvis_mcp.pane import read_box

MAX_PRESSES = 6
_SETTLE = 0.4  # how long to wait for the mode line to change after one BTab


def normalize_mode(s) -> str | None:
    t = re.sub(r"[\s_-]+", "", str(s or "").lower())
    for key, mode in (("bypass", "bypass"), ("acceptedits", "accept-edits"), ("plan", "plan"),
                      ("auto", "auto"), ("default", "default"), ("manual", "default"),
                      ("?forshortcuts", "default")):
        if key in t:
            return mode
    return None


async def _current(window) -> str:
    box = await read_box(window)
    mode = normalize_mode(box.mode_line)
    if mode is None:
        raise ClarvisError(f"tab {window.index}: mode line not visible or not understood: {box.mode_line!r}")
    return mode


async def cycle(window, target: str) -> dict:
    """Cycle `window` to `target`. Caller holds the tab lock."""
    want = normalize_mode(target)
    if want is None:
        raise ClarvisError(f"unknown mode {target!r}; use auto, plan, accept-edits, bypass or default")
    cur = await _current(window)
    if cur == want:
        return {"status": "unchanged", "mode": cur, "steps": 0}
    for step in range(1, MAX_PRESSES + 1):
        await tmux.send_keys(window.index, ["BTab"])
        prev = cur
        for _ in range(int(_SETTLE / 0.05)):
            await asyncio.sleep(0.05)
            cur = await _current(window)
            if cur != prev:
                break
        if cur == want:
            return {"status": "set", "mode": cur, "steps": step}
    raise ClarvisError(f"tab {window.index}: mode {want!r} not reached after {MAX_PRESSES} presses; ended at {cur!r}")


async def set_mode(tab, target: str) -> dict:
    w = await tmux.resolve_tab(tab)
    async with tmux.tab_lock(w.window_id):
        return await cycle(w, target)
