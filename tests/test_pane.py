"""DESIGN.md `clarvis_mcp/pane.py` (port of an earlier parse_input_box) and the rule
"unknown input-box layout ... refused, never guessed"; parser fixtures from real captures.

Interface assumed: parse_input_box(ansi: str) -> Box with attrs recognised: bool, draft: str,
is_placeholder: bool, mode_line: str | None. mode_line is the line carrying the mode indicator
("... on (shift+tab to cycle)" or "? for shortcuts"), NOT simply the first line under the box:
the real UI puts three status-line rows between the box and the mode line (pane_win0/2/3).
"""
import pytest

from conftest import fixture_text
from clarvis_mcp.pane import parse_input_box

REAL = [
    # fixture, draft, is_placeholder   (ghost text is SGR dim; win2 dims word by word)
    ("pane_win0.ansi", "start the vm", True),
    ("pane_win2.ansi", "commit the report on a branch", True),
    ("pane_win3.ansi", "", False),  # titled top rule, empty box
]


@pytest.mark.parametrize("name,draft,placeholder", REAL)
def test_real_capture_box_and_mode_line(name, draft, placeholder):
    """DESIGN pane.py: parse real captures; mode line is found below the status rows."""
    box = parse_input_box(fixture_text(name))
    assert box.recognised
    assert box.draft == draft
    assert box.is_placeholder is placeholder
    assert "bypass permissions on" in box.mode_line


def test_real_capture_real_draft_under_slash_menu():
    """DESIGN pane.py: pane_win1 has a real (non-dim) draft '/test' and a slash menu below
    the box instead of a mode line. mode_line is not asserted (ambiguity reported)."""
    box = parse_input_box(fixture_text("pane_win1.ansi"))
    assert box.recognised
    assert box.draft == "/test"
    assert box.is_placeholder is False


def test_history_lines_with_cursor_marker_are_not_the_box():
    """DESIGN pane.py: pane_win0 history has '❯ start the vm' user lines above the box;
    only the box bounded by the last two rules counts."""
    box = parse_input_box(fixture_text("pane_win0.ansi"))
    assert box.recognised and box.draft == "start the vm"


@pytest.mark.parametrize("text", ["", "just a shell prompt$ ls\nfile\n", "╭────╮\n│ > hi │\n╰────╯\n"])
def test_unrecognised_layouts_fail_closed(text):
    """DESIGN Rules 'unknown input-box layout ... refused, never guessed'."""
    box = parse_input_box(text)
    assert box.recognised is False
    assert box.draft == ""


def test_one_rule_only_is_unrecognised():
    """DESIGN Rules fail closed: a single rule line is not a box."""
    assert parse_input_box("─" * 80 + "\n❯\xa0hello\n").recognised is False


def test_plain_fixture_without_ansi_does_not_crash():
    """DESIGN pane.py: plain captures parse without error (no SGR means no ghost signal)."""
    box = parse_input_box(fixture_text("pane_win3_plain.txt"))
    assert box.recognised and box.draft == ""


def test_fake_claude_empty_box(tmux_env):
    """DESIGN Tests 'fake claude': empty box parses as no draft, default mode line."""
    t = tmux_env.claude("c")
    box = parse_input_box(tmux_env.ansi(t))
    assert box.recognised and box.draft == "" and box.is_placeholder is False
    assert "? for shortcuts" in box.mode_line


def test_fake_claude_parked_draft(tmux_env):
    """DESIGN send_prompt 'refuses if a draft is parked': a real draft is draft, not placeholder."""
    t = tmux_env.claude("c", "--draft", "parked text")
    box = parse_input_box(tmux_env.ansi(t))
    assert box.recognised and box.draft == "parked text" and box.is_placeholder is False


def test_fake_claude_placeholder(tmux_env):
    """DESIGN pane.py: dim ghost text is a placeholder, not a draft."""
    t = tmux_env.claude("c", "--placeholder", "try something")
    box = parse_input_box(tmux_env.ansi(t))
    assert box.recognised and box.is_placeholder is True and box.draft == "try something"


def test_fake_claude_unrecognised_layout(tmux_env):
    """DESIGN Rules: old box-drawing layout is refused."""
    t = tmux_env.claude("c", "--unrecognised")
    assert parse_input_box(tmux_env.ansi(t)).recognised is False


def test_fake_claude_typed_text_is_a_draft(tmux_env):
    """DESIGN send_prompt 'type, verify': typed text shows as a real draft."""
    t = tmux_env.claude("c")
    tmux_env.keys(t, "typed here", literal=True)
    box = parse_input_box(tmux_env.ansi(t))
    assert box.draft == "typed here" and box.is_placeholder is False
