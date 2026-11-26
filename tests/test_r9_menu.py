"""Round 9: question menus (AskUserQuestion). DESIGN.md "Question menus (AskUserQuestion), real UI findings".

The fake claude's `--menu` family reproduces the real UI (tests/fixtures/menu_*): see the docstring of
tests/fake_claude.py. `test_fake_menu_screens_equal_real_fixtures` proves the fake against the captures.

INTERFACES ASSUMED (the implementer must match or raise a Test-defect):
  clarvis_mcp/menu.py   parse_menu(plain: str, styled: str) -> None | dict
      {"question": str, "step": "question"|"review", "multi_select": bool,
       "tabs": [{"name", "answered"}]   one per QUESTION tab (the Submit tab is NOT listed),
       "options": [{"n", "label", "description", "checked", "cursor", "kind"}]}   top to bottom as drawn
      kind: option | free_text | chat | submit. The multi-select "Submit" row is {"n": None, "label": "Submit",
      "kind": "submit"}; "Type something" is free_text (label may keep the single-select trailing dot, or be the
      typed text once typed); "Chat about this" is chat. Review step: options 1 "Submit answers", 2 "Cancel"
      (cursor on the highlighted one); "question" and "multi_select" are not asserted for it.
      The `❯` of the user's own prompt in the history above the menu is not a cursor.
  tools_read.tab_status / pending_permission: result["menu"] = parse_menu dict | None (key always present).
      tab_status on a menu does not raise (no 'layout not recognised'); permission is None.
      pending_permission on a menu: pending False and menu = the dict.
      roster row: row["menu"] truthy while a menu is up, None/absent otherwise.
  tools_act (all require `tab`; one audit line each, refusals included, refusal result carries "refused"):
      choose_option(tab, n=None, label=None, text=None) -> dict
          exactly one of n / label / text; n is a real int (not bool, not float); label = whole-label,
          case-insensitive, unique (no substring match); text = one line, no control characters.
          n in the rows shown (1..N, the unnumbered Submit row has no number); refusal text names the valid numbers.
          single-select: selects and the menu moves on; multi-select: toggles and result["checked"] is the checked
          set after the press (labels, or option numbers). n = Type-something row only focuses (single) or toggles
          the checkbox (multi); n = Chat about this ends the menu. On the review step n=1/2 are the two rows shown.
          Result mentions the chosen label (audit "records the label"). Without a menu: ClarvisError matching
          "no menu"; with a permission prompt the old 1/2/3 path is unchanged and label/text are refused.
          Before pressing a key it re-reads the pane; a menu that changed since the first read is refused, no key.
      menu_next(tab, direction="next"|"previous") -> dict   moves one question tab, verified from the header.
      menu_submit(tab, confirm=False) -> dict   from a multi-select question: Down to the Submit row and Enter, ends
          on the Review screen and returns its text ("Review your answers" ...). confirm=True also picks
          "1. Submit answers". On the review step: confirm False sends nothing and returns the review text;
          confirm True submits. On a SINGLE-select question tab there is no Submit row: refused, no key (answer it
          with choose_option; after the last single-select answer the menu is on the review step).
      interrupt(tab) works while a menu is up (Escape cancels the whole menu, DESIGN "Cancel is interrupt").
      Every other acting tool still refuses while a menu is up and sends no key.
      A parked draft is irrelevant to the menu tools (the menu replaces the box; the draft is back afterwards).
  Allow-list: ALLOWED_KEYS is the old set plus 4,5,6,7,8,9, Space, Left, Right (0 stays out).

Unverified in the real UI (the fake guesses; tests lock the guess, see report): digit on a single-select row = select
and advance; Enter on a multi-select option = toggle; digits and space typed as text while the cursor is on the
free-text row; Tab onto the Submit tab shows the Review screen; Enter on "Chat about this" ends the menu.
"""
import asyncio
import inspect
import json
import re

import pytest

from conftest import FIXTURES, fixture_text, read_keylog
from test_server import live, parse, provider  # noqa: F401  (fixtures + helper for the wire tests)
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from clarvis_mcp import audit, pane, tmux
from clarvis_mcp import tools_act as A
from clarvis_mcp import tools_read as R
from clarvis_mcp.errors import ClarvisError


def _menu():
    from clarvis_mcp import menu  # lazy: a missing module fails each test, not the whole file
    return menu


def names(keylog):
    return [k["key"] for k in read_keylog(keylog)]


def typed(keylog):
    return "".join(k["text"] for k in read_keylog(keylog) if k["key"] == "char")


# ---------------------------------------------------------------- pane helpers (independent of clarvis-mcp code)

def block(text: str) -> list[str]:
    """The menu part of a screen: from the tab header row to the last non-blank row; rules normalised."""
    lines = [l.rstrip() for l in text.splitlines()]
    start = next(i for i, l in enumerate(lines) if l.startswith("←"))
    out = ["<rule>" if l and set(l) == {"─"} else l for l in lines[start:]]
    while out and not out[-1]:
        out.pop()
    return out


def qline(env, tab) -> str:
    return block(env.text(tab))[2]


def wait_q(env, tab, want: str, timeout: float = 3.0) -> None:
    import time
    end = time.time() + timeout
    while time.time() < end:
        try:
            if qline(env, tab) == want:
                return
        except StopIteration:
            pass
        time.sleep(0.05)
    raise AssertionError(f"question {want!r} never shown:\n{env.text(tab)}")


def final_answers(env, tab):
    hits = re.findall(r"● got-menu: (.*)", env.text(tab))
    return json.loads(hits[-1]) if hits else None


def menu_gone(env, tab) -> bool:
    return not any(l.startswith("←") for l in env.text(tab).splitlines())


def mt(env, *flags, name="m"):
    return env.claude(name, "--menu", *flags)


def spec(*qs) -> str:
    return json.dumps(list(qs))


def single(name, question, *options, **extra):
    return {"name": name, "question": question, "multi": False, "options": list(options), **extra}


def multi(name, question, *options, **extra):
    return {"name": name, "question": question, "multi": True, "options": list(options), **extra}


def checked_set(result) -> set:
    names_ = {1: "Apple", 2: "Pear", 3: "Plum", 4: "Type something"}
    return {names_.get(x, x) if isinstance(x, int) else x for x in result["checked"]}


# ---------------------------------------------------------------- expected parse of every real fixture

ANY = "*"


def O(n, label, desc="", *, cursor=False, checked=False, kind="option"):
    return (n, label, desc, checked, cursor, kind)


def single_opts(cursor):
    rows = [O(1, "Red", "Red"), O(2, "Green", "Green"), O(3, "Blue", "Blue"),
            O(4, "Type something", kind="free_text"), O(5, "Chat about this", kind="chat")]
    return [r[:4] + (r[0] == cursor,) + r[5:] for r in rows]


def multi_opts(checked=(), cursor=1, typed_text=None, type_checked=False):
    fruit = {1: "Apple", 2: "Pear", 3: "Plum"}
    rows = [O(n, fruit[n], fruit[n], checked=n in checked) for n in (1, 2, 3)]
    rows.append(O(4, typed_text or "Type something", kind="free_text", checked=type_checked))
    rows.append(O(None, "Submit", kind="submit"))
    rows.append(O(5, "Chat about this", kind="chat"))
    return [r[:4] + ((r[5] == "submit") if cursor == "submit" else (r[0] == cursor),) + r[5:] for r in rows]


TABS0 = [("Color", False), ("Fruits", False)]
TABS_F = [("Color", False), ("Fruits", True)]
Q1, Q2 = "Which color?", "Which fruits?"
EXPECT = {
    "menu_single_q1": (Q1, "question", False, TABS0, single_opts(1)),
    "menu_single_q1_cursor2": (Q1, "question", False, TABS0, single_opts(2)),
    "menu_multi_q2": (Q2, "question", True, TABS0, multi_opts()),
    "menu_multi_q2_checked1": (Q2, "question", True, TABS_F, multi_opts({1})),
    "menu_multi_q2_after_digit2": (Q2, "question", True, TABS_F, multi_opts({1, 2})),
    "menu_multi_q2_type_focus": (Q2, "question", True, TABS_F, multi_opts({1, 2}, type_checked=True)),
    "menu_multi_q2_typed": (Q2, "question", True, TABS_F, multi_opts({1, 2}, type_checked=True)),
    "menu_multi_q2_cursor_on_type": (Q2, "question", True, TABS_F, multi_opts({1, 2}, 4, type_checked=True)),
    "menu_multi_q2_type_text": (Q2, "question", True, TABS_F, multi_opts({1, 2}, 4, "kiwi", True)),
    "menu_multi_q2_cursor_on_submit": (Q2, "question", True, TABS_F, multi_opts({1, 2}, "submit", "kiwi", True)),
    "menu_after_multi_enter": (ANY, "review", ANY, TABS_F, [
        O(1, "Submit answers", cursor=True, kind=ANY), O(2, "Cancel", kind=ANY)]),
}


def shape(m: dict) -> tuple:
    return (m["question"], m["step"], bool(m["multi_select"]),
            [(t["name"], bool(t["answered"])) for t in m["tabs"]],
            [(o["n"], o["label"], o.get("description") or "", bool(o.get("checked")), bool(o["cursor"]), o["kind"])
             for o in m["options"]])


def assert_matches(m: dict, want: tuple, where: str = "") -> None:
    assert m is not None, f"no menu parsed {where}"
    q, step, ms, tabs, opts = want
    got_q, got_step, got_ms, got_tabs, got_opts = shape(m)
    assert got_step == step, where
    if q != ANY:
        assert got_q == q, where
    if ms != ANY:
        assert got_ms == ms, where
    assert got_tabs == tabs, where
    assert len(got_opts) == len(opts), f"{where}: {got_opts}"
    for g, w in zip(got_opts, opts):
        for i, (gv, wv) in enumerate(zip(g, w)):
            if wv == ANY:
                continue
            if i == 1 and wv.startswith("Type something"):
                assert gv.rstrip(".") == wv, f"{where}: {g} vs {w}"  # single-select label keeps its dot
            else:
                assert gv == wv, f"{where}: option {g} vs {w}"


def fixture_pair(stem):
    return fixture_text(f"{stem}_plain.txt"), fixture_text(f"{stem}.ansi")


# Single-question captures (real, 2026-11-25): their expectations live in test_r16_single_question_menu.py.
# menu_real_single1_after_enter is the pane AFTER the menu ended (an ordinary box), not a menu.
SINGLE_Q_STEMS = {"menu_single_noheader", "menu_real_single1_q", "menu_real_single1_after_enter",
                  "menu_real_single_multi_q", "menu_real_single_multi_cursor_submit",
                  "menu_real_single_multi_after_submit"}


def test_every_menu_fixture_has_an_expectation():
    """DESIGN 'validated against EVERY real fixture': the table covers each menu_*_plain.txt and has its .ansi."""
    stems = {p.name[: -len("_plain.txt")] for p in FIXTURES.glob("menu_*_plain.txt")}
    assert stems == set(EXPECT) | SINGLE_Q_STEMS  # Test-defect: the single-question captures landed in fixtures
    assert all((FIXTURES / f"{s}.ansi").exists() for s in stems)


@pytest.mark.parametrize("stem", sorted(EXPECT))
def test_parse_menu_real_fixture(stem):
    """DESIGN Question menus: parse_menu reads question, step, tabs, options, checks and cursor from each capture."""
    plain, styled = fixture_pair(stem)
    assert_matches(_menu().parse_menu(plain, styled), EXPECT[stem], stem)


@pytest.mark.parametrize("stem", sorted(EXPECT))
def test_parse_menu_dict_shape(stem):
    """Interface: the documented keys exist on the dict, tabs and options; exactly one cursor row."""
    m = _menu().parse_menu(*fixture_pair(stem))
    assert {"question", "step", "multi_select", "tabs", "options"} <= set(m)
    assert all({"name", "answered"} <= set(t) for t in m["tabs"])
    assert all({"n", "label", "description", "checked", "cursor", "kind"} <= set(o) for o in m["options"])
    assert sum(1 for o in m["options"] if o["cursor"]) == 1
    assert m["step"] in ("question", "review")
    if m["step"] == "question":
        assert {o["kind"] for o in m["options"]} <= {"option", "free_text", "chat", "submit"}


@pytest.mark.parametrize("stem", ["pane_win0", "pane_win1", "pane_win2", "pane_win3"])
def test_parse_menu_none_on_real_claude_panes(stem):
    """DESIGN: menu is None when no menu is up (real captures of ordinary Claude panes)."""
    plain, styled = fixture_text(f"{stem}_plain.txt"), fixture_text(f"{stem}.ansi")
    assert _menu().parse_menu(plain, styled) is None


@pytest.mark.parametrize("plain", [
    "", "\n\n", "hello\nworld",
    " Bash command\n   echo hello\n Do you want to proceed?\n ❯ 1. Yes\n   2. Yes, and don't ask again\n   3. No\n",
    "Which color?\n❯ 1. Red\n  2. Green\n",  # looks like options but there is no tab header
])
def test_parse_menu_none_on_other_text(plain):
    """DESIGN: only a real question menu (tab header + options) parses; a permission prompt is not a menu."""
    assert _menu().parse_menu(plain, plain) is None


# ---------------------------------------------------------------- the fake against the real captures

FLOW = [
    ("menu_single_q1", []),
    ("menu_single_q1_cursor2", ["Down"]),
    ("menu_multi_q2", ["Tab"]),
    ("menu_multi_q2_checked1", ["Space"]),
    ("menu_multi_q2_after_digit2", ["2"]),
    ("menu_multi_q2_type_focus", ["4"]),
    ("menu_multi_q2_cursor_on_type", ["Down", "Down", "Down"]),
    ("menu_multi_q2_type_text", [("lit", "kiwi")]),
    ("menu_multi_q2_cursor_on_submit", ["Down"]),
    ("menu_after_multi_enter", ["Enter"]),
]


def _play(env, tab, steps):
    for s in steps:
        if isinstance(s, tuple):
            env.keys(tab, s[1], literal=True)
        else:
            env.keys(tab, s)


def test_fake_menu_screens_equal_real_fixtures(tmux_env):
    """Harness proof (DESIGN 'reproduces the real UI'): replaying the findings' keys on the fake `--menu` gives the
    same menu block, row for row, as each real capture (trailing blanks and rule width aside)."""
    t = mt(tmux_env)
    for stem, steps in FLOW:
        _play(tmux_env, t, steps)
        assert block(tmux_env.text(t)) == block(fixture_text(f"{stem}_plain.txt")), stem


def test_parse_menu_on_fake_screens_equals_fixtures(tmux_env):
    """parse_menu over the fake's captures (plain + styled, as clarvis-mcp reads them) matches the real fixtures' parse."""
    t = mt(tmux_env)
    for stem, steps in FLOW:
        _play(tmux_env, t, steps)
        got = _menu().parse_menu(tmux_env.text(t), tmux_env.ansi(t))
        assert_matches(got, EXPECT[stem], f"fake at {stem}")
        assert shape(got) == shape(_menu().parse_menu(*fixture_pair(stem))), stem


# ---------------------------------------------------------------- read tools

async def test_reads_report_menu_and_none_otherwise(tmux_env, audit_lines):
    """DESIGN 'tab_status, roster, pending_permission report menu'; no 'layout not recognised'; reads write no audit."""
    m = mt(tmux_env, name="m")
    plain = tmux_env.claude("plain", "--draft", "x")
    perm = tmux_env.claude("perm", "--permission")
    st = await R.tab_status(m.index)
    assert st["menu"]["question"] == "Which color?" and st["menu"]["step"] == "question"
    assert st["menu"] == _menu().parse_menu(tmux_env.text(m), tmux_env.ansi(m))
    assert not st["permission"]
    pp = await R.pending_permission(m.index)
    assert pp["pending"] is False and pp["menu"] == st["menu"]
    rows = {r["index"]: r for r in await R.roster()}
    assert rows[m.index]["is_claude"] is True and rows[m.index]["menu"]
    for other in (plain, perm):
        assert rows[other.index].get("menu") is None
        assert (await R.tab_status(other.index))["menu"] is None
        assert (await R.pending_permission(other.index))["menu"] is None
    assert audit_lines() == []


async def test_status_menu_tracks_the_screen(tmux_env):
    """DESIGN tab_status menu: question, checks and review step follow the pane; None again once it is gone."""
    t = mt(tmux_env, "--menu-tab", "1")
    tmux_env.keys(t, "Space")
    st = await R.tab_status(t.index)
    assert st["menu"]["multi_select"] is True
    assert [o["label"] for o in st["menu"]["options"] if o["checked"]] == ["Apple"]
    assert [x["answered"] for x in st["menu"]["tabs"]] == [False, True]
    tmux_env.keys(t, "Tab")
    assert (await R.tab_status(t.index))["menu"]["step"] == "review"
    tmux_env.keys(t, "Escape")
    st = await R.tab_status(t.index)
    assert st["menu"] is None and st["mode"] == "default"


# ---------------------------------------------------------------- signatures, allow-list

def test_menu_tool_signatures():
    """DESIGN Tools: tab is required on every acting tool; documented defaults."""
    for fn in (A.choose_option, A.menu_next, A.menu_submit):
        assert inspect.signature(fn).parameters["tab"].default is inspect.Parameter.empty
    p = inspect.signature(A.choose_option).parameters
    assert list(p)[:4] == ["tab", "n", "label", "text"]
    assert all(p[k].default is None for k in ("n", "label", "text"))
    assert inspect.signature(A.menu_next).parameters["direction"].default == "next"
    assert inspect.signature(A.menu_submit).parameters["confirm"].default is False


OLD_KEYS = {"Enter", "Escape", "Up", "Down", "Tab", "BTab", "C-c", "C-u", "1", "2", "3"}
NEW_KEYS = {"4", "5", "6", "7", "8", "9", "Space", "Left", "Right"}


def test_allowed_key_list_with_menu_keys():
    """DESIGN 'Allow-list gains digits 4-9, Space, Left, Right' (and nothing else; no 0)."""
    assert set(A.ALLOWED_KEYS) == OLD_KEYS | NEW_KEYS == set(tmux.ALLOWED_KEYS)


@pytest.mark.parametrize("key", sorted(NEW_KEYS))
async def test_tmux_layer_accepts_menu_keys(tmux_env, keylog, key):
    """DESIGN allow-list: the new keys reach the pane through tmux.send_keys."""
    t = mt(tmux_env, "--menu-tab", "1", "--keylog", str(keylog))
    await tmux.send_keys(t.index, [key])
    want = {"Space": ("char", " "), "Left": ("Left", ""), "Right": ("Right", "")}.get(key, ("char", key))
    for _ in range(40):  # the pane logs asynchronously
        if read_keylog(keylog):
            break
        await asyncio.sleep(0.05)
    assert [(k["key"], k["text"]) for k in read_keylog(keylog)] == [want]


@pytest.mark.parametrize("bad", ["0", "10", "C-d", "BSpace", "F1", "Home", "Right; x", "S-Left", "Space Space", ""])
async def test_tmux_layer_still_refuses_other_keys(tmux_env, keylog, bad):
    """DESIGN allow-list stays closed beyond the new keys."""
    t = mt(tmux_env, "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await tmux.send_keys(t.index, [bad])
    assert read_keylog(keylog) == []


# ---------------------------------------------------------------- choose_option: single-select

async def test_choose_option_single_by_n_advances(tmux_env, keylog):
    """DESIGN choose_option 'single-select selects': n=2 picks Green and the menu moves to the next question."""
    t = mt(tmux_env, "--keylog", str(keylog))
    r = await A.choose_option(t.index, n=2)
    assert "Green" in json.dumps(r)
    wait_q(tmux_env, t, "Which fruits?")
    tmux_env.keys(t, "Tab")
    assert "→ Green" in tmux_env.text(t)
    assert set(names(keylog)) <= {"Enter", "Up", "Down", "Tab", "BTab", "Left", "Right", "char"}


@pytest.mark.parametrize("label", ["Blue", "blue", "BLUE"])
async def test_choose_option_single_by_label_case_insensitive(tmux_env, label):
    """DESIGN choose_option 'label matches option text (case-insensitive)'."""
    t = mt(tmux_env)
    r = await A.choose_option(t.index, label=label)
    assert "Blue" in json.dumps(r)
    wait_q(tmux_env, t, "Which fruits?")
    tmux_env.keys(t, "Tab")
    assert "→ Blue" in tmux_env.text(t)


async def test_choose_option_by_label_sends_only_navigation_keys(tmux_env, keylog):
    """DESIGN allow-list: choosing by label never types the label letters into the pane."""
    t = mt(tmux_env, "--keylog", str(keylog))
    await A.choose_option(t.index, label="green")
    assert set(typed(keylog)) <= set("0123456789 ")


async def test_choose_option_n4_and_n5_accepted_single(tmux_env):
    """DESIGN 'n=4 and n=5 (Type something, Chat about this) accepted': 4 focuses the free-text row, 5 ends the menu
    as a chat request."""
    t = mt(tmux_env)
    await A.choose_option(t.index, n=4)
    assert qline(tmux_env, t) == "Which color?" and "❯ 4." in tmux_env.text(t)
    await A.choose_option(t.index, n=5)
    tmux_env.wait_for(t, "menu-chat")
    assert menu_gone(tmux_env, t)


async def test_choose_option_n4_and_n5_accepted_multi(tmux_env):
    """Same for a multi-select question: 4 toggles the Type-something checkbox, 5 is Chat about this."""
    t = mt(tmux_env, "--menu-tab", "1")
    r = await A.choose_option(t.index, n=4)
    assert "[✔] Type something" in tmux_env.text(t)
    assert "Type something" in checked_set(r)
    await A.choose_option(t.index, n=5)
    tmux_env.wait_for(t, "menu-chat")


# ---------------------------------------------------------------- choose_option: multi-select

async def test_choose_option_multi_toggles_and_reports_checked_set(tmux_env, keylog):
    """DESIGN 'multi-select toggles' and reports the checked set; a second press unchecks."""
    t = mt(tmux_env, "--menu-tab", "1", "--keylog", str(keylog))
    assert checked_set(await A.choose_option(t.index, n=1)) == {"Apple"}
    assert checked_set(await A.choose_option(t.index, label="pear")) == {"Apple", "Pear"}
    assert checked_set(await A.choose_option(t.index, n=1)) == {"Pear"}
    txt = tmux_env.text(t)
    assert "[ ] Apple" in txt and "[✔] Pear" in txt
    assert qline(tmux_env, t) == "Which fruits?"  # multi-select does not move on
    assert set(typed(keylog)) <= set("0123456789 ")


async def test_choose_option_multi_after_cursor_moved(tmux_env):
    """DESIGN choose_option: the target is the numbered row, not wherever the cursor happens to be."""
    t = mt(tmux_env, "--menu-tab", "1")
    tmux_env.keys(t, "Down", "Down")
    assert checked_set(await A.choose_option(t.index, n=1)) == {"Apple"}
    assert "[✔] Apple" in tmux_env.text(t) and "[ ] Plum" in tmux_env.text(t)


async def test_choose_option_after_text_entry_does_not_type_the_digit(tmux_env):
    """DESIGN choose_option: after `text` the cursor sits on the free-text row, where a digit key would be typed as
    text. A following n or label call must still toggle its row and leave the typed text alone."""
    t = mt(tmux_env, "--menu-tab", "1")
    await A.choose_option(t.index, text="kiwi")
    r = await A.choose_option(t.index, n=1)
    assert checked_set(r) >= {"Apple"}
    txt = tmux_env.text(t)
    assert "[✔] Apple" in txt and "[✔] kiwi" in txt and "kiwi1" not in txt
    await A.choose_option(t.index, label="plum")
    assert "[✔] Plum" in tmux_env.text(t) and "[✔] kiwi" in tmux_env.text(t)


# ---------------------------------------------------------------- choose_option: refusals

@pytest.mark.parametrize("n", [0, 6, 7, 99, -1])
@pytest.mark.parametrize("flags", [[], ["--menu-tab", "1"]], ids=["single", "multi"])
async def test_choose_option_n_outside_list_refused_with_valid_numbers(tmux_env, keylog, audit_lines, n, flags):
    """DESIGN 'n beyond list refused with the valid numbers': rows are 1-5 on both question kinds; no key sent."""
    t = mt(tmux_env, *flags, "--keylog", str(keylog))
    with pytest.raises(ClarvisError) as e:
        await A.choose_option(t.index, n=n)
    assert all(d in str(e.value) for d in "15")
    assert read_keylog(keylog) == []
    (line,) = audit_lines()
    assert line["tool"] == "choose_option" and "refused" in str(line["result"])


@pytest.mark.parametrize("n", [True, False, 2.0, 1.5, "2", " 2", "２", [2]], ids=repr)
async def test_choose_option_n_wrong_types_refused_in_menu(tmux_env, keylog, n):
    """DESIGN 'bool and float n refused': n must be a real int."""
    t = mt(tmux_env, "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.choose_option(t.index, n=n)
    assert read_keylog(keylog) == []
    await A.choose_option(t.index, n=2)  # control: the refusal was about n, the menu itself is drivable
    wait_q(tmux_env, t, "Which fruits?")


@pytest.mark.parametrize("label", ["purple", "Gre", "red green", "Chat", "1"])
async def test_choose_option_unknown_label_refused_naming_choices(tmux_env, keylog, label):
    """DESIGN 'ambiguous/unknown label refused': whole-label match only (no substring guessing); the refusal lists
    the labels that do exist."""
    t = mt(tmux_env, "--keylog", str(keylog))
    with pytest.raises(ClarvisError) as e:
        await A.choose_option(t.index, label=label)
    assert "Green" in str(e.value)
    assert read_keylog(keylog) == []


async def test_choose_option_ambiguous_label_refused(tmux_env, keylog):
    """DESIGN 'ambiguous label refused': two options that differ only by case both match; nothing is pressed."""
    t = mt(tmux_env, "--menu-spec", spec(single("Pick", "Pick one?", "Alpha", "alpha", "Beta")), "--keylog", str(keylog))
    with pytest.raises(ClarvisError) as e:
        await A.choose_option(t.index, label="ALPHA")
    assert "Alpha" in str(e.value)
    assert read_keylog(keylog) == []
    await A.choose_option(t.index, label="beta")  # an unambiguous label still works


@pytest.mark.parametrize("kw", [
    {}, {"n": 1, "label": "Red"}, {"n": 1, "text": "x"}, {"label": "Red", "text": "x"},
    {"n": 1, "label": "Red", "text": "x"}, {"text": ""}, {"label": ""},
], ids=lambda k: "+".join(sorted(k)) or "nothing")
async def test_choose_option_exactly_one_selector(tmux_env, keylog, kw):
    """DESIGN choose_option(tab, n=None, label=None, text=None): exactly one of n / label / text."""
    t = mt(tmux_env, "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.choose_option(t.index, **kw)
    assert read_keylog(keylog) == []


@pytest.mark.parametrize("text", ["a\nb", "a\rb", "a\tb", "a\x1bb", "a\x03b", "a\x15b", "\n", "a\x7fb"])
async def test_choose_option_text_control_chars_refused(tmux_env, keylog, text):
    """DESIGN choose_option text: one line, no newline or control character (they would act as keys)."""
    t = mt(tmux_env, "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.choose_option(t.index, text=text)
    assert read_keylog(keylog) == []


async def test_choose_option_text_without_free_text_entry_refused(tmux_env, keylog):
    """DESIGN 'text with no free-text entry refused': a question without a Type-something row."""
    t = mt(tmux_env, "--menu-spec", spec(single("Pick", "Pick one?", "A", "B", free_text=False)),
           "--keylog", str(keylog))
    with pytest.raises(ClarvisError, match="(?i)free|type"):
        await A.choose_option(t.index, text="hello")
    assert read_keylog(keylog) == []


async def test_choose_option_text_on_review_screen_refused(tmux_env, keylog):
    """DESIGN: the Review screen has no free-text entry."""
    t = mt(tmux_env, "--menu-tab", "2", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.choose_option(t.index, text="hello")
    assert read_keylog(keylog) == []


# ---------------------------------------------------------------- choose_option: free text

async def test_choose_option_text_multi_types_and_checks(tmux_env, keylog):
    """DESIGN 'text selects the free-text entry and types it ... verified': multi-select shows it checked."""
    t = mt(tmux_env, "--menu-tab", "1", "--keylog", str(keylog))
    r = await A.choose_option(t.index, text="kiwi")
    assert "[✔] kiwi" in tmux_env.text(t)
    assert "kiwi" in json.dumps(r)
    assert typed(keylog).endswith("kiwi")
    assert "Escape" not in names(keylog)


@pytest.mark.parametrize("text", ["plan 9 now", "route 66", "café ☕ naïve", "  padded  ".strip(), "x" * 90])
async def test_choose_option_text_exact_characters_digits_spaces_long(tmux_env, text):
    """DESIGN 'types it chunked and verified': digits (which are selection keys elsewhere), spaces, non-ASCII and a
    long line arrive exactly."""
    t = mt(tmux_env, "--menu-tab", "1", "--char-delay", "2")
    await A.choose_option(t.index, text=text)
    assert f"[✔] {text}" in tmux_env.text(t)
    assert "[ ] Apple" in tmux_env.text(t)  # no digit in the text toggled anything


async def test_choose_option_text_single_is_the_answer_and_advances(tmux_env):
    """DESIGN choose_option text on a single-select question: types into 'Type something.' and answers with it."""
    t = mt(tmux_env)
    r = await A.choose_option(t.index, text="Purple")
    assert "Purple" in json.dumps(r)
    wait_q(tmux_env, t, "Which fruits?")
    tmux_env.keys(t, "Tab")
    assert "→ Purple" in tmux_env.text(t)


async def test_choose_option_text_reaches_pane_never_other_tab(tmux_env):
    """DESIGN 'Never send to a tab not named': the text lands in the named menu only."""
    other = tmux_env.claude("other")
    t = mt(tmux_env, "--menu-tab", "1")
    await A.choose_option("m", text="solo")
    assert "solo" in tmux_env.text(t) and "solo" not in tmux_env.text(other)


async def test_choose_option_text_not_verified_raises(tmux_env):
    """DESIGN 'verified': if the typed text never shows on the row the call fails instead of reporting success."""
    t = mt(tmux_env, "--menu-tab", "1", "--menu-drop-text")
    with pytest.raises(ClarvisError):
        await A.choose_option(t.index, text="kiwi")
    assert "kiwi" not in tmux_env.text(t)


async def test_choose_option_selection_not_verified_raises(tmux_env):
    """DESIGN 'verifies': a pane that ignores the selection key makes the call fail, never report a toggle."""
    t = mt(tmux_env, "--menu-tab", "1", "--menu-inert")
    with pytest.raises(ClarvisError):
        await A.choose_option(t.index, n=2)
    t = mt(tmux_env, "--menu-inert", name="inert1")
    with pytest.raises(ClarvisError):
        await A.choose_option(t.index, label="Green")


# ---------------------------------------------------------------- choose_option: review step, no menu, other panes

async def test_choose_option_on_review_uses_the_two_rows_shown(tmux_env):
    """DESIGN 'validated against the options actually shown': on the Review screen 1 submits, 2 cancels."""
    a = mt(tmux_env, "--menu-tab", "2", name="a")
    b = mt(tmux_env, "--menu-tab", "2", name="b")
    with pytest.raises(ClarvisError):
        await A.choose_option(a.index, n=3)
    await A.choose_option(a.index, n=2)
    tmux_env.wait_for(a, "menu-cancelled")
    await A.choose_option(b.index, n=1)
    tmux_env.wait_for(b, "got-menu")


@pytest.mark.parametrize("kw", [{"n": 1}, {"n": 5}, {"label": "Red"}, {"text": "hi"}], ids=repr)
async def test_choose_option_no_menu_says_so(tmux_env, keylog, kw):
    """DESIGN 'no menu -> ClarvisError saying no menu is up': an idle prompt gets no key."""
    t = tmux_env.claude("c", "--draft", "keep", "--keylog", str(keylog))
    with pytest.raises(ClarvisError, match="(?i)no (question )?menu"):
        await A.choose_option(t.index, **kw)
    assert read_keylog(keylog) == []


@pytest.mark.parametrize("kw", [{"label": "Yes"}, {"text": "Yes"}, {"n": 4}, {"n": 5}, {"n": 9}], ids=repr)
async def test_choose_option_permission_prompt_only_takes_digits_1_to_3(tmux_env, keylog, kw):
    """DESIGN allow-list outside menu context: with only a permission prompt up, label, text and digits 4-9 are
    refused and no key is sent."""
    t = tmux_env.claude("c", "--permission", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.choose_option(t.index, **kw)
    assert read_keylog(keylog) == []


async def test_choose_option_permission_prompt_still_works(tmux_env, keylog):
    """Regression (existing path, DESIGN answer_permission/choose_option 1-3): digit 2 on a permission prompt."""
    t = tmux_env.claude("c", "--permission", "--keylog", str(keylog))
    await A.choose_option(t.index, 2)
    tmux_env.wait_for(t, "permission: always")
    assert typed(keylog) == "2"
    await A.choose_option(tmux_env.claude("d", "--permission").index, n=3)  # keyword form too


async def test_menu_tools_refuse_without_menu_and_send_no_key(tmux_env, keylog):
    """DESIGN: Left/Right/Space/digits are menu keys; menu_next and menu_submit refuse on a plain prompt or a
    permission prompt."""
    for flags in ([], ["--permission"], ["--draft", "d"]):
        t = tmux_env.claude("c" + str(len(flags)), *flags, "--keylog", str(keylog))
        for call in (lambda: A.menu_next(t.index), lambda: A.menu_next(t.index, "previous"),
                     lambda: A.menu_submit(t.index), lambda: A.menu_submit(t.index, confirm=True)):
            with pytest.raises(ClarvisError, match="(?i)no (question )?menu"):
                await call()
    assert read_keylog(keylog) == []


# ---------------------------------------------------------------- staleness

def _trap_first_read(monkeypatch, on_first):
    """After clarvis-mcp's FIRST pane read, run on_first() (the pane changes) but return the old screen."""
    seen = []

    def wrap(name):
        real = getattr(tmux, name)

        async def f(*a, **k):
            out = await real(*a, **k)
            if not seen:
                seen.append(1)
                on_first()
            return out
        monkeypatch.setattr(tmux, name, f)

    wrap("capture")
    wrap("capture_styled")


@pytest.mark.parametrize("call", [
    lambda i: A.choose_option(i, n=2),
    lambda i: A.choose_option(i, label="Green"),
    lambda i: A.choose_option(i, text="Purple"),
], ids=["n", "label", "text"])
async def test_stale_menu_refused_no_key(tmux_env, tmp_path, keylog, monkeypatch, audit_lines, call):
    """DESIGN 'refuses if the menu changed since read': the question changes after clarvis-mcp's first read and before any
    key; the call is refused and not one key reaches the pane (the change itself is not a logged key)."""
    ctl = tmp_path / "ctl"
    t = mt(tmux_env, "--menu-ctl", str(ctl), "--keylog", str(keylog))

    def change():
        ctl.write_text("tab 1\n")
        wait_q(tmux_env, t, "Which fruits?")

    _trap_first_read(monkeypatch, change)
    with pytest.raises(ClarvisError):
        await call(t.index)
    assert read_keylog(keylog) == []
    assert qline(tmux_env, t) == "Which fruits?" and "[ ] Apple" in tmux_env.text(t)
    (line,) = audit_lines()
    assert "refused" in str(line["result"])
    await A.choose_option(t.index, n=1)  # control: refused for staleness, not because the menu is unusable
    assert "[✔] Apple" in tmux_env.text(t)


async def test_cursor_moved_under_the_tool_never_picks_the_wrong_row(tmux_env, tmp_path, keylog, monkeypatch):
    """DESIGN choose_option 'verified': the cursor jumps after the first read. Either the call is refused with no key
    sent, or it still ends with Green answered; it never answers anything else."""
    ctl = tmp_path / "ctl"
    t = mt(tmux_env, "--menu-ctl", str(ctl), "--keylog", str(keylog))

    def change():
        ctl.write_text("cursor 3\n")
        tmux_env.wait_for(t, "❯ 4.")

    _trap_first_read(monkeypatch, change)
    try:
        await A.choose_option(t.index, n=2)
    except ClarvisError:
        assert read_keylog(keylog) == []
        await A.choose_option(t.index, n=2)  # control: a fresh call on the unchanged menu works
        wait_q(tmux_env, t, "Which fruits?")
        tmux_env.keys(t, "Tab")
        assert "→ Green" in tmux_env.text(t)
        return
    wait_q(tmux_env, t, "Which fruits?")
    tmux_env.keys(t, "Tab")
    assert "→ Green" in tmux_env.text(t)


# ---------------------------------------------------------------- menu_next

async def test_menu_next_moves_between_question_tabs(tmux_env, keylog):
    """DESIGN menu_next(tab, direction='next'): next and previous question tab, confirmed from the header."""
    t = mt(tmux_env, "--keylog", str(keylog))
    r = await A.menu_next(t.index)
    assert isinstance(r, dict)
    assert qline(tmux_env, t) == "Which fruits?"
    await A.menu_next(t.index, direction="previous")
    assert qline(tmux_env, t) == "Which color?"
    await A.menu_next(t.index, "next")
    assert qline(tmux_env, t) == "Which fruits?"
    assert set(names(keylog)) <= {"Tab", "BTab", "Left", "Right"}


async def test_menu_next_does_not_change_answers(tmux_env):
    """DESIGN menu_next only moves: a checked box stays checked when leaving and coming back."""
    t = mt(tmux_env, "--menu-tab", "1")
    await A.choose_option(t.index, n=3)
    await A.menu_next(t.index, "previous")
    await A.menu_next(t.index, "next")
    assert "[✔] Plum" in tmux_env.text(t)


@pytest.mark.parametrize("direction", ["sideways", "", None, 1, True, "nxt"], ids=repr)
async def test_menu_next_bad_direction_refused(tmux_env, keylog, direction):
    """DESIGN menu_next: direction is 'next' or 'previous'; refusal sends no key."""
    t = mt(tmux_env, "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.menu_next(t.index, direction)
    assert read_keylog(keylog) == []


async def test_menu_next_verified_from_header(tmux_env):
    """DESIGN 'verified from the header': a menu that does not move makes menu_next fail, not claim success."""
    t = mt(tmux_env, "--menu-ignore-tabs")
    with pytest.raises(ClarvisError):
        await A.menu_next(t.index)
    assert qline(tmux_env, t) == "Which color?"


# ---------------------------------------------------------------- menu_submit

async def test_menu_submit_multi_goes_to_review_and_returns_its_text(tmux_env, keylog):
    """DESIGN menu_submit(tab, confirm=False): Down to the Submit row, Enter; ends on Review and returns its text."""
    t = mt(tmux_env, "--menu-tab", "1", "--keylog", str(keylog))
    await A.choose_option(t.index, n=1)
    r = await A.menu_submit(t.index)
    txt = json.dumps(r, ensure_ascii=False)
    assert "Review your answers" in txt and "Apple" in txt
    assert block(tmux_env.text(t))[2] == "Review your answers"
    assert final_answers(tmux_env, t) is None  # confirm=False never submits
    assert "Enter" in names(keylog) and set(typed(keylog)) <= set("0123456789 ")
    assert (await R.tab_status(t.index))["menu"]["step"] == "review"


async def test_menu_submit_moves_down_from_wherever_the_cursor_is(tmux_env):
    """DESIGN menu_submit: the number of Downs comes from where the cursor is (after typing it is on the Type row)."""
    t = mt(tmux_env, "--menu-tab", "1")
    await A.choose_option(t.index, text="kiwi")
    await A.menu_submit(t.index, confirm=True)
    tmux_env.wait_for(t, "got-menu")
    assert final_answers(tmux_env, t) == {"Which fruits?": ["kiwi"]}
    b = mt(tmux_env, "--menu-tab", "1", name="b")
    await A.menu_submit(b.index, confirm=True)
    tmux_env.wait_for(b, "got-menu")
    assert final_answers(tmux_env, b) == {}


async def test_menu_submit_confirm_true_submits_answers(tmux_env, keylog):
    """DESIGN menu_submit(confirm=True): also picks '1. Submit answers'; the final answers reach Claude."""
    t = mt(tmux_env, "--keylog", str(keylog))
    await A.choose_option(t.index, label="Green")
    await A.choose_option(t.index, n=1)
    await A.choose_option(t.index, n=2)
    await A.menu_submit(t.index, confirm=True)
    tmux_env.wait_for(t, "got-menu")
    assert final_answers(tmux_env, t) == {"Which color?": "Green", "Which fruits?": ["Apple", "Pear"]}
    assert menu_gone(tmux_env, t)
    st = await R.tab_status(t.index)
    assert st["menu"] is None and st["mode"] == "default"


async def test_menu_submit_on_review_step(tmux_env, keylog):
    """DESIGN menu_submit on the Review screen: confirm=False sends nothing and returns the text; True submits."""
    t = mt(tmux_env, "--menu-tab", "1", "--keylog", str(keylog))
    await A.choose_option(t.index, n=2)
    await A.menu_submit(t.index)
    before = read_keylog(keylog)
    r = await A.menu_submit(t.index)
    assert "Review your answers" in json.dumps(r) and "Pear" in json.dumps(r)
    assert read_keylog(keylog) == before
    await A.menu_submit(t.index, confirm=True)
    tmux_env.wait_for(t, "got-menu")
    assert final_answers(tmux_env, t) == {"Which fruits?": ["Pear"]}


async def test_menu_submit_refused_on_single_select_question(tmux_env, keylog):
    """DESIGN decision: a single-select question has no Submit row (it advances on select), so menu_submit there is
    refused with no key; answer it with choose_option first."""
    t = mt(tmux_env, "--keylog", str(keylog))
    with pytest.raises(ClarvisError, match="(?i)submit|single"):
        await A.menu_submit(t.index)
    with pytest.raises(ClarvisError):
        await A.menu_submit(t.index, confirm=True)
    assert read_keylog(keylog) == []
    assert qline(tmux_env, t) == "Which color?"


async def test_single_select_only_menu_ends_on_review_then_submits(tmux_env):
    """DESIGN: after the last single-select answer the menu sits on the Review step; menu_submit(confirm=True) there
    finishes it."""
    t = mt(tmux_env, "--menu-spec", spec(single("A", "First?", "x", "y"), single("B", "Second?", "p", "q")))
    await A.choose_option(t.index, label="y")
    await A.choose_option(t.index, label="p")
    assert block(tmux_env.text(t))[2] == "Review your answers"
    assert (await R.tab_status(t.index))["menu"]["step"] == "review"
    await A.menu_submit(t.index, confirm=True)
    tmux_env.wait_for(t, "got-menu")
    assert final_answers(tmux_env, t) == {"First?": "y", "Second?": "p"}


async def test_menu_submit_verifies_review_reached(tmux_env):
    """DESIGN menu_submit 'ends on Review screen': a pane that ignores Enter makes it fail, not return."""
    t = mt(tmux_env, "--menu-tab", "1", "--menu-inert")
    with pytest.raises(ClarvisError):
        await A.menu_submit(t.index)


@pytest.mark.parametrize("confirm", ["yes", 1, 0, None, "True", [True]], ids=repr)
async def test_menu_submit_confirm_must_be_bool(tmux_env, keylog, confirm):
    """DESIGN menu_submit(tab, confirm=False): confirm is a real bool; refusal sends no key."""
    t = mt(tmux_env, "--menu-tab", "1", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.menu_submit(t.index, confirm=confirm)
    assert read_keylog(keylog) == []


# ---------------------------------------------------------------- interrupt, other tools, parked draft

async def test_interrupt_cancels_the_menu(tmux_env, keylog):
    """DESIGN 'Cancel is interrupt': Escape works while a menu is up and the whole menu goes."""
    t = mt(tmux_env, "--keylog", str(keylog))
    await A.interrupt(t.index)
    tmux_env.wait_for(t, "menu-cancelled")
    assert names(keylog) == ["Escape"] and menu_gone(tmux_env, t)
    assert (await R.tab_status(t.index))["menu"] is None


ACT_TOOLS = {
    "send_prompt": lambda i: A.send_prompt(i, "hello"),
    "write_draft": lambda i: A.write_draft(i, "hello"),
    "send_slash": lambda i: A.send_slash(i, "/compact"),
    "clear_draft": lambda i: A.clear_draft(i),
    "set_mode": lambda i: A.set_mode(i, "plan"),
    "answer_permission": lambda i: A.answer_permission(i, "allow"),
}


@pytest.mark.parametrize("tool", list(ACT_TOOLS))
async def test_other_acting_tools_refuse_while_menu_up(tmux_env, keylog, audit_lines, tool):
    """DESIGN fail closed: typing a prompt, Enter or BTab into a menu would answer it; every other acting tool
    refuses and sends no key (answer_permission never presses Enter into a menu)."""
    t = mt(tmux_env, "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await ACT_TOOLS[tool](t.index)
    assert read_keylog(keylog) == []
    (line,) = audit_lines()
    assert line["tool"] == tool and "refused" in str(line["result"])
    assert qline(tmux_env, t) == "Which color?"


async def test_parked_draft_is_irrelevant_to_the_menu(tmux_env, keylog):
    """DESIGN: the menu replaces the input box, so a parked draft neither blocks the menu tools nor is touched; it is
    back when the menu ends."""
    t = mt(tmux_env, "--draft", "keepme", "--keylog", str(keylog))
    await A.choose_option(t.index, label="red")
    await A.choose_option(t.index, n=1)
    await A.menu_submit(t.index, confirm=True)
    tmux_env.wait_for(t, "got-menu")
    got = await R.read_draft(t.index)
    assert got["draft"] == "keepme" and got["present"] is True
    assert "keepme" not in typed(keylog)


# ---------------------------------------------------------------- refusal kinds, audit

MENU_CALLS = {
    "choose_option": (lambda t: A.choose_option(t, n=1), lambda t: A.choose_option(t, n=99)),
    "menu_next": (lambda t: A.menu_next(t), lambda t: A.menu_next(t, "sideways")),
    "menu_submit": (lambda t: A.menu_submit(t, confirm=True), lambda t: A.menu_submit(t, confirm="yes")),
}


@pytest.mark.parametrize("kind", ["unknown-tab", "non-claude", "shell", "unrecognised", "bad-arg"])
@pytest.mark.parametrize("tool", list(MENU_CALLS))
async def test_every_menu_tool_refusal_kinds(tmux_env, tmp_path, audit_lines, tool, kind):
    """DESIGN Rules 'Fail closed' + 'Audit every acting call': each menu tool refuses an unknown tab, a non-Claude
    pane, a shell, an unrecognised layout and a bad argument; no key; exactly one audit line carrying the refusal."""
    good, bad = MENU_CALLS[tool]
    log = tmp_path / "k.jsonl"
    bystander = tmux_env.claude("bystander", "--menu", "--menu-tab", "1", "--keylog", str(log))
    if kind == "unknown-tab":
        call, want_tab = (lambda: good("ghost")), None
    elif kind == "non-claude":
        t = tmux_env.impostor("imp", "--menu", "--keylog", str(log))
        call, want_tab = (lambda: good(t.index)), t.index
    elif kind == "shell":
        t = tmux_env.shell("sh")
        call, want_tab = (lambda: good(t.index)), t.index
    elif kind == "unrecognised":
        t = tmux_env.claude("old", "--unrecognised", "--keylog", str(log))
        call, want_tab = (lambda: good(t.index)), t.index
    else:
        call, want_tab = (lambda: bad(bystander.index)), bystander.index
    with pytest.raises(ClarvisError):
        await call()
    assert read_keylog(log) == []
    (line,) = audit_lines()
    assert line["tool"] == tool and line["tab"] == want_tab
    assert isinstance(line["result"], dict) and "refused" in line["result"]


async def test_choose_option_audit_records_the_label(tmux_env, audit_lines):
    """DESIGN 'Audit records the chosen label': by n, by label and by text, one line each, label in the line."""
    t = mt(tmux_env, "--menu-tab", "1")
    await A.choose_option(t.index, n=2)
    await A.choose_option(t.index, label="PLUM")
    await A.choose_option("m", text="kiwi")
    a, b, c = audit_lines()
    assert a["tool"] == b["tool"] == c["tool"] == "choose_option" and a["tab"] == t.index
    assert a["args"]["n"] == 2 and "Pear" in json.dumps(a)
    assert b["args"]["label"] == "PLUM" and "Plum" in json.dumps(b["result"])
    assert c["args"]["text"] == "kiwi" and "kiwi" in json.dumps(c)
    for line in (a, b, c):
        assert "time" in line and "refused" not in str(line["result"])


async def test_menu_next_and_submit_are_audited(tmux_env, audit_lines):
    """DESIGN 'Audit every acting call': menu_next and menu_submit write one line each with their arguments."""
    t = mt(tmux_env)
    await A.menu_next(t.index, "next")
    await A.menu_submit(t.index)
    n, s = audit_lines()
    assert n["tool"] == "menu_next" and n["args"]["direction"] == "next" and n["tab"] == t.index
    assert s["tool"] == "menu_submit" and s["args"]["confirm"] is False and s["tab"] == t.index


async def test_menu_tools_need_writable_audit(tmux_env, keylog, monkeypatch, tmp_path):
    """DESIGN 'Audit must be writable before any key is sent': also for the menu tools."""
    t = mt(tmux_env, "--menu-tab", "1", "--keylog", str(keylog))
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("CLARVIS_AUDIT_PATH", str(blocker / "audit.jsonl"))
    for call in (lambda: A.choose_option(t.index, n=1), lambda: A.menu_next(t.index),
                 lambda: A.menu_submit(t.index)):
        with pytest.raises(ClarvisError):
            await call()
    assert read_keylog(keylog) == []


async def test_menu_tools_hold_the_tab_lock(tmux_env):
    """DESIGN tmux.py 'per-tab asyncio.Lock': two concurrent toggles both land (neither press is lost or doubled)."""
    t = mt(tmux_env, "--menu-tab", "1")
    done = await asyncio.gather(A.choose_option(t.index, n=1), A.choose_option(t.index, n=2),
                                A.choose_option(t.index, n=3), return_exceptions=True)
    assert not [d for d in done if isinstance(d, BaseException)], done
    txt = tmux_env.text(t)
    assert all(f"[✔] {f}" in txt for f in ("Apple", "Pear", "Plum"))


# ---------------------------------------------------------------- end to end, and over MCP

async def test_full_questionnaire_end_to_end(tmux_env, audit_lines):
    """DESIGN Question menus: answer both questions mixing n, label, text, toggle one off, review, submit."""
    t = mt(tmux_env)
    await A.choose_option(t.index, label="green")
    await A.menu_next(t.index, "previous")
    await A.choose_option(t.index, n=3)
    await A.choose_option(t.index, n=1)
    await A.choose_option(t.index, label="pear")
    await A.choose_option(t.index, n=1)
    await A.choose_option(t.index, text="kiwi")
    review = await A.menu_submit(t.index)
    assert "Review your answers" in json.dumps(review)
    assert "unanswered" not in json.dumps(review)
    await A.menu_submit(t.index, confirm=True)
    tmux_env.wait_for(t, "got-menu")
    assert final_answers(tmux_env, t) == {"Which color?": "Blue", "Which fruits?": ["Pear", "kiwi"]}
    assert all("refused" not in str(l["result"]) for l in audit_lines())


async def _call(url, token, calls):
    out = []
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            for name, args in calls:
                out.append(await s.call_tool(name, args))
    return out


async def test_menu_tools_through_wire(live, tmux_env, keylog):
    """DESIGN server.py: choose_option / menu_next / menu_submit / tab_status over MCP with a token, whole menu."""
    url, token = live
    t = mt(tmux_env, "--keylog", str(keylog))
    res = await _call(url, token, [
        ("tab_status", {"tab": "m"}),
        ("choose_option", {"tab": "m", "label": "green"}),
        ("choose_option", {"tab": "m", "n": 2}),
        ("menu_next", {"tab": "m", "direction": "previous"}),
        ("menu_next", {"tab": "m"}),
        ("choose_option", {"tab": "m", "n": 99}),
        ("menu_submit", {"tab": "m"}),
        ("menu_submit", {"tab": "m", "confirm": True}),
        ("tab_status", {"tab": "m"}),
    ])
    st, pick, pear, prev, nxt, bad, review, done, st2 = res
    assert not st.isError and parse(st)["menu"]["question"] == "Which color?"
    assert [r.isError for r in (pick, pear, prev, nxt)] == [False] * 4
    assert bad.isError and all(d in "".join(c.text for c in bad.content) for d in "15")
    assert not review.isError and "Review your answers" in "".join(c.text for c in review.content)
    assert not done.isError
    tmux_env.wait_for(t, "got-menu")
    assert final_answers(tmux_env, t) == {"Which color?": "Green", "Which fruits?": ["Pear"]}
    assert not st2.isError and parse(st2)["menu"] is None


async def test_menu_tools_through_wire_final_answers(live, tmux_env):
    """DESIGN choose_option via MCP: label, n and text arrive as named; the answers Claude would receive match."""
    url, token = live
    t = mt(tmux_env)
    res = await _call(url, token, [
        ("choose_option", {"tab": "m", "label": "green"}),
        ("choose_option", {"tab": "m", "n": 1}),
        ("choose_option", {"tab": "m", "text": "kiwi"}),
        ("menu_submit", {"tab": "m", "confirm": True}),
        ("choose_option", {"tab": "m", "n": 1, "label": "Apple"}),
        ("menu_next", {"tab": "m", "direction": "sideways"}),
    ])
    assert [r.isError for r in res] == [False, False, False, False, True, True]
    tmux_env.wait_for(t, "got-menu")
    assert final_answers(tmux_env, t) == {"Which color?": "Green", "Which fruits?": ["Apple", "kiwi"]}


async def test_menu_tool_schemas(live):
    """DESIGN Tools: argument names over the wire; only `tab` is required."""
    url, token = live
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = {t.name: t.inputSchema for t in (await s.list_tools()).tools}
    assert set(tools["choose_option"]["properties"]) == {"tab", "n", "label", "text"}
    assert set(tools["menu_next"]["properties"]) == {"tab", "direction"}
    assert set(tools["menu_submit"]["properties"]) == {"tab", "confirm"}
    for name in ("choose_option", "menu_next", "menu_submit"):
        assert tools[name]["required"] == ["tab"]
