"""Round 14: the draft package (DESIGN 'Draft package', approved 2026-11-25).

Interfaces assumed (clarvis_mcp/tools_act.py, async, like the other acting tools; tab has no default; ClarvisError on refusal):
  send_slash(tab, command, draft=True), set_manager_mode(tab, text, draft=True), set_caveman_mode(tab, level="ultra",
    draft=True): draft=True (the default) writes the line into the box (same path/checks as write_draft), presses
    nothing else, returns {"drafted": <line>, "submitted": False}. draft=False is today's behaviour: types, one Enter,
    returns {"sent": <line>}. send_prompt is unchanged (no `draft` parameter, always submits).
  replace_draft(tab, text): clears the box (clear loop), types text, verifies, never submits. Result shape is NOT
    specified by DESIGN: these tests only need a dict that does not claim a submit (no "sent", no "submitted": True).
  append_draft(tab, text): needs a real draft (refusal message names write_draft); types text after it, with one
    space inserted unless the draft ends with whitespace or text starts with one (the box is read rstripped, so the
    tests only use drafts without a trailing space); verifies the whole box. Never submits. Same result-shape note.
  submit_draft(tab, expected_text): expected_text REQUIRED (no default; None or "" refused). One Enter only if the
    box holds a real draft equal to it (whitespace-insensitive); else ClarvisError whose message contains what the box
    holds. Returns {"submitted": <text>}.
  clear_draft: C-u in batches of 5, box checked after every batch, 200 presses bound, ClarvisError after that.
  Refusals (all four tools): unknown tab (audit tab None), non-Claude pane, unrecognised layout, permission prompt up,
  question menu up: no key sent, one audit line {"refused": ...}. Edit tools also refuse empty/control text.
  Audit tool names equal the function names; send_slash/set_*_mode keep their own names for drafts too.
  Server: tools replace_draft(tab, text), append_draft(tab, text), submit_draft(tab, expected_text) and a boolean
  `draft` argument (default true) on send_slash, set_manager_mode, set_caveman_mode. run_plan's startup lines still
  submit (internal draft=False).
Slow tests shrink tools_act._VERIFY_SECONDS (as test_r4_survivors does) so a box that never empties does not take
minutes; the name is the same assumption the existing tests already make.
"""
import asyncio
import inspect
import json
import textwrap

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from conftest import read_keylog
from open_fixtures import open_env  # noqa: F401  (fixture)
from test_server import HEAD, live, parse, provider, rpc  # noqa: F401  (fixtures)
from clarvis_mcp import tools_open as T
from clarvis_mcp import tools_act as A
from clarvis_mcp import tools_read as R
from clarvis_mcp.errors import ClarvisError


def names(keylog):
    return [k["key"] for k in read_keylog(keylog)]


def typed(keylog):
    return "".join(k["text"] for k in read_keylog(keylog) if k["key"] == "char")


def enters(keylog):
    return names(keylog).count("Enter")


def norm(s):
    return "".join(s.split())


def blob(prefix, n_chars):
    """Space-separated tokens (prefix000 prefix001 ...) of at least n_chars characters: wraps over many box lines."""
    out, i = [], 0
    while len(" ".join(out)) < n_chars:
        out.append(f"{prefix}{i:03d}")
        i += 1
    return " ".join(out)


OLD300, NEW300 = blob("alpha", 300), blob("omega", 300)
OLD3000, NEW3000 = blob("alpha", 3000), blob("omega", 3000)


@pytest.fixture(autouse=True)
def _audit_in_tmp(audit_path):
    """Every test here acts: keep the audit file out of ~/.local/state/clarvis-mcp."""
    return audit_path


@pytest.fixture
def mm_home(claude_home):
    d = claude_home / "skills" / "manager-mode"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: manager-mode\n---\n")
    return claude_home


def refused(line):
    return isinstance(line["result"], dict) and ("refused" in line["result"] or "error" in line["result"])


def not_a_submit(result):
    assert isinstance(result, dict)
    assert "sent" not in result and result.get("submitted") in (None, False)


async def shows(tab, text):
    """The box holds `text` (whitespace-insensitive) and read_draft says it is a real draft."""
    d = await R.read_draft(tab)
    assert d["present"] is True and norm(d["draft"]) == norm(text), d["draft"]


# ---- signatures ---------------------------------------------------------------------------------

@pytest.mark.parametrize("fn", ["replace_draft", "append_draft", "submit_draft"])
def test_new_tools_tab_has_no_default(fn):
    """DESIGN Draft package: tab required, no 'current tab'."""
    assert inspect.signature(getattr(A, fn)).parameters["tab"].default is inspect.Parameter.empty


@pytest.mark.parametrize("fn", ["send_slash", "set_manager_mode", "set_caveman_mode"])
def test_draft_defaults_to_true(fn):
    """DESIGN Draft package: send_slash, set_manager_mode, set_caveman_mode gain draft: bool = True."""
    assert inspect.signature(getattr(A, fn)).parameters["draft"].default is True


def test_send_prompt_has_no_draft_argument():
    """DESIGN Draft package: send_prompt is unchanged (always submits)."""
    assert "draft" not in inspect.signature(A.send_prompt).parameters


def test_submit_draft_expected_text_is_required():
    """DESIGN submit_draft: expected_text is REQUIRED."""
    assert inspect.signature(A.submit_draft).parameters["expected_text"].default is inspect.Parameter.empty


# ---- draft-only defaults: send_slash, set_manager_mode, set_caveman_mode ---------------------------

CASES = {
    "send_slash": (lambda t, **k: A.send_slash(t, "/compact", **k), "/compact"),
    "set_caveman_mode": (lambda t, **k: A.set_caveman_mode(t, "lite", **k), "/caveman:caveman lite"),
    "set_manager_mode": (lambda t, **k: A.set_manager_mode(t, "plan.md", **k), "/manager-mode plan.md"),
}


@pytest.mark.parametrize("explicit", [False, True], ids=["default", "draft=True"])
@pytest.mark.parametrize("tool", list(CASES))
async def test_slash_tools_draft_by_default(tmux_env, keylog, audit_lines, mm_home, tool, explicit):
    """DESIGN Draft package: the default writes the line to the box and presses nothing; result drafted/submitted false."""
    call, line = CASES[tool]
    t = tmux_env.claude("c", "--keylog", str(keylog))
    r = await call(t.index, **({"draft": True} if explicit else {}))
    assert r == {"drafted": line, "submitted": False}
    assert await R.read_draft(t.index) == {"draft": line, "present": True, "pane_mode": "none"}
    st = await R.tab_status(t.index)
    assert st["draft"] == line and st["state"] == "idle"
    assert [row for row in await R.roster() if row["index"] == t.index][0]["draft"] is True
    await asyncio.sleep(1)
    assert "● got:" not in tmux_env.text(t)
    assert typed(keylog) == line and "Enter" not in names(keylog)
    (aud,) = audit_lines()
    assert aud["tool"] == tool and aud["tab"] == t.index and not refused(aud)
    assert aud["result"] == r


@pytest.mark.parametrize("tool", list(CASES))
async def test_slash_tools_draft_false_sends_as_before(tmux_env, keylog, audit_lines, mm_home, tool):
    """DESIGN Draft package: draft=False keeps today's behaviour: types, one Enter, result {"sent": line}."""
    call, line = CASES[tool]
    t = tmux_env.claude("c", "--keylog", str(keylog))
    r = await call(t.index, draft=False)
    assert r == {"sent": line}
    tmux_env.wait_for(t, f"● got: {line}")
    assert typed(keylog) == line and enters(keylog) == 1 and names(keylog)[-1] == "Enter"
    assert (await R.read_draft(t.index))["present"] is False
    (aud,) = audit_lines()
    assert aud["tool"] == tool and aud["tab"] == t.index and aud["result"] == r


@pytest.mark.parametrize("tool", list(CASES))
async def test_slash_tools_draft_refuses_over_real_draft(tmux_env, keylog, audit_lines, mm_home, tool):
    """DESIGN Draft package 'same path and checks as write_draft': a parked draft is refused, left intact, no key."""
    call, _ = CASES[tool]
    t = tmux_env.claude("c", "--draft", "parked", "--keylog", str(keylog))
    with pytest.raises(ClarvisError, match="(?i)draft"):
        await call(t.index)
    assert read_keylog(keylog) == []
    assert (await R.read_draft(t.index))["draft"] == "parked"
    (aud,) = audit_lines()
    assert aud["tool"] == tool and refused(aud)


@pytest.mark.parametrize("kind", ["unknown-tab", "non-claude", "unrecognised", "permission", "menu"])
@pytest.mark.parametrize("tool", list(CASES))
async def test_slash_tools_draft_refusals(tmux_env, tmp_path, audit_lines, mm_home, tool, kind):
    """DESIGN Draft package: drafting has write_draft's refusals (non-Claude, layout, permission prompt, menu)."""
    call, _ = CASES[tool]
    log = tmp_path / "k.jsonl"
    tab, want = make_tab(tmux_env, kind, log)
    with pytest.raises(ClarvisError):
        await call(tab)
    assert read_keylog(log) == []
    (aud,) = audit_lines()
    assert aud["tool"] == tool and aud["tab"] == want and refused(aud)


@pytest.mark.parametrize("bad", ["/rm -rf /", "hello there", "/model a;b", "/clear\n/model x", ""])
async def test_send_slash_draft_still_enforces_allow_list(tmux_env, keylog, claude_home, audit_lines, bad):
    """DESIGN Draft package: drafting does not widen the slash allow-list; refusal types nothing."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.send_slash(t.index, bad)
    assert read_keylog(keylog) == []
    (aud,) = audit_lines()
    assert aud["tool"] == "send_slash" and refused(aud)


async def test_drafted_slash_with_open_slash_menu_stays_a_draft(tmux_env, keylog):
    """DESIGN Draft package: with a slash menu open under the box the drafted line is still only drafted."""
    t = tmux_env.claude("m", "--slash-menu", "--keylog", str(keylog))
    r = await A.send_slash(t.index, "/compact")
    assert r == {"drafted": "/compact", "submitted": False}
    assert (await R.read_draft(t.index))["draft"] == "/compact"
    await asyncio.sleep(0.5)
    assert "● got:" not in tmux_env.text(t) and "Enter" not in names(keylog)


async def test_drafted_slash_then_send_prompt_same_text_submits_once(tmux_env, keylog):
    """DESIGN Draft package: send_prompt(tab, <same text>) over a drafted line still just presses Enter, once."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await A.send_slash(t.index, "/compact")
    r = await A.send_prompt(t.index, "/compact")
    assert r == {"sent": "/compact"}
    tmux_env.wait_for(t, "● got: /compact")
    assert tmux_env.text(t).count("● got:") == 1
    assert typed(keylog) == "/compact" and enters(keylog) == 1 and names(keylog)[-1] == "Enter"


async def test_drafted_slash_then_send_prompt_other_text_refused(tmux_env, keylog):
    """DESIGN send_prompt: a parked draft of different text is refused; the drafted line survives."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await A.send_slash(t.index, "/compact")
    with pytest.raises(ClarvisError, match="clear_draft"):
        await A.send_prompt(t.index, "something else")
    assert (await R.read_draft(t.index))["draft"] == "/compact" and "Enter" not in names(keylog)


async def test_drafted_slash_then_submit_draft(tmux_env, keylog, mm_home):
    """DESIGN Draft package: 'To submit a drafted line: submit_draft'."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await A.set_manager_mode(t.index, "plan.md")
    r = await A.submit_draft(t.index, "/manager-mode plan.md")
    assert r == {"submitted": "/manager-mode plan.md"}
    tmux_env.wait_for(t, "● got: /manager-mode plan.md")
    assert enters(keylog) == 1


# ---- run_plan startup still submits --------------------------------------------------------------

@pytest.fixture
def plan(open_env):
    p = open_env.proj / "plan.md"
    p.write_text("---\nstatus: ready\n---\n# Plan\nDo it.\n")
    return p


async def test_run_plan_startup_sequence_still_submits(open_env, plan):
    """DESIGN Draft package: internal callers (run_plan startup) pass draft=False: /model, /effort and the prompt all submit."""
    r = await T.run_plan("full", str(plan))
    assert open_env.submitted(timeout=5) == ["/model opus", "/effort high", f"Run the plan at {plan}"]
    out = open_env.t.wait_for(r["tab"], "● got: /effort high", 5)
    assert "● got: /model opus" in out


async def test_run_plan_slash_prompt_override_still_submits(open_env, plan):
    """DESIGN Draft package + run_plan: a /manager-mode prompt override is submitted, not drafted."""
    r = await T.run_plan("alpha", str(plan), prompt="/manager-mode plan.md")
    assert open_env.submitted(timeout=5) == ["/manager-mode plan.md"]
    open_env.t.wait_for(r["tab"], "● got: /manager-mode plan.md", 5)


# ---- shared refusal fixtures -------------------------------------------------------------------

def make_tab(tmux_env, kind, log):
    """(tab argument, audit tab) for a refusal kind. Panes carry a draft 'hello' so only the kind refuses."""
    if kind == "unknown-tab":
        return "ghost", None
    flags = {"permission": ["--permission", "--draft", "hello"], "menu": ["--menu", "--draft", "hello"],
             "unrecognised": ["--unrecognised", "--draft", "hello"], "non-claude": ["--draft", "hello"]}[kind]
    make = tmux_env.impostor if kind == "non-claude" else tmux_env.claude
    t = make("k", *flags, "--keylog", str(log))
    return t.index, t.index


KINDS = ["unknown-tab", "non-claude", "unrecognised", "permission", "menu"]
EDITS = {
    "replace_draft": lambda tab: A.replace_draft(tab, "hello"),
    "append_draft": lambda tab: A.append_draft(tab, " more"),
    "submit_draft": lambda tab: A.submit_draft(tab, "hello"),
}


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("tool", list(EDITS))
async def test_new_tools_refusals_send_nothing_and_audit_once(tmux_env, tmp_path, audit_lines, tool, kind):
    """DESIGN Draft package: Claude-pane/layout/permission-prompt/menu refusals; no key; refusal audited; tab None if unknown."""
    log = tmp_path / "k.jsonl"
    tab, want = make_tab(tmux_env, kind, log)
    with pytest.raises(ClarvisError):
        await EDITS[tool](tab)
    assert read_keylog(log) == []
    (aud,) = audit_lines()
    assert aud["tool"] == tool and aud["tab"] == want and refused(aud)


@pytest.mark.parametrize("tool", list(EDITS))
async def test_new_tools_refuse_missing_tab(tmux_env, audit_lines, tool):
    """DESIGN Draft package: tab required, 'there is no current tab'."""
    with pytest.raises(ClarvisError):
        await EDITS[tool](None)
    with pytest.raises(ClarvisError):
        await EDITS[tool]("")


# ---- replace_draft ---------------------------------------------------------------------------------

async def test_replace_on_empty_box_just_types(tmux_env, keylog, audit_lines):
    """DESIGN replace_draft: works on an empty box; result does not claim a submit; audited with its args."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    r = await A.replace_draft(t.index, "fresh text")
    not_a_submit(r)
    assert await R.read_draft(t.index) == {"draft": "fresh text", "present": True, "pane_mode": "none"}
    assert "Enter" not in names(keylog)
    (aud,) = audit_lines()
    assert aud["tool"] == "replace_draft" and aud["tab"] == t.index and aud["args"]["text"] == "fresh text"
    assert not refused(aud)


async def test_replace_over_short_draft_leaves_exactly_the_new_text(tmux_env, keylog):
    """DESIGN replace_draft: the explicit overwrite (write_draft refuses over a real draft)."""
    t = tmux_env.claude("c", "--draft", "old draft", "--keylog", str(keylog))
    not_a_submit(await A.replace_draft(t.index, "new text"))
    assert await R.read_draft(t.index) == {"draft": "new text", "present": True, "pane_mode": "none"}
    assert "old draft" not in tmux_env.text(t)
    ns = names(keylog)
    assert typed(keylog) == "new text" and "Enter" not in ns and ns.index("C-u") < ns.index("char")


async def test_replace_over_placeholder_ghost(tmux_env, keylog):
    """DESIGN replace_draft: ghost text is not a draft; the new text replaces it."""
    t = tmux_env.claude("c", "--placeholder", "Try something", "--keylog", str(keylog))
    await A.replace_draft(t.index, "real text")
    assert (await R.read_draft(t.index))["draft"] == "real text" and "Enter" not in names(keylog)


async def test_replace_with_the_same_text(tmux_env, keylog):
    """DESIGN replace_draft: replacing a draft by itself leaves it once, unsubmitted."""
    t = tmux_env.claude("c", "--draft", "same text", "--keylog", str(keylog))
    await A.replace_draft(t.index, "same text")
    assert (await R.read_draft(t.index))["draft"] == "same text" and "Enter" not in names(keylog)


@pytest.mark.parametrize("old,new", [(OLD300, NEW300), (OLD3000, NEW3000)], ids=["300-chars", "3000-chars"])
async def test_replace_over_long_wrapped_draft(tmux_env, keylog, monkeypatch, old, new):
    """DESIGN replace_draft + clear loop: a draft wrapping over many box lines is replaced, leaving exactly the new text."""
    monkeypatch.setattr(A, "_VERIFY_SECONDS", 0.5)
    t = tmux_env.claude("w", "--wrap", "--draft", old, "--keylog", str(keylog))
    assert "alpha000" in tmux_env.text(t)
    not_a_submit(await A.replace_draft(t.index, new))
    await shows(t.index, new)
    screen = tmux_env.text(t)
    assert "alpha" not in screen and "omega000" in screen
    assert "Enter" not in names(keylog) and "● got:" not in screen
    assert names(keylog).count("C-u") >= 5  # cleared in batches, not one press


async def test_replace_when_clearing_needs_more_than_ten_presses(tmux_env, keylog, monkeypatch):
    """DESIGN clear loop (bound 200): a box that ignores the first 12 C-u still ends with exactly the new text."""
    monkeypatch.setattr(A, "_VERIFY_SECONDS", 0.3)
    t = tmux_env.claude("c", "--draft", "stuck old", "--cu-ignore-first", "12", "--keylog", str(keylog))
    not_a_submit(await A.replace_draft(t.index, "new text"))
    assert await R.read_draft(t.index) == {"draft": "new text", "present": True, "pane_mode": "none"}
    assert names(keylog).count("C-u") >= 13 and "Enter" not in names(keylog)


async def test_replace_never_submits_even_after_a_wait(tmux_env, keylog):
    """DESIGN replace_draft 'never submits': the fake never prints '● got:' even after 1 s."""
    t = tmux_env.claude("c", "--draft", "old", "--keylog", str(keylog))
    await A.replace_draft(t.index, "do not run me")
    await asyncio.sleep(1)
    assert "● got:" not in tmux_env.text(t) and "do not run me" in tmux_env.text(t)
    assert "Enter" not in names(keylog)


async def test_replace_box_that_never_clears_errors_types_nothing(tmux_env, keylog, audit_lines, monkeypatch):
    """DESIGN replace_draft/clear loop: if the old text will not go, error (audited), nothing typed on top, no Enter."""
    monkeypatch.setattr(A, "_VERIFY_SECONDS", 0.05)
    t = tmux_env.claude("c", "--draft", "stubborn", "--ignore-cu", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.replace_draft(t.index, "new text")
    assert typed(keylog) == "" and "Enter" not in names(keylog)
    (aud,) = audit_lines()
    assert aud["tool"] == "replace_draft" and refused(aud)


async def test_replace_unverified_text_errors_no_enter(tmux_env, keylog, audit_lines):
    """DESIGN replace_draft 'verifies': if the box never holds exactly the text, ClarvisError, audited, no Enter."""
    t = tmux_env.claude("c", "--draft", "old", "--drop-chars", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.replace_draft(t.index, "hello")
    assert "Enter" not in names(keylog)
    (aud,) = audit_lines()
    assert aud["tool"] == "replace_draft" and refused(aud)


@pytest.mark.parametrize("bad", ["", "a\nb", "a\rb", "a\x1bb", "a\x03b", "a\x15b", "a\tb", None, 5])
async def test_replace_bad_text_refused_and_old_draft_untouched(tmux_env, keylog, audit_lines, bad):
    """DESIGN replace_draft (write_draft's text check): bad text is refused BEFORE the box is cleared."""
    t = tmux_env.claude("c", "--draft", "precious", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.replace_draft(t.index, bad)
    assert read_keylog(keylog) == []
    assert (await R.read_draft(t.index))["draft"] == "precious"
    (aud,) = audit_lines()
    assert aud["tool"] == "replace_draft" and aud["tab"] == t.index and refused(aud)


@pytest.mark.parametrize("text", ["-rf /tmp", "$(echo hi); `ls` | cat > x & 'q' \"d\" *", "a;b&&c"])
async def test_replace_text_arrives_verbatim(tmux_env, keylog, text):
    """DESIGN tmux 'argv lists only': dashes and shell metacharacters arrive verbatim through replace_draft."""
    t = tmux_env.claude("c", "--draft", "old", "--keylog", str(keylog))
    await A.replace_draft(t.index, text)
    assert typed(keylog) == text and (await R.read_draft(t.index))["draft"] == text


# ---- append_draft ----------------------------------------------------------------------------------

async def test_append_inserts_one_joining_space(tmux_env, keylog, audit_lines):
    """DESIGN append_draft: a single space is inserted when the draft does not end with whitespace and text does not start with one."""
    t = tmux_env.claude("c", "--draft", "alpha", "--keylog", str(keylog))
    not_a_submit(await A.append_draft(t.index, "beta"))
    assert await R.read_draft(t.index) == {"draft": "alpha beta", "present": True, "pane_mode": "none"}
    assert typed(keylog) == " beta" and "Enter" not in names(keylog)
    (aud,) = audit_lines()
    assert aud["tool"] == "append_draft" and aud["tab"] == t.index and aud["args"]["text"] == "beta"
    assert not refused(aud)


async def test_append_text_with_leading_space_gets_no_second_joiner(tmux_env, keylog):
    """DESIGN append_draft: no joiner when text starts with whitespace; the box holds one space, not two."""
    t = tmux_env.claude("c", "--draft", "alpha", "--keylog", str(keylog))
    await A.append_draft(t.index, " beta")
    assert typed(keylog) == " beta" and (await R.read_draft(t.index))["draft"] == "alpha beta"


async def test_append_after_write_draft_and_repeated(tmux_env, keylog):
    """DESIGN append_draft: composes with write_draft and with itself; the box is old+joiner+text each time."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await A.write_draft(t.index, "one")
    for word in ("two", "three", "four"):
        await A.append_draft(t.index, word)
    assert (await R.read_draft(t.index))["draft"] == "one two three four"
    assert typed(keylog) == "one two three four" and "Enter" not in names(keylog)


async def test_append_never_submits_even_after_a_wait(tmux_env, keylog):
    """DESIGN append_draft 'never submits'."""
    t = tmux_env.claude("c", "--draft", "alpha", "--keylog", str(keylog))
    await A.append_draft(t.index, "beta")
    await asyncio.sleep(1)
    assert "● got:" not in tmux_env.text(t) and "Enter" not in names(keylog)


@pytest.mark.parametrize("flags", [[], ["--placeholder", "Try something"]], ids=["empty-box", "placeholder"])
async def test_append_refuses_without_a_real_draft(tmux_env, keylog, audit_lines, flags):
    """DESIGN append_draft: refuses if there is no real draft (use write_draft); nothing typed."""
    t = tmux_env.claude("c", *flags, "--keylog", str(keylog))
    with pytest.raises(ClarvisError, match="write_draft"):
        await A.append_draft(t.index, "beta")
    assert read_keylog(keylog) == []
    assert (await R.read_draft(t.index))["present"] is False
    (aud,) = audit_lines()
    assert aud["tool"] == "append_draft" and refused(aud)


async def test_append_verifies_the_whole_box(tmux_env, keylog, audit_lines):
    """DESIGN append_draft: verifies the whole box equals old+joiner+text; typed text that never lands is an error, no Enter."""
    t = tmux_env.claude("c", "--draft", "parked", "--drop-chars", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.append_draft(t.index, "more")
    assert "Enter" not in names(keylog) and "char" in names(keylog)
    assert (await R.read_draft(t.index))["draft"] == "parked"
    (aud,) = audit_lines()
    assert aud["tool"] == "append_draft" and refused(aud)


@pytest.mark.parametrize("bad", ["", "a\nb", "a\x1bb", "a\x15b", None])
async def test_append_bad_text_refused_no_key(tmux_env, keylog, bad):
    """DESIGN append_draft (write_draft's text check): bad text sends nothing; the draft is untouched."""
    t = tmux_env.claude("c", "--draft", "alpha", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.append_draft(t.index, bad)
    assert read_keylog(keylog) == [] and (await R.read_draft(t.index))["draft"] == "alpha"


async def test_long_append_over_wrapped_box(tmux_env, keylog):
    """DESIGN append_draft + delivery chunks: a 1500-char append to a wrapped draft verifies whole, never collapses to [Pasted text]."""
    extra = blob("omega", 1500)
    t = tmux_env.claude("w", "--wrap", "--paste-collapse", "500", "--draft", OLD300, "--keylog", str(keylog))
    not_a_submit(await A.append_draft(t.index, extra))
    await shows(t.index, OLD300 + " " + extra)
    assert "[Pasted text" not in tmux_env.text(t) and typed(keylog) == " " + extra
    assert "Enter" not in names(keylog)


# ---- submit_draft ----------------------------------------------------------------------------------

async def test_submit_matching_text_presses_one_enter(tmux_env, keylog, audit_lines):
    """DESIGN submit_draft: Enter only for a real draft equal to expected_text; returns {"submitted": text}; fake prints '● got:'."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await A.write_draft(t.index, "ship it now")
    r = await A.submit_draft(t.index, "ship it now")
    assert r == {"submitted": "ship it now"}
    tmux_env.wait_for(t, "● got: ship it now")
    assert enters(keylog) == 1 and names(keylog)[-1] == "Enter" and typed(keylog) == "ship it now"
    assert (await R.read_draft(t.index))["present"] is False
    last = audit_lines()[-1]
    assert last["tool"] == "submit_draft" and last["tab"] == t.index and last["args"]["expected_text"] == "ship it now"
    assert not refused(last)


async def test_submit_matching_is_whitespace_insensitive(tmux_env, keylog):
    """DESIGN submit_draft: whitespace-insensitive like _norm."""
    t = tmux_env.claude("c", "--draft", "ship it now", "--keylog", str(keylog))
    r = await A.submit_draft(t.index, "  ship   it  now ")
    assert norm(r["submitted"]) == "shipitnow"
    tmux_env.wait_for(t, "● got: ship it now")
    assert enters(keylog) == 1


async def test_submit_long_wrapped_draft(tmux_env, keylog):
    """DESIGN submit_draft: a draft wrapping over several box lines matches its unwrapped expected_text."""
    t = tmux_env.claude("w", "--wrap", "--draft", OLD300, "--keylog", str(keylog))
    await A.submit_draft(t.index, OLD300)
    tmux_env.wait_for(t, "● got: alpha000")
    assert enters(keylog) == 1


@pytest.mark.parametrize("expected", ["ship it", "ship it now please", "Ship it now", "ship it nov", "ship", "x"])
async def test_submit_mismatch_refused_with_box_content(tmux_env, keylog, audit_lines, expected):
    """DESIGN submit_draft: a draft that is not exactly expected_text is refused; the message returns what the box holds; no Enter."""
    t = tmux_env.claude("c", "--draft", "ship it now", "--keylog", str(keylog))
    with pytest.raises(ClarvisError, match="ship it now"):
        await A.submit_draft(t.index, expected)
    assert read_keylog(keylog) == []  # not even a key: the empty Enter count is the contract
    await asyncio.sleep(0.3)
    assert "● got:" not in tmux_env.text(t) and (await R.read_draft(t.index))["draft"] == "ship it now"
    (aud,) = audit_lines()
    assert aud["tool"] == "submit_draft" and aud["tab"] == t.index and refused(aud)
    assert "ship it now" in json.dumps(aud["result"])


async def test_submit_refused_then_right_text_submits(tmux_env, keylog):
    """DESIGN submit_draft: a refusal leaves the draft parked; the right expected_text then submits once."""
    t = tmux_env.claude("c", "--draft", "ship it now", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.submit_draft(t.index, "ship it later")
    await A.submit_draft(t.index, "ship it now")
    tmux_env.wait_for(t, "● got: ship it now")
    assert enters(keylog) == 1


@pytest.mark.parametrize("expected", [None, ""], ids=["none", "empty"])
async def test_submit_without_expected_text_refused(tmux_env, keylog, audit_lines, expected):
    """DESIGN submit_draft: expected_text is REQUIRED (None/empty => refused, no Enter, audited)."""
    t = tmux_env.claude("c", "--draft", "ship it now", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.submit_draft(t.index, expected)
    assert read_keylog(keylog) == [] and (await R.read_draft(t.index))["draft"] == "ship it now"
    (aud,) = audit_lines()
    assert aud["tool"] == "submit_draft" and refused(aud)


async def test_submit_missing_argument_is_an_error_not_a_submit(tmux_env, keylog):
    """DESIGN submit_draft: calling without expected_text at all cannot submit."""
    t = tmux_env.claude("c", "--draft", "ship it now", "--keylog", str(keylog))
    with pytest.raises(TypeError):
        await A.submit_draft(t.index)
    assert read_keylog(keylog) == []


async def test_submit_after_user_edits_the_box_is_refused(tmux_env, keylog):
    """DESIGN submit_draft: the box changed between review and submit (the user typed) => refused, edit intact, no Enter."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await A.write_draft(t.index, "deploy now")
    reviewed = (await R.read_draft(t.index))["draft"]
    tmux_env.keys(t, " --force", literal=True)  # the user types into the box
    with pytest.raises(ClarvisError, match="--force"):
        await A.submit_draft(t.index, reviewed)
    assert "Enter" not in names(keylog) and "● got:" not in tmux_env.text(t)
    assert (await R.read_draft(t.index))["draft"] == "deploy now --force"


async def test_submit_after_user_clears_the_box_is_refused(tmux_env, keylog):
    """DESIGN submit_draft: an emptied box is refused, never a bare Enter."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await A.write_draft(t.index, "deploy now")
    tmux_env.keys(t, "C-u")
    with pytest.raises(ClarvisError):
        await A.submit_draft(t.index, "deploy now")
    assert "Enter" not in names(keylog)


@pytest.mark.parametrize("kind", ["placeholder", "empty", "pasted"])
async def test_submit_refuses_placeholder_empty_and_pasted_boxes(tmux_env, keylog, audit_lines, kind):
    """DESIGN submit_draft: refuses a placeholder, an empty box and a '[Pasted text #N]' box, even when expected_text equals what shows."""
    shown = {"placeholder": "Try something", "empty": "anything", "pasted": "[Pasted text #1 +0 lines]"}[kind]
    flags = {"placeholder": ["--placeholder", shown], "empty": [], "pasted": ["--draft", shown]}[kind]
    t = tmux_env.claude("c", *flags, "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.submit_draft(t.index, shown)
    assert read_keylog(keylog) == [] and "● got:" not in tmux_env.text(t)
    (aud,) = audit_lines()
    assert aud["tool"] == "submit_draft" and refused(aud)


async def test_submit_twice_presses_enter_once(tmux_env, keylog):
    """DESIGN submit_draft: after the submit the box is empty; a repeat is refused, not a second Enter."""
    t = tmux_env.claude("c", "--draft", "once only", "--keylog", str(keylog))
    await A.submit_draft(t.index, "once only")
    with pytest.raises(ClarvisError):
        await A.submit_draft(t.index, "once only")
    assert enters(keylog) == 1


async def test_parallel_submits_of_the_same_draft_press_enter_once(tmux_env, keylog):
    """DESIGN per-tab lock: two simultaneous submit_draft calls for one draft submit it exactly once."""
    t = tmux_env.claude("c", "--draft", "once only", "--keylog", str(keylog))
    res = await asyncio.gather(*(A.submit_draft(t.index, "once only") for _ in range(2)), return_exceptions=True)
    assert sum(isinstance(r, dict) for r in res) == 1 and sum(isinstance(r, ClarvisError) for r in res) == 1
    assert enters(keylog) == 1
    tmux_env.wait_for(t, "● got: once only")
    assert tmux_env.text(t).count("● got:") == 1


async def test_submit_only_touches_the_named_tab(tmux_env, tmp_path):
    """DESIGN Rules 'No broadcast': two tabs hold the same draft; submit_draft on one leaves the other parked."""
    a = tmux_env.claude("a", "--draft", "same", "--keylog", str(tmp_path / "a.jsonl"))
    b = tmux_env.claude("b", "--draft", "same", "--keylog", str(tmp_path / "b.jsonl"))
    await A.submit_draft(b.index, "same")
    assert read_keylog(tmp_path / "a.jsonl") == [] and (await R.read_draft(a.index))["draft"] == "same"
    assert enters(tmp_path / "b.jsonl") == 1


# ---- clear_draft: batches of 5 up to 200 presses ----------------------------------------------------------

def cus(keylog):
    return names(keylog).count("C-u")


async def test_clear_draft_presses_in_batches_of_five(tmux_env, keylog):
    """DESIGN clear_draft: C-u in batches, checked after every 5: a one-line draft costs one batch."""
    t = tmux_env.claude("c", "--draft", "x", "--keylog", str(keylog))
    assert await A.clear_draft(t.index) == {"cleared": True}
    assert cus(keylog) == 5 and set(names(keylog)) == {"C-u"}


async def test_clear_draft_clears_a_3000_char_wrapped_draft(tmux_env, keylog, monkeypatch):
    """DESIGN clear_draft: long wrapped drafts need >10 presses (the fake clears one visual line per C-u); cleared in batches of 5."""
    monkeypatch.setattr(A, "_VERIFY_SECONDS", 0.5)
    t = tmux_env.claude("w", "--wrap", "--draft", OLD3000, "--keylog", str(keylog))
    lines = len(textwrap.wrap(OLD3000, 118))  # the fake wraps at terminal width - 2 (120-col test server)
    assert lines > 10
    assert await A.clear_draft(t.index) == {"cleared": True}
    assert (await R.read_draft(t.index))["present"] is False and "alpha" not in tmux_env.text(t)
    assert cus(keylog) % 5 == 0 and lines <= cus(keylog) < lines + 5
    assert set(names(keylog)) == {"C-u"}


async def test_clear_draft_survives_ignored_presses_beyond_ten(tmux_env, keylog, monkeypatch):
    """DESIGN clear_draft: a box ignoring the first 12 C-u is cleared by the 13th (third batch: 15 presses)."""
    monkeypatch.setattr(A, "_VERIFY_SECONDS", 0.3)
    t = tmux_env.claude("c", "--draft", "stuck", "--cu-ignore-first", "12", "--keylog", str(keylog))
    assert await A.clear_draft(t.index) == {"cleared": True}
    assert cus(keylog) == 15


async def test_clear_draft_keeps_going_to_a_hundred_presses(tmux_env, keylog, monkeypatch):
    """DESIGN clear_draft: the bound is 200 total, not 10 or 50: a box that ignores 100 presses is still cleared."""
    monkeypatch.setattr(A, "_VERIFY_SECONDS", 0.3)
    t = tmux_env.claude("c", "--draft", "stuck", "--cu-ignore-first", "100", "--keylog", str(keylog))
    assert await A.clear_draft(t.index) == {"cleared": True}
    assert cus(keylog) == 105


async def test_clear_draft_stops_at_200_presses_and_raises(tmux_env, keylog, audit_lines, monkeypatch):
    """DESIGN clear_draft: bound 200 presses total; a box that never clears raises after exactly 200, audited."""
    monkeypatch.setattr(A, "_VERIFY_SECONDS", 0.05)
    t = tmux_env.claude("c", "--draft", "stubborn", "--ignore-cu", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.clear_draft(t.index)
    assert cus(keylog) == 200 and set(names(keylog)) == {"C-u"}
    (aud,) = audit_lines()
    assert aud["tool"] == "clear_draft" and refused(aud)


# ---- edits never submit; hammering ---------------------------------------------------------------

async def test_edit_hammer_never_submits(tmux_env, keylog):
    """DESIGN Draft package 'Edits and writes never submit': 12 rounds of write/append/replace/clear leave no Enter."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    for i in range(12):
        await A.write_draft(t.index, f"first{i}")
        await A.append_draft(t.index, f"second{i}")
        await A.replace_draft(t.index, f"third{i}")
        await A.clear_draft(t.index)
    await A.replace_draft(t.index, "final")
    await asyncio.sleep(0.5)
    assert "Enter" not in names(keylog) and "● got:" not in tmux_env.text(t)
    assert await R.read_draft(t.index) == {"draft": "final", "present": True, "pane_mode": "none"}


async def test_parallel_replace_hammer_leaves_one_whole_text(tmux_env, keylog, audit_lines, monkeypatch):
    """DESIGN per-tab lock + replace_draft: 8 simultaneous replaces never interleave; the box ends as one of the texts, no Enter."""
    monkeypatch.setattr(A, "_VERIFY_SECONDS", 0.5)
    texts = [f"{chr(97 + i) * 6} text {i}" for i in range(8)]
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await asyncio.gather(*(A.replace_draft(t.index, x) for x in texts))
    assert (await R.read_draft(t.index))["draft"] in texts
    assert "Enter" not in names(keylog) and len(audit_lines()) == 8


async def test_failed_submits_hammer_never_enter(tmux_env, keylog, audit_lines):
    """DESIGN submit_draft: twenty wrong-text submit calls at once press no Enter and leave the draft; all audited."""
    t = tmux_env.claude("c", "--draft", "the real one", "--keylog", str(keylog))
    res = await asyncio.gather(*(A.submit_draft(t.index, f"wrong {i}") for i in range(20)), return_exceptions=True)
    assert all(isinstance(r, ClarvisError) for r in res)
    assert read_keylog(keylog) == [] and (await R.read_draft(t.index))["draft"] == "the real one"
    lines = audit_lines()
    assert len(lines) == 20 and all(l["tool"] == "submit_draft" and refused(l) for l in lines)


# ---- audit, in order ---------------------------------------------------------------------------------

async def test_audit_lines_in_order_across_the_package(tmux_env, audit_lines, mm_home):
    """DESIGN Draft package 'all audited': one line per call, in order, tool names as called; refusals included."""
    t = tmux_env.claude("c")
    await A.write_draft(t.index, "one")
    await A.append_draft(t.index, "two")
    await A.replace_draft(t.index, "three")
    with pytest.raises(ClarvisError):
        await A.submit_draft(t.index, "four")
    await A.submit_draft(t.index, "three")
    await A.set_caveman_mode(t.index, "full", draft=False)
    await A.set_manager_mode(t.index, "plan.md", draft=False)
    lines = audit_lines()
    assert [l["tool"] for l in lines] == ["write_draft", "append_draft", "replace_draft", "submit_draft",
                                          "submit_draft", "set_caveman_mode", "set_manager_mode"]
    assert [refused(l) for l in lines] == [False, False, False, True, False, False, False]
    assert all(l["tab"] == t.index for l in lines)


# ---- over the wire --------------------------------------------------------------------------------

def auth(token):
    return {"Authorization": f"Bearer {token}"}


def text_of(res):
    return "".join(c.text for c in res.content)


async def test_new_tools_need_a_token(live):
    """DESIGN Shape 'Every tool requires a valid token': the three new tools are 401 without one."""
    url, _ = live
    args = {"replace_draft": {"tab": 1, "text": "x"}, "append_draft": {"tab": 1, "text": "x"},
            "submit_draft": {"tab": 1, "expected_text": "x"}}
    async with httpx.AsyncClient() as c:
        for name, a in args.items():
            r = await c.post(url, json=rpc("tools/call", {"name": name, "arguments": a}), headers=HEAD)
            assert r.status_code == 401, name


async def test_schemas_show_the_draft_argument_and_required_expected_text(live):
    """DESIGN Draft package: `draft` is a boolean defaulting to true on the three slash tools; submit_draft requires expected_text."""
    url, token = live
    async with streamablehttp_client(url, headers=auth(token)) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = {t.name: t.inputSchema for t in (await s.list_tools()).tools}
    for name in ("send_slash", "set_manager_mode", "set_caveman_mode"):
        prop = tools[name]["properties"]["draft"]
        assert prop.get("type") == "boolean" and prop.get("default") is True, name
        assert "draft" not in tools[name].get("required", [])
    assert "draft" not in tools["send_prompt"]["properties"]
    assert set(tools["submit_draft"]["required"]) == {"tab", "expected_text"}
    assert set(tools["replace_draft"]["required"]) == {"tab", "text"}
    assert set(tools["append_draft"]["required"]) == {"tab", "text"}


async def test_slash_tools_draft_argument_through_wire(live, tmux_env, mm_home, keylog):
    """DESIGN Draft package via MCP: omitted/true draft => drafted, false => sent; the three tools alike."""
    url, token = live
    c = tmux_env.claude("cl", "--keylog", str(keylog))
    async with streamablehttp_client(url, headers=auth(token)) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            d1 = await s.call_tool("send_slash", {"tab": "cl", "command": "/compact"})
            blocked = await s.call_tool("set_caveman_mode", {"tab": "cl", "level": "lite", "draft": True})
            cleared = await s.call_tool("clear_draft", {"tab": "cl"})
            d2 = await s.call_tool("set_caveman_mode", {"tab": "cl", "draft": True})
            await s.call_tool("clear_draft", {"tab": "cl"})
            d3 = await s.call_tool("set_manager_mode", {"tab": "cl", "text": "plan.md"})
            await s.call_tool("clear_draft", {"tab": "cl"})
            assert "Enter" not in names(keylog)
            s1 = await s.call_tool("send_slash", {"tab": "cl", "command": "/compact", "draft": False})
            s2 = await s.call_tool("set_caveman_mode", {"tab": "cl", "level": "off", "draft": False})
            s3 = await s.call_tool("set_manager_mode", {"tab": "cl", "text": "plan.md", "draft": False})
    assert not d1.isError and parse(d1) == {"drafted": "/compact", "submitted": False}
    assert blocked.isError and not cleared.isError  # a parked draft refuses a second drafted line
    assert parse(d2) == {"drafted": "/caveman:caveman ultra", "submitted": False}
    assert parse(d3) == {"drafted": "/manager-mode plan.md", "submitted": False}
    assert [parse(x) for x in (s1, s2, s3)] == [{"sent": "/compact"}, {"sent": "/caveman:caveman off"},
                                                 {"sent": "/manager-mode plan.md"}]
    assert enters(keylog) == 3
    out = tmux_env.wait_for(c, "● got: /manager-mode plan.md")
    assert "● got: /compact" in out and "● got: /caveman:caveman off" in out


async def test_draft_flow_through_wire(live, tmux_env, keylog):
    """DESIGN Draft package via MCP: write_draft -> read_draft -> append_draft -> replace_draft -> submit_draft."""
    url, token = live
    c = tmux_env.claude("cl", "--keylog", str(keylog))
    other = tmux_env.claude("other", "--draft", "leave me", "--keylog", str(keylog) + ".other")
    async with streamablehttp_client(url, headers=auth(token)) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            w1 = await s.call_tool("write_draft", {"tab": "cl", "text": "deploy the thing"})
            r1 = await s.call_tool("read_draft", {"tab": "cl"})
            a1 = await s.call_tool("append_draft", {"tab": "cl", "text": "to staging"})
            r2 = await s.call_tool("read_draft", {"tab": "cl"})
            p1 = await s.call_tool("replace_draft", {"tab": "cl", "text": "deploy to prod"})
            r3 = await s.call_tool("read_draft", {"tab": "cl"})
            bad = await s.call_tool("submit_draft", {"tab": "cl", "expected_text": "deploy to staging"})
            no_arg = await s.call_tool("submit_draft", {"tab": "cl"})
            assert enters(keylog) == 0
            ok = await s.call_tool("submit_draft", {"tab": "cl", "expected_text": "deploy to prod"})
            again = await s.call_tool("submit_draft", {"tab": "cl", "expected_text": "deploy to prod"})
    assert all(not x.isError for x in (w1, r1, a1, r2, p1, r3, ok))
    assert parse(r1)["draft"] == "deploy the thing" and parse(r2)["draft"] == "deploy the thing to staging"
    assert parse(r3)["draft"] == "deploy to prod"
    assert bad.isError and "deploy to prod" in text_of(bad)  # the refusal says what the box holds
    assert no_arg.isError and again.isError
    assert parse(ok) == {"submitted": "deploy to prod"}
    tmux_env.wait_for(c, "● got: deploy to prod")
    assert enters(keylog) == 1 and tmux_env.text(c).count("● got:") == 1
    assert read_keylog(str(keylog) + ".other") == [] and "leave me" in tmux_env.text(other)


async def test_new_tools_refusals_through_wire(live, tmux_env, keylog):
    """DESIGN Rules fail closed: refusals of the new tools reach the client as tool errors with their reason; nothing typed."""
    url, token = live
    tmux_env.claude("cl", "--keylog", str(keylog))
    async with streamablehttp_client(url, headers=auth(token)) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            ghost = [await s.call_tool(n, a) for n, a in (
                ("replace_draft", {"tab": "ghost", "text": "x"}), ("append_draft", {"tab": "ghost", "text": "x"}),
                ("submit_draft", {"tab": "ghost", "expected_text": "x"}))]
            nodraft = await s.call_tool("append_draft", {"tab": "cl", "text": "x"})
            empty = await s.call_tool("submit_draft", {"tab": "cl", "expected_text": "x"})
            newline = await s.call_tool("replace_draft", {"tab": "cl", "text": "a\nb"})
    assert all(x.isError and "no tab 'ghost'" in text_of(x) for x in ghost)
    assert nodraft.isError and "write_draft" in text_of(nodraft)
    assert empty.isError and newline.isError
    assert read_keylog(keylog) == []
