"""DESIGN `clarvis_mcp/identity.py`: is-this-pane-Claude (pane command, ps child scan).

Interface assumed: is_claude_pane(window) -> bool (sync), window being a clarvis_mcp.tmux.Window with
attrs index, name, cwd, pane_command, pane_pid, pane_id, window_id. No registry in these tests.
"""
from types import SimpleNamespace

from clarvis_mcp import tmux
from clarvis_mcp.identity import is_claude_pane


def _win(**kw):
    base = dict(index=9, name="x", cwd="/", pane_command="", pane_pid=None, pane_id=None, window_id=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_pane_command_claude_is_claude():
    """DESIGN identity.py: pane command 'claude' means a Claude pane."""
    assert is_claude_pane(_win(pane_command="claude")) is True


def test_bash_without_children_is_not_claude():
    """DESIGN Rules fail closed: a plain shell is not Claude."""
    assert is_claude_pane(_win(pane_command="bash")) is False


async def test_live_fake_claude_true_and_shell_false(tmux_env):
    """DESIGN identity.py on real tmux windows: claude pane true, bash pane false."""
    c = tmux_env.claude("c")
    s = tmux_env.shell("s")
    wins = {w.index: w for w in await tmux.list_windows()}
    assert is_claude_pane(wins[c.index]) is True
    assert is_claude_pane(wins[s.index]) is False
    assert is_claude_pane(wins[0]) is False  # the 'base' sh window


async def test_shell_that_launched_claude_as_child_is_claude(tmux_env):
    """DESIGN identity.py 'ps child scan': DESIGN open_session starts a shell window, then
    send-keys claude; the pane command is then 'claude' or the shell with a claude child."""
    s = tmux_env.shell("s")
    tmux_env.keys(s, f"PATH={tmux_env.binroot}:$PATH claude", "Enter")
    tmux_env.wait_for(s, "fake claude ready", 5)
    wins = {w.index: w for w in await tmux.list_windows()}
    assert is_claude_pane(wins[s.index]) is True
