"""Round 2 part C: fidelity of the fake claude against the real captures (tests/fixtures/pane_win*.ansi):
titled rule, notice rows, 2 or 4 status rows, mode-line trailer, wrapped drafts, slash menu, redraw lag,
busy derived from the mode line. Tests name the DESIGN rule they prove."""
import dataclasses
import typing

import pytest

from conftest import FIXTURES, fixture_text, read_keylog
from clarvis_mcp import pane
from clarvis_mcp import tools_act as A
from clarvis_mcp import tools_read as R
from clarvis_mcp.errors import ClarvisError

WORDS = " ".join(f"word{i:02d}" for i in range(43))[:300].rstrip()  # 300 chars, spaces between words
assert 295 <= len(WORDS) <= 300
TRAILER = " · PR #4 · ← 2 agents"
NOTICES = ["✔ Update installed · Restart to update", "/rc"]


def norm(s):
    return " ".join(s.replace("\xa0", " ").split())


# ---- one schema for everything ------------------------------------------------------------------

FAKE_STATES = {
    "plain": [], "placeholder": ["--placeholder", "try me"], "draft": ["--draft", "parked"],
    "busy": ["--busy"], "permission": ["--permission"], "unrecognised": ["--unrecognised"],
    "title": ["--title", "plan-x"], "footer": ["--footer", NOTICES[0], "--footer", NOTICES[1]],
    "status2": ["--status-rows", "2"], "status4": ["--status-rows", "4"], "trailer": ["--trailer", TRAILER],
    "wrapped": ["--wrap", "--draft", WORDS], "slash-menu": ["--slash-menu", "--draft", "/co"],
    "ghost2": ["--ghost-line2", "later"],
}


def _schema(box):
    assert isinstance(box, pane.Box)
    assert [f.name for f in dataclasses.fields(box)] == ["recognised", "draft", "is_placeholder", "mode_line",
                                                          "below", "plain"]
    assert isinstance(box.recognised, bool) and isinstance(box.draft, str)
    assert isinstance(box.is_placeholder, bool) and isinstance(box.plain, str)
    assert box.mode_line is None or isinstance(box.mode_line, str)
    assert isinstance(box.below, list) and all(isinstance(x, str) for x in box.below)


@pytest.mark.parametrize("name", sorted(p.name for p in FIXTURES.glob("pane_win*.ansi")))
def test_every_real_fixture_parses_into_the_box_schema(name):
    """DESIGN Tests 'Fixtures: real captures ... for the parser': every real capture yields a full Box."""
    box = pane.parse_input_box(fixture_text(name))
    _schema(box)
    assert box.recognised


def test_every_fake_state_parses_into_the_same_box_schema(tmux_env):
    """DESIGN Tests 'Fake claude ... draws a Claude-style box': each fake state yields the same Box
    schema as a real capture (recognised or refused, never a different shape)."""
    for state, flags in FAKE_STATES.items():
        t = tmux_env.claude(f"s-{state}", *flags)
        box = pane.parse_input_box(tmux_env.ansi(t))
        _schema(box)
        assert box.recognised is (state != "unrecognised"), state


# ---- parse_input_box / tab_status over the variants ----------------------------------------------

@pytest.fixture
def base_mode_line(tmux_env):
    t = tmux_env.claude("base", "--mode", "bypass")
    return pane.parse_input_box(tmux_env.ansi(t)).mode_line


@pytest.mark.parametrize("flags", [
    ["--title", "plan-claude-talk-tmux-mcp"],
    ["--footer", NOTICES[0]],
    ["--footer", NOTICES[0], "--footer", NOTICES[1]],
    ["--status-rows", "2"], ["--status-rows", "4"],
    ["--wrap", "--draft", WORDS],
    ["--title", "t", "--status-rows", "4", "--footer", NOTICES[0], "--wrap", "--draft", WORDS],
], ids=lambda f: " ".join(f))
async def test_mode_line_unchanged_by_chrome_variants(tmux_env, base_mode_line, flags):
    """DESIGN pane.py 'the mode line is the row below the box carrying the mode text': a titled rule,
    notice rows, 2 or 4 status rows or a wrapped draft do not change the mode line or the mode."""
    t = tmux_env.claude("v", "--mode", "bypass", *flags)
    box = pane.parse_input_box(tmux_env.ansi(t))
    assert box.recognised and box.mode_line == base_mode_line
    st = await R.tab_status(t.index)
    assert st["mode"] == "bypass" and st["state"] == "idle"


async def test_trailer_on_mode_line(tmux_env, base_mode_line):
    """DESIGN pane.py/tab_status: a trailer on the mode line (' · PR #4 · ← 2 agents') keeps the mode."""
    t = tmux_env.claude("v", "--mode", "bypass", "--trailer", TRAILER)
    box = pane.parse_input_box(tmux_env.ansi(t))
    assert box.mode_line == base_mode_line + TRAILER
    assert (await R.tab_status(t.index))["mode"] == "bypass"


@pytest.mark.parametrize("mode", ["default", "accept-edits", "plan", "bypass", "auto"])
async def test_every_mode_with_trailer_and_footer(tmux_env, mode):
    """DESIGN set_mode/tab_status: each mode is recognised with trailer, footer and title present."""
    t = tmux_env.claude("v", "--mode", mode, "--trailer", TRAILER, "--footer", NOTICES[0], "--title", "plan-x")
    assert (await R.tab_status(t.index))["mode"] == mode


async def test_footer_notice_is_not_a_mode_line_or_model(tmux_env):
    """DESIGN pane.py: notice rows under the mode line are neither the mode line nor the model line."""
    t = tmux_env.claude("v", "--footer", "Opus update installed", "--mode", "plan")
    box = pane.parse_input_box(tmux_env.ansi(t))
    assert "plan mode on" in box.mode_line
    assert "Sonnet" in pane.model_line(box)


async def test_slash_menu_replaces_mode_line_but_box_still_parses(tmux_env):
    """DESIGN pane.py (pane_win1 shape): with a slash menu below the box the draft is still read, as a
    real draft, and the mode is simply unknown."""
    t = tmux_env.claude("v", "--slash-menu", "--draft", "/co")
    box = pane.parse_input_box(tmux_env.ansi(t))
    assert box.recognised and box.draft == "/co" and box.is_placeholder is False
    assert box.mode_line is None
    st = await R.tab_status(t.index)
    assert st["mode"] is None and st["draft"] == "/co"


async def test_wrapped_300_char_draft_read_whole(tmux_env):
    """DESIGN read_draft(tab): a 300-character draft wrapped over several box lines (continuation lines
    indented 2 spaces) comes back whole, not just its first line."""
    t = tmux_env.claude("v", "--wrap", "--draft", WORDS)
    plain = tmux_env.text(t)
    assert "\n  word" in plain  # fake really drew continuation lines
    r = await R.read_draft(t.index)
    assert r["present"] is True and norm(r["draft"]) == WORDS
    assert norm((await R.tab_status(t.index))["draft"]) == WORDS


# ---- busy is derived from the mode line ----------------------------------------------------------------

def test_spinner_line_does_not_say_esc_to_interrupt(tmux_env):
    """DESIGN tab_status 'working while esc to interrupt is up' (real pane_win3): the spinner line carries no
    'esc to interrupt'; the mode line does."""
    t = tmux_env.claude("b", "--busy")
    lines = tmux_env.text(t).splitlines()
    spin = [l for l in lines if "Working" in l]
    assert spin and "esc to interrupt" not in spin[0]
    assert [l for l in lines if "esc to interrupt" in l and "bypass" not in l and "shortcuts" in l]


@pytest.mark.parametrize("name,busy", [("pane_win0.ansi", False), ("pane_win1.ansi", False),
                                       ("pane_win2.ansi", False), ("pane_win3.ansi", True)])
def test_is_busy_on_real_captures(name, busy):
    """DESIGN tab_status: pane_win3 is working (mode line 'esc to interrupt'); the others are idle."""
    assert pane.is_busy(pane.parse_input_box(fixture_text(name))) is busy


async def test_spinner_alone_is_not_busy():
    """DESIGN tab_status: busy comes from the mode line, not from a spinner glyph alone."""
    rule = "─" * 80
    ansi = "\n".join(["✻ Unfurling… (5s · ↓ 535 tokens)", rule, "❯\xa0", rule, "  ⏵⏵ bypass permissions on (shift+tab to cycle)"])
    assert pane.is_busy(pane.parse_input_box(ansi)) is False


async def test_busy_then_interrupt_goes_idle(tmux_env):
    """DESIGN interrupt(tab) — Escape, and tab_status: after Escape the working state clears."""
    t = tmux_env.claude("b", "--busy", "--trailer", TRAILER)
    assert (await R.tab_status(t.index))["state"] == "busy"
    await A.interrupt(t.index)
    tmux_env.wait_for(t, "Interrupted by user")
    assert (await R.tab_status(t.index))["state"] == "idle"


def test_fake_escape_when_idle_prints_nothing(tmux_env):
    """Fake fidelity: Escape on an idle box does not print 'Interrupted' (real Claude has nothing to interrupt)."""
    t = tmux_env.claude("i")
    tmux_env.keys(t, "Escape")
    assert "Interrupted" not in tmux_env.text(t)


async def test_interrupt_on_idle_tab_prints_no_interrupt_notice(tmux_env):
    """DESIGN interrupt(tab): sending Escape to an idle tab leaves no 'Interrupted' line."""
    t = tmux_env.claude("i")
    await A.interrupt(t.index)
    tmux_env.keys(t, "x", literal=True)
    assert "Interrupted" not in tmux_env.text(t)


# ---- wrapped drafts and C-u ----------------------------------------------------------------------------

def test_fake_cu_clears_only_current_visual_line(tmux_env):
    """Fake fidelity: C-u on a wrapped draft removes only the last visual line; repeating empties it."""
    t = tmux_env.claude("w", "--wrap", "--draft", WORDS)
    before = norm(pane.parse_input_box(tmux_env.ansi(t)).draft)
    tmux_env.keys(t, "C-u")
    after = norm(pane.parse_input_box(tmux_env.ansi(t)).draft)
    assert after and len(after) < len(before) and before.startswith(after)
    for _ in range(6):
        tmux_env.keys(t, "C-u")
    assert pane.parse_input_box(tmux_env.ansi(t)).draft == ""


async def test_clear_draft_on_wrapped_draft_empties_or_raises(tmux_env, keylog):
    """DESIGN clear_draft 'C-u, verify empty': when one C-u leaves part of a wrapped draft, clear_draft
    keeps clearing until empty, or raises. It never reports success with text left."""
    t = tmux_env.claude("w", "--wrap", "--draft", WORDS, "--keylog", str(keylog))
    try:
        await A.clear_draft(t.index)
    except ClarvisError:
        return
    assert pane.parse_input_box(tmux_env.ansi(t)).draft == ""


async def test_send_prompt_with_long_spaced_text_over_wrapped_box(tmux_env):
    """DESIGN send_prompt 'type, verify, Enter': a 300-char prompt that wraps in the box verifies and is sent whole."""
    t = tmux_env.claude("w", "--wrap")
    await A.send_prompt(t.index, WORDS)
    tmux_env.wait_for(t, "● got: word00")
    assert norm(tmux_env.text(t)).count("word42") >= 1  # the end of the text arrived in the 'got' echo


async def test_send_prompt_with_unbroken_long_token_over_wrapped_box(tmux_env, keylog):
    """DESIGN send_prompt 'type, verify, Enter': a prompt with an unbroken 250-char token (a URL, say)
    that the box hard-wraps must verify against what was typed, not refuse for a space that was never typed."""
    t = tmux_env.claude("w", "--wrap", "--keylog", str(keylog))
    token = "https://example.invalid/" + "a" * 226
    await A.send_prompt(t.index, token)
    tmux_env.wait_for(t, "● got: https")
    assert [k["key"] for k in read_keylog(keylog)].count("Enter") == 1


# ---- slash menu ------------------------------------------------------------------------------------------

@pytest.mark.parametrize("cmd", ["/compact", "/clear", "/model sonnet", "/effort high", "/caveman:caveman ultra"])
async def test_send_slash_lands_exact_text_with_slash_menu(tmux_env, keylog, cmd):
    """DESIGN send_slash: with a slash menu open under the box (Enter would pick the highlighted item),
    the command that lands is exactly the one asked for, never a menu neighbour like /compact-lite."""
    t = tmux_env.claude("m", "--slash-menu", "--keylog", str(keylog))
    await A.send_slash(t.index, cmd, draft=False)
    tmux_env.wait_for(t, "● got: /")
    assert f"● got: {cmd}\n" in tmux_env.text(t) + "\n"


def test_fake_slash_menu_enter_picks_highlighted(tmux_env):
    """Fake fidelity: Enter on a partial '/co' with the menu open submits the highlighted item."""
    t = tmux_env.claude("m", "--slash-menu")
    tmux_env.keys(t, "/co", literal=True)
    assert "/compact-lite" in tmux_env.text(t) and "? for shortcuts" not in tmux_env.text(t)
    tmux_env.keys(t, "Enter")
    assert "● got: /compact" in tmux_env.text(t)


# ---- lag ---------------------------------------------------------------------------------------------------

async def test_send_prompt_works_under_redraw_lag(tmux_env, keylog):
    """DESIGN send_prompt 'type, verify, Enter': a slow redraw (250 ms) delays verify but still ends in one
    Enter with the exact text."""
    t = tmux_env.claude("l", "--lag", "250", "--keylog", str(keylog))
    await A.send_prompt(t.index, "slow redraw please")
    tmux_env.wait_for(t, "● got: slow redraw please", 5)
    assert [k["key"] for k in read_keylog(keylog)].count("Enter") == 1


async def test_set_mode_works_under_redraw_lag(tmux_env):
    """DESIGN set_mode 'BTab up to 6, re-read after each': a 200 ms redraw lag still reaches the mode."""
    t = tmux_env.claude("l", "--lag", "200")
    r = await A.set_mode(t.index, "plan")
    assert r["mode"] == "plan"
