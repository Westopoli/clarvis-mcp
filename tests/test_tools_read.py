"""DESIGN Tools 'Read': roster, read_tab, tab_status, read_draft, pending_permission.

Interfaces assumed (clarvis_mcp/tools_read.py, all async, return JSON-able values):
  roster() -> list[dict] keys: index, name, cwd, is_claude(bool), mode (canonical|None),
      state ("busy"|"idle"|None for non-Claude), draft (bool: real draft present)
  read_tab(tab, lines=40) -> str        (works on any pane, read-only)
  tab_status(tab) -> dict keys: mode, state, draft(str), model(str|None), permission(str|None)
  read_draft(tab) -> dict {"draft": str, "present": bool}   (placeholder => present False, draft "")
  pending_permission(tab) -> dict {"pending": bool, "prompt": str, "options": list[str]}
Claude-specific reads refuse (ClarvisError) an unrecognised layout. Read tools write no audit line.
"""
import inspect

import pytest

from clarvis_mcp import tools_read as R
from clarvis_mcp.errors import ClarvisError


async def test_roster_lists_claude_and_shell(tmux_env, audit_lines, audit_path):
    """DESIGN roster(): index, name, cwd, is_claude, mode, busy or idle, draft present."""
    c = tmux_env.claude("cl", "--mode", "plan", "--draft", "parked")
    b = tmux_env.claude("busy", "--busy")
    s = tmux_env.shell("sh")
    rows = {r["index"]: r for r in await R.roster()}
    assert rows[c.index]["is_claude"] is True and rows[c.index]["mode"] == "plan"
    assert rows[c.index]["draft"] is True and rows[c.index]["state"] == "idle"
    assert rows[b.index]["state"] == "busy" and rows[b.index]["draft"] is False
    assert rows[s.index]["is_claude"] is False and rows[s.index]["mode"] is None
    assert rows[c.index]["name"] == "cl" and "cwd" in rows[c.index]
    assert audit_lines() == []  # reads are not acting calls


async def test_roster_placeholder_is_not_a_draft(tmux_env):
    """DESIGN roster 'draft present': ghost text does not count."""
    t = tmux_env.claude("c", "--placeholder", "ghost")
    rows = {r["index"]: r for r in await R.roster()}
    assert rows[t.index]["draft"] is False


async def test_roster_survives_unrecognised_claude_layout(tmux_env):
    """DESIGN Rules fail closed: roster still lists the tab; mode unknown (None), no draft."""
    t = tmux_env.claude("old", "--unrecognised")
    rows = {r["index"]: r for r in await R.roster()}
    assert rows[t.index]["mode"] is None and rows[t.index]["draft"] is False


async def test_read_tab_returns_text_for_any_pane(tmux_env):
    """DESIGN read_tab(tab, lines): cleaned scrollback; also for non-Claude tabs."""
    c = tmux_env.claude("c")
    s = tmux_env.shell("s")
    assert "fake claude ready" in await R.read_tab(c.index)
    tmux_env.keys(s, "echo marker-123", "Enter")
    tmux_env.wait_for(s, "marker-123")
    assert "marker-123" in await R.read_tab("s", lines=10)
    assert "\x1b" not in await R.read_tab(c.index)


async def test_read_tab_unknown_tab(tmux_env):
    """DESIGN Rules: no 'current tab'; unknown tab is an error."""
    with pytest.raises(ClarvisError):
        await R.read_tab(99)


async def test_tab_status_idle_with_draft(tmux_env):
    """DESIGN tab_status: mode, model line, idle or working, draft."""
    t = tmux_env.claude("c", "--mode", "accept-edits", "--draft", "wip")
    st = await R.tab_status(t.index)
    assert st["mode"] == "accept-edits" and st["state"] == "idle"
    assert st["draft"] == "wip" and "Sonnet 5.5" in st["model"]
    assert not st["permission"]


async def test_tab_status_working(tmux_env):
    """DESIGN tab_status: 'working' while 'esc to interrupt' is up."""
    t = tmux_env.claude("c", "--busy")
    assert (await R.tab_status(t.index))["state"] == "busy"


async def test_tab_status_includes_pending_permission(tmux_env):
    """DESIGN tab_status: pending permission prompt text."""
    t = tmux_env.claude("c", "--permission")
    assert "Do you want to proceed?" in (await R.tab_status(t.index))["permission"]


async def test_read_draft_cases(tmux_env):
    """DESIGN read_draft(tab): real draft, none, and placeholder."""
    a = tmux_env.claude("a", "--draft", "hello there")
    b = tmux_env.claude("b")
    c = tmux_env.claude("c", "--placeholder", "ghost")
    assert await R.read_draft(a.index) == {"draft": "hello there", "present": True, "pane_mode": "none"}
    assert await R.read_draft(b.index) == {"draft": "", "present": False, "pane_mode": "none"}
    assert await R.read_draft(c.index) == {"draft": "", "present": False, "pane_mode": "none"}


async def test_read_draft_unrecognised_layout_refused(tmux_env):
    """DESIGN Rules fail closed: unknown box layout is refused, never guessed."""
    t = tmux_env.claude("old", "--unrecognised")
    with pytest.raises(ClarvisError):
        await R.read_draft(t.index)


async def test_read_draft_non_claude_refused(tmux_env):
    """DESIGN Rules fail closed: non-Claude pane has no draft to read."""
    s = tmux_env.shell("s")
    with pytest.raises(ClarvisError):
        await R.read_draft(s.index)


async def test_pending_permission_verbatim(tmux_env):
    """DESIGN pending_permission(tab): 'the prompt and its options, verbatim'."""
    t = tmux_env.claude("c", "--permission")
    r = await R.pending_permission(t.index)
    assert r["pending"] is True and "Do you want to proceed?" in r["prompt"]
    assert any("1. Yes" in o for o in r["options"]) and len(r["options"]) == 3
    assert any("3. No" in o for o in r["options"])


async def test_pending_permission_none(tmux_env):
    """DESIGN pending_permission: nothing pending is a clean 'no'."""
    t = tmux_env.claude("c")
    r = await R.pending_permission(t.index)
    assert r["pending"] is False and r["options"] == []


def test_read_tools_require_tab_no_current_tab_default():
    """DESIGN Tools 'there is no current tab'."""
    for fn in (R.read_tab, R.tab_status, R.read_draft, R.pending_permission):
        assert inspect.signature(fn).parameters["tab"].default is inspect.Parameter.empty
