"""Round 16: single-question question menus (AskUserQuestion), and the unparsed-menu safety net.

Real captures (tests/fixtures, 2026-11-25) show that a ONE-question SINGLE-select menu has a BARE header (` ☐ Color`:
no arrows, no Submit tab), prefixes its question line with '│ ' in one variant, footer `↑/↓ to navigate`, and ends the
moment an option is chosen: no Review screen (the answer lands in the transcript as "Answered Claude's questions").
A ONE-question MULTI-select still has the tab bar `←  ☐ Fruits  ✔ Submit  →`, a Submit row and the Review screen.

INTERFACES ASSUMED (the implementer must match or raise a Test-defect):
  menu.parse_menu(plain, styled)   accepts the bare header (checkbox + title, nothing else on the row; the row sits
      under a rule and above the question). For it: tabs == [{"name": <title>, "answered": False}], current == 0,
      step "question", multi_select False, "single_question": True; the question line's leading '│ ' is stripped;
      options as for any menu (Type something -> free_text, Chat about this -> chat). Every parsed dict carries
      "single_question"; it is not True for a multi-question menu. (A one-question MULTI-select with a tab bar:
      single_question is NOT asserted either way.) A lone checkbox row such as a todo list is not a menu.
  menu.footer_line(plain) -> str | None   the stripped screen row that holds BOTH "Enter to select" and
      "Esc to cancel", else None (the Review screen has no footer: None).
  pane.read_box on a screen that has that footer but no parsable menu and no recognised box raises ClarvisError
      containing "a question menu is up" (never "layout not recognised"). Every acting tool except interrupt goes
      through it or says the same (choose_option, menu_next, menu_submit included).
  tools_read.tab_status / pending_permission / roster: result["menu"] == {"unparsed": True, "footer": <footer row>}
      for such a screen (no raise); pending_permission pending False.
  tools_act.choose_option on a bare menu: result keys "chosen" (label, or the typed text), "n" (row number),
      "finished": True; the menu ends, no Review screen, no key after the selecting one. A multi-select toggle
      result has no truthy "finished".
  tools_act.menu_next on a bare menu: ClarvisError "single-question menu: nothing to move to", no key.
  tools_act.menu_submit on a bare menu (confirm True or False): ClarvisError "single-select single-question menus
      submit when you choose an option; use choose_option", no key.
  tools_act.interrupt: Escape works on bare menus and on the unparsed variant.
Fake claude flags used: --menu-bare, --menu-qprefix, --menu-unparsable (see tests/fake_claude.py docstring).
"""
import json
import re
import types

import pytest

from conftest import FIXTURES, fixture_text, read_keylog
from test_r9_menu import (ANY, EXPECT, SINGLE_Q_STEMS, O, Q1, Q2, assert_matches, checked_set, final_answers,
                          fixture_pair, multi, multi_opts, names, shape, single, single_opts, spec, typed)

from clarvis_mcp import pane
from clarvis_mcp import tools_act as A
from clarvis_mcp import tools_read as R
from clarvis_mcp.errors import ClarvisError


def _menu():
    from clarvis_mcp import menu  # lazy: a missing name fails each test, not the whole file
    return menu


FOOTER = "Enter to select · ↑/↓ to navigate · Esc to cancel"
NOT_A_MENU = "menu_real_single1_after_enter"
NQ = "Which color should the new widget use for its border?"
ND = ["The warm option: reads well on dark and light backgrounds, and matches the existing alert style.",
      "The calm option: good contrast, lower urgency.",
      "The neutral option: matches the existing link color and focus ring.",
      "The quiet option: the least eye-catching of the four."]
NOHEADER_Q = single("Color", NQ,
                    {"label": "Red (Recommended)", "description": ND[0].replace(", and", ",\nand")},
                    {"label": "Green", "description": ND[1]}, {"label": "Blue", "description": ND[2]},
                    {"label": "Grey", "description": ND[3]})
COLOR_Q = single("Color", "Which color?", "Red", "Green", "Blue")
FRUITS_Q = multi("Fruits", "Which fruits?", "Apple", "Pear", "Plum")

EXPECT_SINGLE = {
    "menu_single_noheader": (NQ, "question", False, [("Color", False)], [
        O(1, "Red (Recommended)", ND[0], cursor=True), O(2, "Green", ND[1]), O(3, "Blue", ND[2]), O(4, "Grey", ND[3]),
        O(5, "Type something", kind="free_text"), O(6, "Chat about this", kind="chat")]),
    "menu_real_single1_q": (Q1, "question", False, [("Color", False)], single_opts(1)),
    "menu_real_single_multi_q": (Q2, "question", True, [("Fruits", False)], multi_opts()),
    "menu_real_single_multi_cursor_submit": (Q2, "question", True, [("Fruits", True)], multi_opts({1}, "submit")),
    "menu_real_single_multi_after_submit": (ANY, "review", ANY, [("Fruits", True)], [
        O(1, "Submit answers", cursor=True, kind=ANY), O(2, "Cancel", kind=ANY)]),
}
BARE_STEMS = ["menu_single_noheader", "menu_real_single1_q"]


# ---------------------------------------------------------------- helpers

def sblock(text: str) -> list[str]:
    """The menu part of a screen (tab bar or bare header down to the footer, or to the last non-blank row)."""
    lines = [l.rstrip() for l in text.splitlines()]
    start = next(i for i, l in enumerate(lines) if l.startswith("←") or l.lstrip().startswith(("☐ ", "☒ ")))
    out = ["<rule>" if l and set(l) == {"─"} else l for l in lines[start:]]
    for i, l in enumerate(out):
        if l.startswith("Enter to select"):
            out = out[: i + 1]
            break
    while out and not out[-1]:
        out.pop()
    return out


def bare_gone(env, tab) -> bool:
    return not any(l.strip().startswith(("☐ ", "☒ ", "←")) for l in env.text(tab).splitlines())


def bare(env, *flags, name="b", q=COLOR_Q):
    return env.claude(name, "--menu", "--menu-bare", "--menu-spec", spec(q), *flags)


def one_multi(env, *flags, name="fm"):
    return env.claude(name, "--menu", "--menu-bare", "--menu-spec", spec(FRUITS_Q), *flags)


def unparsable(env, *flags, name="u"):
    return env.claude(name, "--menu-unparsable", *flags)


def selecting_keys(keylog) -> list[dict]:
    return [k for k in read_keylog(keylog) if k["key"] == "Enter" or (k["key"] == "char" and k["text"].isdigit())]


# ---------------------------------------------------------------- parse: every real fixture, old and new

def test_every_fixture_is_accounted_for():
    """Brief 6: all real menu fixtures are in the r9 table, the single-question table here, or the one non-menu."""
    stems = {p.name[: -len("_plain.txt")] for p in FIXTURES.glob("menu_*_plain.txt")}
    assert SINGLE_Q_STEMS == set(EXPECT_SINGLE) | {NOT_A_MENU}
    assert stems == set(EXPECT) | set(EXPECT_SINGLE) | {NOT_A_MENU}
    assert all((FIXTURES / f"{s}.ansi").exists() for s in stems)


@pytest.mark.parametrize("stem", sorted(EXPECT_SINGLE))
def test_parse_menu_single_question_fixture(stem):
    """Brief 1+3: bare single-select and one-question multi-select captures parse (question, tabs, options, cursor)."""
    assert_matches(_menu().parse_menu(*fixture_pair(stem)), EXPECT_SINGLE[stem], stem)


@pytest.mark.parametrize("stem", sorted(EXPECT_SINGLE))
def test_parse_menu_single_question_dict_shape(stem):
    m = _menu().parse_menu(*fixture_pair(stem))
    assert {"question", "step", "multi_select", "tabs", "options", "current", "single_question"} <= set(m)
    assert sum(1 for o in m["options"] if o["cursor"]) == 1


@pytest.mark.parametrize("stem", BARE_STEMS)
def test_bare_header_menu_is_a_single_question_menu(stem):
    """Brief 1: bare header -> tabs=[{name, answered False}], current 0, step question, single_question True."""
    m = _menu().parse_menu(*fixture_pair(stem))
    assert m["single_question"] is True
    assert m["current"] == 0 and m["step"] == "question" and m["multi_select"] is False
    assert [(t["name"], t["answered"]) for t in m["tabs"]] == [("Color", False)]
    kinds = [o["kind"] for o in m["options"]]
    assert kinds.count("free_text") == 1 and kinds[-1] == "chat"


def test_question_prefix_bar_is_stripped():
    """Brief 1: the real variant draws '│ ' before the question; it is not part of the question."""
    m = _menu().parse_menu(*fixture_pair("menu_single_noheader"))
    assert m["question"] == NQ and "│" not in m["question"]


@pytest.mark.parametrize("stem", sorted(EXPECT))
def test_multi_question_fixtures_are_not_single_question(stem):
    """Brief 1: all existing multi-question fixtures keep parsing, and are not single-question menus."""
    m = _menu().parse_menu(*fixture_pair(stem))
    assert m is not None and m.get("single_question") is not True


def test_menu_after_enter_is_an_ordinary_box():
    """Real capture: after Enter on a bare menu the menu is gone (no review): parse_menu None, the box is back."""
    plain, styled = fixture_pair(NOT_A_MENU)
    assert _menu().parse_menu(plain, styled) is None
    box = pane.parse_input_box(styled)
    assert box.recognised and box.draft == "" and "Answered Claude's questions" in plain


NOT_MENUS = {
    "todo list above the box": (
        "● Plan\n  ☐ Write the parser\n  ☐ Run the tests\n" + "─" * 40 + "\n❯\xa0\n" + "─" * 40 + "\n  ? for shortcuts\n"),
    "todo list above a permission prompt": (
        " ☐ Write the parser\n ☐ Run the tests\n Do you want to proceed?\n❯ 1. Yes\n  2. Yes, and don't ask again\n"
        "  3. No\n"),
    "header with no options": "─" * 40 + "\n ☐ Color\n\nWhich color?\n",
    "header, options, no cursor row": "─" * 40 + "\n ☐ Color\n\nWhich color?\n\n  1. Red\n  2. Green\n",
}


@pytest.mark.parametrize("name", sorted(NOT_MENUS))
def test_checkbox_rows_alone_are_not_a_menu(name):
    """Brief 1 (negative): the bare header must not turn todo lists or half a menu into a menu."""
    text = NOT_MENUS[name]
    assert _menu().parse_menu(text, text) is None


# ---------------------------------------------------------------- footer detection, unit

def _expected_footer(plain: str):
    hits = [l.strip() for l in plain.splitlines() if "Enter to select" in l and "Esc to cancel" in l]
    return hits[0] if hits else None


@pytest.mark.parametrize("stem", sorted({p.name[: -len("_plain.txt")] for p in FIXTURES.glob("menu_*_plain.txt")}
                                        | {"pane_win0", "pane_win1", "pane_win2", "pane_win3"}))
def test_footer_line_on_every_fixture(stem):
    """Brief 6: the 'Enter to select' + 'Esc to cancel' footer is found on each menu capture, absent elsewhere."""
    plain = fixture_text(f"{stem}_plain.txt")
    assert _menu().footer_line(plain) == _expected_footer(plain)


def test_every_question_state_fixture_has_the_footer():
    """Sanity of the table above: each fixture in a question state (not review, not gone) has a footer."""
    for stem in set(EXPECT) | set(EXPECT_SINGLE):
        m = _menu().parse_menu(*fixture_pair(stem))
        plain = fixture_text(f"{stem}_plain.txt")
        assert (m["step"] == "question") == (_expected_footer(plain) is not None), stem
        assert (_menu().footer_line(plain) is not None) == (m["step"] == "question"), stem


@pytest.mark.parametrize("plain", ["", "Enter to select\n", "foo Esc to cancel\n", "nothing here\nat all\n"])
def test_footer_line_needs_both_phrases(plain):
    assert _menu().footer_line(plain) is None


def _read_box_of(monkeypatch, plain: str):
    async def cap(index):
        return plain

    monkeypatch.setattr(pane.identity, "is_claude_pane", lambda w: True)
    monkeypatch.setattr(pane.tmux, "capture_styled", cap)
    return pane.read_box(types.SimpleNamespace(index=1, name="x"))


@pytest.mark.parametrize("stem", sorted(EXPECT_SINGLE))
async def test_read_box_says_a_question_menu_is_up_on_every_single_question_fixture(monkeypatch, stem):
    """Brief 1+4: bare and one-question menus are named as menus by read_box, not 'layout not recognised'."""
    with pytest.raises(ClarvisError, match="a question menu is up"):
        await _read_box_of(monkeypatch, fixture_text(f"{stem}_plain.txt"))


async def test_read_box_unparsable_menu_with_footer_is_named_a_menu(monkeypatch):
    """Brief 4: a future variant parse_menu cannot read (here: a different checkbox glyph) is still named a menu
    because both footer phrases are on screen."""
    plain = fixture_text("menu_single_noheader_plain.txt").replace("☐", "◆")
    assert _menu().parse_menu(plain, plain) is None
    with pytest.raises(ClarvisError, match="a question menu is up") as e:
        await _read_box_of(monkeypatch, plain)
    assert "layout not recognised" not in str(e.value)


async def test_read_box_without_footer_still_says_layout_not_recognised(monkeypatch):
    plain = "╭" + "─" * 40 + "╮\n│ > hi │\n╰" + "─" * 40 + "╯\n  old style footer\n"
    with pytest.raises(ClarvisError, match="layout not recognised"):
        await _read_box_of(monkeypatch, plain)
    plain = fixture_text("menu_single_noheader_plain.txt").replace("Esc to cancel", "")
    plain = plain.replace("☐", "◆")
    with pytest.raises(ClarvisError, match="layout not recognised"):
        await _read_box_of(monkeypatch, plain)


# ---------------------------------------------------------------- the fake against the real captures

def test_fake_bare_screens_equal_real_fixtures(tmux_env):
    """Harness proof (brief 5): the fake's bare single-select menu equals the real captures row for row, both the
    plain-question and the '│ '-prefixed variant."""
    plain_q = bare(tmux_env, name="p", q=single("Color", "Which color?", "Red", "Green", "Blue"))
    assert sblock(tmux_env.text(plain_q)) == sblock(fixture_text("menu_real_single1_q_plain.txt"))
    pre = bare(tmux_env, "--menu-qprefix", name="q", q=NOHEADER_Q)
    assert sblock(tmux_env.text(pre)) == sblock(fixture_text("menu_single_noheader_plain.txt"))


def test_fake_one_question_multi_screens_equal_real_fixtures(tmux_env):
    """Harness proof (brief 5): a one-question multi-select (tab bar, '↑/↓' footer, Review screen) matches."""
    t = one_multi(tmux_env)
    flow = [("menu_real_single_multi_q", []),
            ("menu_real_single_multi_cursor_submit", ["Space", "Down", "Down", "Down", "Down"]),
            ("menu_real_single_multi_after_submit", ["Enter"])]
    for stem, keys in flow:
        for k in keys:
            tmux_env.keys(t, k)
        assert sblock(tmux_env.text(t)) == sblock(fixture_text(f"{stem}_plain.txt")), stem


def test_parse_menu_on_fake_bare_screens_equals_fixtures(tmux_env):
    for stem, t in (("menu_real_single1_q", bare(tmux_env, name="p")),
                    ("menu_single_noheader", bare(tmux_env, "--menu-qprefix", name="q", q=NOHEADER_Q))):
        got = _menu().parse_menu(tmux_env.text(t), tmux_env.ansi(t))
        assert_matches(got, EXPECT_SINGLE[stem], f"fake at {stem}")
        assert shape(got) == shape(_menu().parse_menu(*fixture_pair(stem))), stem
        assert got["single_question"] is True


def test_fake_bare_enter_finishes_with_no_review(tmux_env):
    """Brief 5: Enter on option 1 ends the menu, prints the answer line, shows no Review screen (as the real
    menu_real_single1_after_enter capture)."""
    t = bare(tmux_env)
    tmux_env.keys(t, "Enter")
    txt = tmux_env.wait_for(t, "got-menu")
    assert final_answers(tmux_env, t) == {"Which color?": "Red"}
    assert "Review your answers" not in txt and bare_gone(tmux_env, t)


def test_fake_bare_digit_finishes_too(tmux_env):
    t = bare(tmux_env)
    tmux_env.keys(t, "3")
    tmux_env.wait_for(t, "got-menu")
    assert final_answers(tmux_env, t) == {"Which color?": "Blue"}


def test_fake_unparsable_variant_has_footer_and_no_box(tmux_env):
    """Harness: the unparsable layout carries the real footer and no ❯ box; parse_menu and parse_input_box refuse."""
    t = unparsable(tmux_env)
    plain, styled = tmux_env.text(t), tmux_env.ansi(t)
    assert FOOTER in plain
    assert _menu().parse_menu(plain, styled) is None
    assert not pane.parse_input_box(styled).recognised


# ---------------------------------------------------------------- reads on a bare menu

async def test_reads_report_the_bare_menu(tmux_env, audit_lines):
    """Brief 2: tab_status / pending_permission / roster report the menu with single_question True and options."""
    t = bare(tmux_env)
    want = _menu().parse_menu(tmux_env.text(t), tmux_env.ansi(t))
    assert want["single_question"] is True
    st = await R.tab_status(t.index)
    assert st["menu"] == want and not st["permission"]
    assert [o["label"] for o in st["menu"]["options"]][:3] == ["Red", "Green", "Blue"]
    pp = await R.pending_permission(t.index)
    assert pp["pending"] is False and pp["menu"] == want
    row = {r["index"]: r for r in await R.roster()}[t.index]
    assert row["is_claude"] is True and row["menu"] == want
    assert audit_lines() == []


async def test_read_draft_on_bare_menu_names_the_menu(tmux_env):
    t = bare(tmux_env)
    with pytest.raises(ClarvisError, match="a question menu is up"):
        await R.read_draft(t.index)


# ---------------------------------------------------------------- choose_option on a bare menu

@pytest.mark.parametrize("kw, label, n", [({"n": 1}, "Red", 1), ({"n": 2}, "Green", 2), ({"n": 3}, "Blue", 3),
                                          ({"label": "green"}, "Green", 2), ({"label": "BLUE"}, "Blue", 3)])
async def test_bare_choose_option_finishes_the_menu(tmux_env, keylog, audit_lines, kw, label, n):
    """Brief 2: choosing presses the digit/Enter, the menu ends, no Review, result chosen/n/finished True."""
    t = bare(tmux_env, "--keylog", str(keylog))
    r = await A.choose_option(t.index, **kw)
    assert r["chosen"] == label and r["n"] == n and r["finished"] is True
    tmux_env.wait_for(t, "got-menu")
    assert final_answers(tmux_env, t) == {"Which color?": label}
    assert bare_gone(tmux_env, t) and "Review your answers" not in tmux_env.text(t)
    assert len(selecting_keys(keylog)) == 1 and set(names(keylog)) <= {"Enter", "Up", "Down", "char"}
    (line,) = audit_lines()
    assert line["tool"] == "choose_option" and label in json.dumps(line["result"]) and "refused" not in line["result"]


async def test_bare_choose_option_picks_the_named_row_not_the_cursor_row(tmux_env):
    t = bare(tmux_env)
    tmux_env.keys(t, "Down", "Down")
    r = await A.choose_option(t.index, n=1)
    assert r["chosen"] == "Red" and r["finished"] is True
    tmux_env.wait_for(t, "got-menu")
    assert final_answers(tmux_env, t) == {"Which color?": "Red"}


async def test_bare_choose_option_text_types_verifies_and_finishes(tmux_env, keylog):
    """Brief 2: text= on the Type something row types the text, verifies it, presses Enter, finishes."""
    t = bare(tmux_env, "--keylog", str(keylog))
    r = await A.choose_option(t.index, text="teal")
    assert r["chosen"] == "teal" and r["finished"] is True and r["n"] == 4
    tmux_env.wait_for(t, "got-menu")
    assert final_answers(tmux_env, t) == {"Which color?": "teal"}
    assert bare_gone(tmux_env, t)
    assert "teal" in typed(keylog) and names(keylog)[-1] == "Enter" and names(keylog).count("Enter") == 1


async def test_bare_choose_option_text_not_taken_is_refused(tmux_env):
    """Brief 2: the typed text is verified; a pane that drops it makes the call fail, it does not return finished."""
    t = bare(tmux_env, "--menu-drop-text")
    with pytest.raises(ClarvisError, match="never showed"):
        await A.choose_option(t.index, text="teal")
    assert not bare_gone(tmux_env, t)


async def test_bare_choose_option_chat_row_ends_the_menu(tmux_env):
    t = bare(tmux_env)
    await A.choose_option(t.index, n=5)
    tmux_env.wait_for(t, "menu-chat")
    assert bare_gone(tmux_env, t)


async def test_bare_choose_option_leaves_a_parked_draft_alone(tmux_env, keylog):
    """The menu is over after the selecting key: nothing more is sent into the box that comes back."""
    t = bare(tmux_env, "--draft", "keepme", "--keylog", str(keylog))
    await A.choose_option(t.index, label="red")
    tmux_env.wait_for(t, "got-menu")
    assert "● got: keepme" not in tmux_env.text(t)
    got = await R.read_draft(t.index)
    assert got["draft"] == "keepme" and got["present"] is True
    assert "keepme" not in typed(keylog)


@pytest.mark.parametrize("n", [0, 6, 99, -1, True, 1.0, "1"], ids=repr)
async def test_bare_choose_option_bad_n_refused_no_key(tmux_env, keylog, audit_lines, n):
    t = bare(tmux_env, "--keylog", str(keylog))
    with pytest.raises(ClarvisError, match=r"not a row of this menu; rows shown: 1 Red, 2 Green, 3 Blue"):
        await A.choose_option(t.index, n=n)
    assert read_keylog(keylog) == [] and not bare_gone(tmux_env, t)
    (line,) = audit_lines()
    assert "refused" in line["result"]


@pytest.mark.parametrize("kw, why", [({"label": "Purple"}, "matches no row"), ({"label": "Re"}, "matches no row"),
                                     ({}, "exactly one"), ({"n": 1, "label": "Red"}, "exactly one")], ids=repr)
async def test_bare_choose_option_bad_selector_refused_no_key(tmux_env, keylog, kw, why):
    t = bare(tmux_env, "--keylog", str(keylog))
    with pytest.raises(ClarvisError, match=why):
        await A.choose_option(t.index, **kw)
    assert read_keylog(keylog) == []


# ---------------------------------------------------------------- menu_next / menu_submit / interrupt on a bare menu

@pytest.mark.parametrize("direction", ["next", "previous"])
async def test_bare_menu_next_refused_clearly(tmux_env, keylog, audit_lines, direction):
    t = bare(tmux_env, "--keylog", str(keylog))
    with pytest.raises(ClarvisError, match=re.escape("single-question menu: nothing to move to")):
        await A.menu_next(t.index, direction)
    assert read_keylog(keylog) == [] and not bare_gone(tmux_env, t)
    (line,) = audit_lines()
    assert "single-question menu: nothing to move to" in line["result"]["refused"]


@pytest.mark.parametrize("confirm", [False, True])
async def test_bare_menu_submit_refused_clearly(tmux_env, keylog, audit_lines, confirm):
    t = bare(tmux_env, "--keylog", str(keylog))
    msg = "single-select single-question menus submit when you choose an option; use choose_option"
    with pytest.raises(ClarvisError, match=re.escape(msg)):
        await A.menu_submit(t.index, confirm=confirm)
    assert read_keylog(keylog) == [] and not bare_gone(tmux_env, t)
    (line,) = audit_lines()
    assert msg in line["result"]["refused"]


async def test_bare_interrupt_cancels_the_menu(tmux_env, keylog):
    t = bare(tmux_env, "--keylog", str(keylog))
    await A.interrupt(t.index)
    tmux_env.wait_for(t, "menu-cancelled")
    assert names(keylog) == ["Escape"] and bare_gone(tmux_env, t)
    assert (await R.tab_status(t.index))["menu"] is None


BARE_BLOCKED = {
    "send_prompt": lambda i: A.send_prompt(i, "hello"),
    "write_draft": lambda i: A.write_draft(i, "hello"),
    "submit_draft": lambda i: A.submit_draft(i, "hello"),
    "send_slash": lambda i: A.send_slash(i, "/compact"),
    "clear_draft": lambda i: A.clear_draft(i),
    "set_mode": lambda i: A.set_mode(i, "plan"),
}


@pytest.mark.parametrize("tool", list(BARE_BLOCKED))
async def test_other_acting_tools_refuse_while_bare_menu_up(tmux_env, keylog, audit_lines, tool):
    """The bare menu is a menu: other acting tools refuse with the menu message and send no key."""
    t = bare(tmux_env, "--keylog", str(keylog))
    with pytest.raises(ClarvisError, match="a question menu is up"):
        await BARE_BLOCKED[tool](t.index)
    assert read_keylog(keylog) == []
    (line,) = audit_lines()
    assert line["tool"] == tool and "refused" in line["result"]


# ---------------------------------------------------------------- one-question MULTI-select is unchanged

async def test_one_question_multi_reads_and_toggles(tmux_env, keylog):
    """Brief 3: tab bar, Submit row, toggling; not finished by choosing."""
    t = one_multi(tmux_env, "--keylog", str(keylog))
    m = (await R.tab_status(t.index))["menu"]
    assert m["multi_select"] is True and [x["name"] for x in m["tabs"]] == ["Fruits"]
    assert [o["kind"] for o in m["options"]][-2:] == ["submit", "chat"]
    r = await A.choose_option(t.index, n=1)
    assert checked_set(r) == {"Apple"} and not r.get("finished")
    r = await A.choose_option(t.index, label="pear")
    assert checked_set(r) == {"Apple", "Pear"}
    assert not bare_gone(tmux_env, t)


async def test_one_question_multi_submit_goes_to_review_then_submits(tmux_env):
    """Brief 3: menu_submit reaches the Review screen ('Review your answers'), confirm=True submits."""
    t = one_multi(tmux_env)
    await A.choose_option(t.index, n=1)
    r = await A.menu_submit(t.index)
    assert "Review your answers" in r["review"]
    assert (await R.tab_status(t.index))["menu"]["step"] == "review"
    r = await A.menu_submit(t.index, confirm=True)
    assert r["submitted"] is True
    tmux_env.wait_for(t, "got-menu")
    assert final_answers(tmux_env, t) == {"Which fruits?": ["Apple"]}


async def test_one_question_multi_menu_next_still_moves_to_review(tmux_env):
    """Brief 3 (unchanged): the tab bar exists, so menu_next is not refused here."""
    t = one_multi(tmux_env)
    r = await A.menu_next(t.index)
    assert r["moved"] == "next" and r["step"] == "review"


# ---------------------------------------------------------------- the safety net: footer but no parsable menu

UNP_CALLS = {
    "send_prompt": lambda i: A.send_prompt(i, "hello"),
    "write_draft": lambda i: A.write_draft(i, "hello"),
    "replace_draft": lambda i: A.replace_draft(i, "hello"),
    "append_draft": lambda i: A.append_draft(i, "hello"),
    "submit_draft": lambda i: A.submit_draft(i, "hello"),
    "send_slash": lambda i: A.send_slash(i, "/compact"),
    "clear_draft": lambda i: A.clear_draft(i),
    "set_mode": lambda i: A.set_mode(i, "plan"),
    "answer_permission": lambda i: A.answer_permission(i, "allow"),
    "choose_option": lambda i: A.choose_option(i, n=1),
    "menu_next": lambda i: A.menu_next(i),
    "menu_submit": lambda i: A.menu_submit(i, confirm=True),
}


@pytest.mark.parametrize("tool", list(UNP_CALLS))
async def test_unparsed_menu_every_acting_tool_says_a_menu_is_up(tmux_env, keylog, audit_lines, tool):
    """Brief 4: footer shown, menu unparsable: each acting tool refuses with 'a question menu is up' (not 'layout
    not recognised'), sends no key, and the refusal is audited."""
    t = unparsable(tmux_env, "--keylog", str(keylog))
    with pytest.raises(ClarvisError, match="a question menu is up") as e:
        await UNP_CALLS[tool](t.index)
    assert "layout not recognised" not in str(e.value)
    assert read_keylog(keylog) == []
    (line,) = audit_lines()
    assert line["tool"] == tool and "a question menu is up" in line["result"]["refused"]


async def test_unparsed_menu_read_draft_says_a_menu_is_up(tmux_env):
    t = unparsable(tmux_env)
    with pytest.raises(ClarvisError, match="a question menu is up"):
        await R.read_draft(t.index)


async def test_unparsed_menu_reads_report_it_instead_of_raising(tmux_env, audit_lines):
    """Brief 4: tab_status / roster / pending_permission give menu == {'unparsed': True, 'footer': <footer row>}."""
    t = unparsable(tmux_env)
    want = {"unparsed": True, "footer": FOOTER}
    st = await R.tab_status(t.index)
    assert st["menu"] == want and not st["permission"]
    pp = await R.pending_permission(t.index)
    assert pp["pending"] is False and pp["menu"] == want
    row = {r["index"]: r for r in await R.roster()}[t.index]
    assert row["is_claude"] is True and row["menu"] == want
    assert audit_lines() == []


async def test_unparsed_menu_interrupt_still_works(tmux_env, keylog, audit_lines):
    """Brief 4: Escape is the one tool that still works there; the menu goes and the box is back."""
    t = unparsable(tmux_env, "--keylog", str(keylog))
    r = await A.interrupt(t.index)
    assert r == {"sent": "Escape"}
    tmux_env.wait_for(t, "menu-cancelled")
    assert names(keylog) == ["Escape"]
    st = await R.tab_status(t.index)
    assert st["menu"] is None and st["mode"] == "default"
    (line,) = audit_lines()
    assert line["tool"] == "interrupt" and "refused" not in line["result"]
