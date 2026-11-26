"""DESIGN `clarvis_mcp/tmux.py`: async wrapper, argv lists only, per-tab asyncio.Lock, tab = index or name.

Interfaces assumed (all async unless noted); `tab` is int index, numeric str, or window name:
  Window: dataclass-like with index:int, name:str, cwd:str, pane_command:str, pane_pid, pane_id, window_id
  list_windows() -> list[Window]
  resolve_tab(tab) -> Window            (unknown -> clarvis_mcp.errors.ClarvisError)
  capture(tab, lines=40) -> str         (plain text)
  capture_styled(tab) -> str            (with SGR)
  send_keys(tab, keys, literal=False)   (keys: str when literal, list[str] of tmux key names otherwise)
  new_window(name, cwd=None, command=None) -> Window
  tab_lock(window_id: str) -> asyncio.Lock   (sync; same object per window)
Socket/session come from env CLARVIS_TMUX_SOCKET / CLARVIS_TMUX_SESSION (see conftest).
"""
import asyncio
from pathlib import Path

import pytest

from clarvis_mcp import tmux
from clarvis_mcp.errors import ClarvisError

NBSP = "\xa0"


async def test_list_windows(tmux_env):
    """DESIGN tmux.py list: every window of the session with index, name, cwd, command."""
    c = tmux_env.claude("claude-a")
    s = tmux_env.shell("shell-b")
    wins = {w.index: w for w in await tmux.list_windows()}
    assert set(wins) >= {0, c.index, s.index}
    assert wins[c.index].name == "claude-a" and wins[s.index].name == "shell-b"
    assert wins[c.index].pane_command == "claude"
    assert wins[s.index].pane_command == "bash"
    assert Path(wins[s.index].cwd).is_dir()


async def test_list_windows_only_touches_throwaway_server(tmux_env):
    """DESIGN Tests 'throwaway tmux server': the session listed is the test one, not the user's."""
    names = {w.name for w in await tmux.list_windows()}
    assert "base" in names


@pytest.mark.parametrize("how", ["index", "str-index", "name"])
async def test_resolve_tab(tmux_env, how):
    """DESIGN Tools 'A tab is a window index or name'."""
    t = tmux_env.claude("findme")
    arg = {"index": t.index, "str-index": str(t.index), "name": "findme"}[how]
    w = await tmux.resolve_tab(arg)
    assert w.index == t.index and w.name == "findme"


@pytest.mark.parametrize("bad", [99, "99", "nope", "", None])
async def test_resolve_tab_unknown_raises(tmux_env, bad):
    """DESIGN Rules fail closed + 'no current tab': unknown or empty tab is an error."""
    with pytest.raises(ClarvisError):
        await tmux.resolve_tab(bad)


async def test_capture_plain_and_styled(tmux_env):
    """DESIGN tmux.py capture (plain) and capture_styled (SGR kept for the parser)."""
    t = tmux_env.claude("c")
    plain = await tmux.capture(t.index, 40)
    styled = await tmux.capture_styled(t.index)
    assert "fake claude ready" in plain and "\x1b[" not in plain
    assert "\x1b[" in styled and "❯" in styled


async def test_capture_lines_limit(tmux_env):
    """DESIGN read_tab(tab, lines): capture honours the line count (at most N lines)."""
    t = tmux_env.claude("c")
    assert len((await tmux.capture(t.index, 5)).splitlines()) <= 5


async def test_send_keys_literal_and_named(tmux_env):
    """DESIGN tmux.py send-keys: literal text, then named keys."""
    t = tmux_env.claude("c")
    await tmux.send_keys(t.index, "abc", literal=True)
    tmux_env.wait_for(t, f"❯{NBSP}abc")
    await tmux.send_keys(t.index, ["C-u"])
    tmux_env.wait_gone(t, f"❯{NBSP}abc")
    await tmux.send_keys("c", ["BTab"])  # by name
    tmux_env.wait_for(t, "accept edits on")


async def test_send_keys_literal_is_never_shell_interpreted(tmux_env, tmp_path):
    """DESIGN tmux.py 'argv lists only, no shell strings': metacharacters arrive verbatim."""
    t = tmux_env.claude("c")
    marker = tmp_path / "pwned"
    payload = f"$(touch {marker}); `touch {marker}` 'q' \"d\" ; -t x"
    await tmux.send_keys(t.index, payload, literal=True)
    tmux_env.wait_for(t, "'q'")
    assert not marker.exists()
    assert payload.replace("\xa0", " ") in tmux_env.text(t).replace(NBSP, " ")


async def test_new_window_name_cwd(tmux_env, tmp_path):
    """DESIGN open_window(dir, name) groundwork: new_window creates a named window in cwd."""
    w = await tmux.new_window("fresh", cwd=str(tmp_path))
    assert w.name == "fresh"
    listed = {x.index: x for x in await tmux.list_windows()}
    assert Path(listed[w.index].cwd).resolve() == tmp_path.resolve()


async def test_new_window_runs_command(tmux_env):
    """DESIGN open_session groundwork: new_window can start a command."""
    w = await tmux.new_window("cmd", command="echo hi-from-cmd; sleep 30")
    tmux_env.wait_for(w.index, "hi-from-cmd", 5)


async def test_tab_lock_same_window_same_lock(tmux_env):
    """DESIGN tmux.py 'Per-tab asyncio.Lock': one lock object per window, distinct across windows."""
    a = tmux_env.claude("a")
    b = tmux_env.claude("b")
    wa, wb = await tmux.resolve_tab(a.index), await tmux.resolve_tab("a")
    other = await tmux.resolve_tab(b.index)
    assert tmux.tab_lock(wa.window_id) is tmux.tab_lock(wb.window_id)
    assert tmux.tab_lock(wa.window_id) is not tmux.tab_lock(other.window_id)
    assert isinstance(tmux.tab_lock(wa.window_id), asyncio.Lock)
