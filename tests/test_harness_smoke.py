"""Harness smoke test: proves fake_claude.py and conftest.py work. Imports nothing from clarvis_mcp/."""
import pytest

NBSP = "\xa0"


def test_server_is_throwaway(tmux_env):
    assert tmux_env.socket.startswith("clarvis-test-")
    assert "base" in tmux_env.tmux("list-windows", "-F", "#{window_name}")


def test_fake_claude_draws_box_and_types(tmux_env):
    t = tmux_env.claude("c")
    txt = tmux_env.text(t)
    assert txt.count("─" * 20) >= 2 and "❯" in txt and "? for shortcuts" in txt
    tmux_env.keys(t, "hello world", literal=True)
    assert f"❯{NBSP}hello world" in tmux_env.text(t)
    tmux_env.keys(t, "Enter")
    out = tmux_env.text(t)
    assert "● got: hello world" in out and f"❯{NBSP}hello" not in out


def test_fake_claude_btab_cycles_all_modes(tmux_env):
    t = tmux_env.claude("c")
    seen = []
    for _ in range(5):
        tmux_env.keys(t, "BTab")
        seen.append(tmux_env.text(t))
    assert "accept edits on" in seen[0] and "plan mode on" in seen[1]
    assert "bypass permissions on" in seen[2] and "auto mode on" in seen[3]
    assert "? for shortcuts" in seen[4]


def test_fake_claude_cu_and_escape(tmux_env):
    t = tmux_env.claude("c", "--busy")
    assert "esc to interrupt" in tmux_env.text(t)
    tmux_env.keys(t, "Escape")
    out = tmux_env.text(t)
    assert "Interrupted by user" in out and "Working" not in out
    tmux_env.keys(t, "junk", literal=True)
    tmux_env.keys(t, "C-u")
    assert "junk" not in tmux_env.text(t)


def test_fake_claude_flags(tmux_env, tmp_path):
    log = tmp_path / "k.jsonl"
    d = tmux_env.claude("d", "--draft", "parked", "--mode", "plan", "--keylog", str(log))
    assert f"❯{NBSP}parked" in tmux_env.text(d) and "plan mode on" in tmux_env.text(d)
    tmux_env.keys(d, "Down")
    assert '"Down"' in log.read_text()
    u = tmux_env.claude("u", "--unrecognised")
    assert "╭" in tmux_env.text(u) and "│ >" in tmux_env.text(u) and "❯" not in tmux_env.text(u)
    p = tmux_env.claude("p", "--permission")
    assert "Do you want to proceed?" in tmux_env.text(p)
    tmux_env.keys(p, "2")
    assert "permission: always" in tmux_env.text(p)


def test_wrapper_reports_claude_command_and_shell_is_bash(tmux_env):
    c = tmux_env.claude("c")
    s = tmux_env.shell("s")
    cmd = lambda t: tmux_env.tmux("display-message", "-p", "-t", f"main:{t.index}", "#{pane_current_command}").strip()
    assert cmd(c) == "claude"
    assert cmd(s) == "bash"
