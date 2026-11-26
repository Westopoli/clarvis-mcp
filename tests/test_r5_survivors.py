"""Round 5: tests closing the last three mutation survivors."""
import pytest

from conftest import read_keylog
from clarvis_mcp import modes, tmux
from clarvis_mcp import tools_act as A
from clarvis_mcp.errors import ClarvisError


async def test_capture_returns_requested_lines_from_scrollback(tmux_env):
    """tmux.capture(tab, lines) returns exactly `lines` lines when the scrollback holds more."""
    t = tmux_env.shell("sb")
    tmux_env.keys(t, "seq 1 200", "Enter")
    tmux_env.wait_for(t, "200")
    assert len((await tmux.capture(t.index, 100)).splitlines()) == 100
    assert len((await tmux.capture(t.index, 10)).splitlines()) == 10


async def test_resolve_tab_index_wins_over_numeric_name(tmux_env):
    """resolve_tab: a digit key is a window index, never a name or an ambiguity; a name key is a name."""
    a = tmux_env.shell("x")
    b = tmux_env.shell("1")
    assert (a.index, b.index) == (1, 2)
    assert (await tmux.resolve_tab("1")).index == 1
    assert (await tmux.resolve_tab(1)).index == 1
    assert (await tmux.resolve_tab("x")).index == 1
    assert (await tmux.resolve_tab("2")).index == 2
    for bad in ("+1", "-1", "1.0", "x1", "nosuch"):
        with pytest.raises(ClarvisError):
            await tmux.resolve_tab(bad)


@pytest.mark.parametrize("kind", ["non-claude", "unrecognised"])
async def test_set_mode_refuses_by_its_own_check(tmux_env, tmp_path, monkeypatch, audit_path, kind):
    """DESIGN Act 'all refuse non-Claude / unknown layout': set_mode itself reads the box first and
    refuses with the same message as interrupt, even if the modes layer would press BTab and succeed."""
    log = tmp_path / "k.jsonl"
    if kind == "non-claude":
        t = tmux_env.impostor("p", "--keylog", str(log))
    else:
        t = tmux_env.claude("p", "--unrecognised", "--keylog", str(log))
    with pytest.raises(ClarvisError) as ref:
        await A.interrupt(t.index)
    expected = str(ref.value)
    assert read_keylog(log) == []

    async def stub(*args, **kw):
        w = await tmux.resolve_tab(t.index)
        await tmux.send_keys(w.index, ["BTab"])
        return {"status": "set", "mode": "plan", "steps": 1}

    monkeypatch.setattr(modes, "cycle", stub)
    monkeypatch.setattr(modes, "set_mode", stub)
    with pytest.raises(ClarvisError) as e:
        await A.set_mode(t.index, "plan")
    assert str(e.value) == expected
    assert read_keylog(log) == []
