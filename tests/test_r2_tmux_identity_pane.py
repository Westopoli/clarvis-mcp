"""Round 2 for clarvis_mcp/tmux.py, identity.py, pane.py, tools_read.py (mutation survivors + audit gaps)."""
import asyncio
import os
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from conftest import read_keylog
from clarvis_mcp import identity, pane, tmux
from clarvis_mcp import tools_read as R
from clarvis_mcp.errors import ClarvisError
from clarvis_mcp.identity import is_claude_pane


# ---- A5 identity ---------------------------------------------------------------------------

def _win(**kw):
    base = dict(index=9, name="x", cwd="/", pane_command="", pane_pid=None, pane_id=None, window_id=None)
    base.update(kw)
    return SimpleNamespace(**base)


def _ps(monkeypatch, *children: str):
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        return SimpleNamespace(stdout="\n".join(children) + ("\n" if children else ""), returncode=0)

    monkeypatch.setattr(identity.subprocess, "run", fake_run)
    return calls


@pytest.mark.parametrize("cmd", ["bash", "zsh", "node", "2.1.37"])
def test_shell_or_runtime_with_claude_child_is_claude(monkeypatch, cmd):
    """DESIGN identity.py 'ps child scan': a pane whose command is a shell, node or a version string,
    with a `claude` child process, is a Claude pane."""
    calls = _ps(monkeypatch, "claude --resume", "sleep 5")
    assert is_claude_pane(_win(pane_command=cmd, pane_pid=4242)) is True
    assert any("4242" in c for c in calls[0])


@pytest.mark.parametrize("cmd", ["bash", "node", "2.1.37"])
def test_pane_without_claude_child_is_not_claude(monkeypatch, cmd):
    """DESIGN Rules fail closed: no `claude` child, not Claude."""
    _ps(monkeypatch, "vim notes.txt", "sleep 5")
    assert is_claude_pane(_win(pane_command=cmd, pane_pid=4242)) is False
    _ps(monkeypatch)
    assert is_claude_pane(_win(pane_command=cmd, pane_pid=4242)) is False


@pytest.mark.parametrize("cmd", ["claude-foo", "/x/notclaude", "bash -c claude", "claudette", "xclaude"])
def test_lookalike_pane_commands_are_not_claude(monkeypatch, cmd):
    """DESIGN Rules fail closed: only an executable named exactly `claude` counts; look-alikes do not."""
    _ps(monkeypatch)
    assert is_claude_pane(_win(pane_command=cmd, pane_pid=None)) is False
    assert is_claude_pane(_win(pane_command=cmd, pane_pid=4242)) is False


@pytest.mark.parametrize("child", ["claude-foo", "/x/notclaude", "bash -c claude", "tail -f claude.log"])
def test_lookalike_child_is_not_claude(monkeypatch, child):
    """DESIGN Rules fail closed: a look-alike child process does not make the pane Claude."""
    _ps(monkeypatch, child)
    assert is_claude_pane(_win(pane_command="bash", pane_pid=4242)) is False


def test_full_path_claude_is_claude(monkeypatch):
    """DESIGN identity.py: the executable's basename is what counts (/usr/local/bin/claude)."""
    _ps(monkeypatch)
    assert is_claude_pane(_win(pane_command="/usr/local/bin/claude")) is True


def test_real_child_named_claude_makes_shell_pane_claude(tmp_path):
    """DESIGN identity.py 'ps child scan' with a real process tree (no mock)."""
    p = subprocess.Popen(["bash", "-c", "exec -a claude sleep 30 & wait"])
    try:
        time.sleep(0.5)
        assert is_claude_pane(_win(pane_command="bash", pane_pid=p.pid)) is True
    finally:
        subprocess.run(["pkill", "-P", str(p.pid)])
        p.kill()
    q = subprocess.Popen(["bash", "-c", "sleep 30 & wait"])
    try:
        time.sleep(0.5)
        assert is_claude_pane(_win(pane_command="bash", pane_pid=q.pid)) is False
    finally:
        subprocess.run(["pkill", "-P", str(q.pid)])
        q.kill()


# ---- A4 / A10 pane --------------------------------------------------------------------------

def test_dim_ghost_only_on_second_box_line_is_placeholder():
    """DESIGN pane.py 'ghost/placeholder text is SGR dim': dim text only on box line 2 is still a placeholder."""
    rule = "\x1b[38;5;244m" + "─" * 80 + "\x1b[39m"
    ansi = "\n".join([rule, "❯\xa0", "  \x1b[2mghost on line two\x1b[0m", rule, "  ? for shortcuts"])
    box = pane.parse_input_box(ansi)
    assert box.recognised and box.draft == "ghost on line two" and box.is_placeholder is True


def test_fake_ghost_on_line_two_only(tmux_env):
    """DESIGN pane.py: same, drawn by the fake in a real tmux capture."""
    t = tmux_env.claude("c", "--ghost-line2", "second line ghost")
    box = pane.parse_input_box(tmux_env.ansi(t))
    assert box.recognised and box.is_placeholder is True and box.draft == "second line ghost"


def test_real_line_one_with_plain_line_two_is_a_draft():
    """DESIGN pane.py: no dim anywhere means a real draft (guards against calling everything a placeholder)."""
    rule = "─" * 80
    box = pane.parse_input_box("\n".join([rule, "❯\xa0real", "  more", rule, "  ? for shortcuts"]))
    assert box.is_placeholder is False and box.draft == "real\nmore"


def test_parse_permission_one_option_is_none():
    """DESIGN pending_permission: a question with a single numbered option is not a prompt."""
    assert pane.parse_permission("Do you want to proceed?\n ❯ 1. Yes\n") is None
    two = pane.parse_permission("Do you want to proceed?\n ❯ 1. Yes\n   2. No\n")
    assert two is not None and len(two[1]) == 2


def test_parse_permission_no_options_is_none():
    """DESIGN pending_permission: a question with no options is not a prompt."""
    assert pane.parse_permission("Do you want to proceed?\n") is None


# ---- A7 resolve_tab -----------------------------------------------------------------------------

async def test_resolve_tab_true_raises(tmux_env):
    """DESIGN Tools 'A tab is a window index or name': a bool is not a tab (True must not mean window 1)."""
    tmux_env.claude("one")
    for bad in (True, False):
        with pytest.raises(ClarvisError):
            await tmux.resolve_tab(bad)


async def test_duplicate_window_names_are_ambiguous(tmux_env):
    """DESIGN Rules 'Never send to a tab not named in the call': two windows with one name raise 'ambiguous'."""
    tmux_env.claude("dup")
    tmux_env.claude("dup")
    with pytest.raises(ClarvisError, match="ambiguous"):
        await tmux.resolve_tab("dup")


@pytest.mark.parametrize("bad", ["", " ", "   ", "\t", "\n"])
async def test_blank_tabs_raise(tmux_env, bad):
    """DESIGN 'no current tab': empty or whitespace is not a tab."""
    with pytest.raises(ClarvisError):
        await tmux.resolve_tab(bad)


@pytest.mark.parametrize("bad", ["main:1", "+", "!", "{last}", "{next}", "-", "^", "$", "main:", ":1", "=main",
                                 "@1", "%1", "1.0", "-1", "²"])
async def test_tmux_target_syntax_is_not_a_tab(tmux_env, bad):
    """DESIGN tmux.py 'argv lists only': tmux target syntax (last-window, session:window, ids) is never
    interpreted; only an index or an exact window name resolves. Unknown means ClarvisError."""
    tmux_env.claude("one")
    tmux_env.claude("two")
    with pytest.raises(ClarvisError):
        await tmux.resolve_tab(bad)


# ---- A8 literal send ------------------------------------------------------------------------------

@pytest.mark.parametrize("word", ["Enter", "C-c", "Escape", "BTab"])
async def test_literal_key_names_are_typed_as_text(tmux_env, keylog, word):
    """DESIGN tmux.py send-keys -l: a literal 'Enter' or 'C-c' string is typed as characters, not pressed."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await tmux.send_keys(t.index, word, literal=True)
    tmux_env.wait_for(t, word)
    ks = read_keylog(keylog)
    assert ks and all(k["key"] == "char" for k in ks)
    assert "".join(k["text"] for k in ks) == word


async def test_named_key_is_pressed_not_typed(tmux_env, keylog):
    """DESIGN tmux.py send-keys: without literal a key name is a key."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await tmux.send_keys(t.index, ["BTab"])
    time.sleep(0.2)
    assert [k["key"] for k in read_keylog(keylog)] == ["BTab"]


# ---- A18 new_window ---------------------------------------------------------------------------------

async def test_new_window_name_metachars_run_nothing(tmux_env, tmp_path):
    """DESIGN tmux.py 'argv lists only, no shell strings': a name like 'a;touch x' creates no file."""
    marker = tmp_path / "x"
    w = await tmux.new_window("a;touch x", cwd=str(tmp_path))
    await asyncio.sleep(0.5)
    assert not marker.exists() and w.name == "a;touch x"


async def test_new_window_cwd_metachars_run_nothing(tmux_env, tmp_path):
    """DESIGN tmux.py 'argv lists only': shell syntax in cwd is a directory name, never executed."""
    marker = tmp_path / "pwned"
    d = tmp_path / "d;touch pwned;$(touch pwned);`touch pwned`"
    d.mkdir()
    w = await tmux.new_window("m", cwd=str(d))
    await asyncio.sleep(0.5)
    assert not marker.exists() and not (d / "pwned").exists()
    listed = {x.index: x for x in await tmux.list_windows()}
    assert os.path.realpath(listed[w.index].cwd) == os.path.realpath(d)


async def test_new_window_nonexistent_cwd_raises(tmux_env, tmp_path):
    """DESIGN Rules fail closed: a directory that does not exist is an error, not a silent fallback to $HOME."""
    with pytest.raises(ClarvisError):
        await tmux.new_window("ghostdir", cwd=str(tmp_path / "nope" / "deeper"))
    assert "ghostdir" not in {w.name for w in await tmux.list_windows()}


# ---- A19 read_tab -----------------------------------------------------------------------------------

@pytest.mark.parametrize("n", [0, -1, -40])
async def test_read_tab_nonpositive_lines_raise(tmux_env, n):
    """DESIGN read_tab(tab, lines=40): lines must be positive; 0 and negatives raise ClarvisError."""
    t = tmux_env.claude("c")
    with pytest.raises(ClarvisError):
        await R.read_tab(t.index, n)


async def test_read_tab_huge_lines_capped(tmux_env, monkeypatch):
    """DESIGN read_tab: an absurd line count is capped before it reaches tmux (assumed cap: 100000)."""
    t = tmux_env.claude("c")
    seen = []
    real = tmux._tmux

    async def spy(*args):
        seen.append(args)
        return await real(*args)

    monkeypatch.setattr(tmux, "_tmux", spy)
    out = await R.read_tab(t.index, 10**9)
    assert "fake claude ready" in out
    starts = [int(a[a.index("-S") + 1]) for a in seen if "capture-pane" in a]
    assert starts and all(abs(s) <= 100_000 for s in starts)


async def test_read_tab_cleans_wrapped_long_lines_and_trailing_spaces(tmux_env):
    """DESIGN read_tab 'cleaned scrollback': a line wrapped by the terminal comes back whole, and no
    line keeps trailing spaces."""
    s = tmux_env.shell("s")
    tmux_env.keys(s, "printf 'trail   \\n'; printf 'W%.0s' $(seq 1 300); echo; echo END", "Enter")
    tmux_env.wait_for(s, "END", 5)
    out = await R.read_tab(s.index, 40)
    assert "W" * 300 in out.splitlines()
    assert all(l == l.rstrip() for l in out.splitlines())
    assert "trail" in out.splitlines()
