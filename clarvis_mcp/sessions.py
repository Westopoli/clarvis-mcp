"""Open a Claude session: a plain shell window, then the claude command typed into it (so /exit leaves a
shell), wait for the session registry, then the plan runner's startup sequence. No audit here (tools_open)."""
import asyncio
import json
import os
import shlex
import uuid

from clarvis_mcp import pane, tmux
from clarvis_mcp.errors import ClarvisError
from clarvis_mcp.plans import claude_home
from clarvis_mcp.tools_act import _EFFORTS, _MODEL_ARG, _type_and_enter, _wait_draft

# mode -> claude argv; `default` adds nothing. Mode names match clarvis_mcp.modes.
_MODE_ARGS = {"default": [], "plan": ["--permission-mode", "plan"], "auto": ["--permission-mode", "auto"],
              "accept-edits": ["--permission-mode", "acceptEdits"], "bypass": ["--dangerously-skip-permissions"]}
_NAME_MAX = 100
_BOX_WAIT = 30.0


def check_options(mode, model, effort) -> None:
    if mode is not None and mode not in _MODE_ARGS:
        raise ClarvisError(f"unknown mode {mode!r}; use {', '.join(_MODE_ARGS)}")
    if model is not None and not (isinstance(model, str) and _MODEL_ARG.fullmatch(model)):
        raise ClarvisError(f"model {model!r} not allowed")
    if effort is not None and effort not in _EFFORTS:
        raise ClarvisError(f"unknown effort {effort!r}; use {', '.join(sorted(_EFFORTS))}")


def check_name(name) -> None:
    if not isinstance(name, str) or not name.strip() or len(name) > _NAME_MAX or any(ord(c) < 0x20 for c in name):
        raise ClarvisError("name must be one short non-empty line")


async def _wait_registered(sid: str) -> None:
    wait = float(os.environ.get("CLARVIS_SESSION_WAIT") or 30)
    end = asyncio.get_running_loop().time() + wait
    while True:
        for f in (claude_home() / "sessions").glob("*.json"):
            try:
                if json.loads(f.read_text(encoding="utf-8")).get("sessionId") == sid:
                    return
            except (OSError, ValueError):
                pass
        if asyncio.get_running_loop().time() > end:
            raise ClarvisError(f"session {sid} did not register within {wait:g}s")
        await asyncio.sleep(0.1)


async def start_session(path: str, name: str, mode, model, effort):
    """Open the window and start claude in it; returns the Window once the session has registered.
    Raises ClarvisError carrying `.tab` (the opened window index) when the registry wait fails."""
    check_options(mode, model, effort)
    check_name(name)
    sid = str(uuid.uuid4())
    argv = ["claude", "--session-id", sid, *_MODE_ARGS[mode or "default"]]
    if model:
        argv += ["--model", model]
    if effort:
        argv += ["--effort", effort]
    w = await tmux.new_window(name, cwd=path)
    try:
        await tmux.send_keys(w.index, " ".join(shlex.quote(a) for a in argv), literal=True)
        await tmux.send_keys(w.index, ["Enter"])
        await _wait_registered(sid)
    except ClarvisError as e:
        e.tab = w.index
        raise
    return w


async def _await_box(w):
    end = asyncio.get_running_loop().time() + _BOX_WAIT
    while True:
        try:
            # re-list each time: pane_command changes from the shell to claude after the window opened
            w = await tmux.resolve_tab(w.index)
            await pane.read_box(w)
            return w
        except ClarvisError:
            if asyncio.get_running_loop().time() > end:
                raise ClarvisError(f"tab {w.index}: Claude's input box never appeared")
            await asyncio.sleep(0.1)


async def send_startup(w, lines: list[str]) -> None:
    """Type each line and Enter it, in order, into the new tab only."""
    w = await _await_box(w)
    async with tmux.tab_lock(w.window_id):
        for line in lines:
            await _type_and_enter(w, line, False)
            await _wait_draft(w, "")
