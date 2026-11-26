"""Round 6 ruling: read_tab must not show Claude Code's greyed suggestion as if typed.

Required behaviour: a real typed draft is shown exactly as before (`❯ <draft>`); when the input box
is a placeholder (dim ghost text only) the input line is rendered `❯ [suggestion, not typed] <ghost>`;
non-input lines, unrecognised boxes and non-Claude panes are unchanged; read-only, no keys sent.

Interface assumed:
  clarvis_mcp.tools_read.read_tab(tab, lines=40) -> str  (existing)
  clarvis_mcp.tools_read.mark_suggestion(plain: str, styled: str) -> str
      plain = the plain capture, styled = the same screen with SGR; returns plain with only the
      input-box line(s) of a recognised placeholder box rewritten. Separator after ❯ may be NBSP or
      space in input; the output uses `❯ [suggestion, not typed] ` (plain space) for the first line.
      For a wrapped suggestion the continuation lines must also sit inside the marker form (the exact
      continuation layout is the implementer's; tests only require nothing looks typed).
"""
import pytest

from conftest import FIXTURES, fixture_text, read_keylog
from clarvis_mcp import pane
from clarvis_mcp import tools_read as R

MARK = "[suggestion, not typed]"
LONG = " ".join(f"ghost{i:02d}" for i in range(30))  # wraps at 100 cols


def norm_lines(text):
    return [l.replace("\xa0", " ").rstrip() for l in text.splitlines()]


def input_lines(text):
    return [l for l in norm_lines(text) if l.startswith("❯")]


async def test_suggestion_only_is_marked_and_not_a_draft(tmux_env):
    """Ruling: ghost text after the prompt appears only after the marker; tab_status draft empty."""
    t = tmux_env.claude("c", "--placeholder", "add the same logic to the walkers' step too")
    out = await R.read_tab(t.index)
    assert f"❯ {MARK} add the same logic to the walkers' step too" in norm_lines(out)
    assert out.index(MARK) < out.index("add the same logic")
    assert "❯ add the same logic" not in out.replace("\xa0", " ")
    assert (await R.tab_status(t.index))["draft"] == ""


async def test_real_draft_unchanged(tmux_env):
    """Ruling: real typed drafts are shown exactly as they appear, no marker."""
    t = tmux_env.claude("c", "--draft", "parked words")
    out = await R.read_tab(t.index)
    assert "❯ parked words" in norm_lines(out)
    assert MARK not in out


async def test_empty_box_has_no_marker(tmux_env):
    """Ruling: empty input box is untouched."""
    t = tmux_env.claude("c")
    out = await R.read_tab(t.index)
    assert MARK not in out
    assert "❯" in out


async def test_same_text_suggestion_and_draft_distinguished(tmux_env):
    """Ruling: identical text is marked on the suggestion tab and plain on the typed-draft tab."""
    s = tmux_env.claude("sug", "--placeholder", "same text")
    d = tmux_env.claude("dra", "--draft", "same text")
    assert input_lines(await R.read_tab(s.index)) == [f"❯ {MARK} same text"]
    assert input_lines(await R.read_tab(d.index)) == ["❯ same text"]


async def test_wrapped_suggestion_fully_inside_marker_form(tmux_env):
    """Ruling: every line of a wrapped suggestion is inside the marker form; none looks typed."""
    t = tmux_env.claude("c", "--wrap", "--placeholder", LONG)
    box = pane.parse_input_box(tmux_env.ansi(t))
    assert box.is_placeholder  # fixture sanity: fake draws it dim
    out = await R.read_tab(t.index)
    lines = norm_lines(out)
    start = next(i for i, l in enumerate(lines) if MARK in l)
    assert lines[start].startswith(f"❯ {MARK} ghost00")
    # nothing of the suggestion before the marker line
    assert "ghost" not in "\n".join(lines[:start])
    # every word survives, in order, from the marker line on
    tail = " ".join("\n".join(lines[start:]).replace(MARK, "").split())
    assert LONG in " ".join(tail.replace("❯", "").split())
    # no line in the box looks typed: any line starting with the prompt carries the marker
    assert all(MARK in l for l in lines if l.startswith("❯") and "ghost" in l)
    # continuation lines are not bare suggestion text indistinguishable from output
    cont = [l for l in lines[start + 1:] if "ghost" in l]
    assert cont and all(MARK in l or l.startswith(" ") for l in cont)


async def test_read_tab_is_read_only(tmux_env, keylog):
    """Ruling: marking sends no keys."""
    t = tmux_env.claude("c", "--keylog", str(keylog), "--placeholder", "hint")
    await R.read_tab(t.index)
    await R.tab_status(t.index)
    assert read_keylog(keylog) == []


async def test_unrecognised_box_and_non_claude_pane_unchanged(tmux_env):
    """Ruling: unrecognised layouts and non-Claude panes are returned as before."""
    u = tmux_env.claude("u", "--unrecognised", "--placeholder", "x")
    assert MARK not in await R.read_tab(u.index)
    i = tmux_env.impostor("imp", "--placeholder", "ghosty")
    out = await R.read_tab(i.index)
    assert MARK not in out and "ghosty" in out
    s = tmux_env.shell("sh")
    tmux_env.keys(s, "echo ❯ hello", "Enter")
    assert MARK not in await R.read_tab(s.index)


# ---- pure transform on real captures -------------------------------------------------------------

PAIRS = sorted(p.name for p in FIXTURES.glob("pane_win*.ansi"))


@pytest.mark.parametrize("name", PAIRS)
def test_fixture_transform(name):
    """Ruling on real captures: placeholder boxes get the marker on the box line only; others identical."""
    styled = fixture_text(name)
    plain = fixture_text(name.replace(".ansi", "_plain.txt"))
    box = pane.parse_input_box(styled)
    out = R.mark_suggestion(plain, styled)
    before, after = norm_lines(plain), norm_lines(out)
    if not (box.recognised and box.is_placeholder):
        assert after == before
        assert MARK not in out
        return
    assert out.count(MARK) == 1
    changed = [(b, a) for b, a in zip(before, after) if b != a]
    assert len(after) == len(before) and len(changed) == 1
    b, a = changed[0]
    assert b.startswith("❯") and a == f"❯ {MARK} {box.draft}"
    # earlier history lines that show the same words (typed messages) stay as they were
    assert sum(1 for l in after if l.startswith("❯ ") and MARK not in l) == sum(
        1 for l in before if l.startswith("❯ ")) - 1
