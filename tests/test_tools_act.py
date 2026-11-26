"""DESIGN Tools 'Act' and Rules: refuse non-Claude pane / unrecognised layout / parked draft,
audit every acting call, no current tab.

Interfaces assumed (clarvis_mcp/tools_act.py, all async, return dicts, raise clarvis_mcp.errors.ClarvisError
on refusal; refusals must send NO key to the pane):
  ALLOWED_KEYS: frozenset == {"Enter","Escape","Up","Down","Tab","BTab","C-c","C-u","1","2","3"}
  send_prompt(tab, text); send_slash(tab, command: str incl. args, e.g. "/effort high");
  interrupt(tab); clear_draft(tab); answer_permission(tab, decision "allow"|"deny");
  choose_option(tab, n: int); set_mode(tab, target)
Env: CLARVIS_AUDIT_PATH (audit JSONL), CLARVIS_CLAUDE_HOME (installed skills).
Audit line keys: tool (str), tab (int, resolved window index), args (dict), result (any), time.
ASSUMPTIONS flagged in the report: refusals are audited too; answer_permission/choose_option
refuse when no permission prompt is up (Enter on an idle box would submit a draft).
"""
import asyncio
import inspect

import pytest

from conftest import read_keylog
from clarvis_mcp import tools_act as A
from clarvis_mcp.errors import ClarvisError

NBSP = "\xa0"


def typed(keylog):
    return "".join(k["text"] for k in read_keylog(keylog) if k["key"] == "char")


def names(keylog):
    return [k["key"] for k in read_keylog(keylog)]


def test_allowed_key_list():
    """DESIGN Rules/Act: allowed key list is exactly Enter,Escape,Up,Down,Left,Right,Tab,BTab,Space,C-c,C-u,1-9 (menus widened it)."""
    assert set(A.ALLOWED_KEYS) == {"Enter", "Escape", "Up", "Down", "Left", "Right", "Tab", "BTab", "Space", "C-c", "C-u",
                                   "1", "2", "3", "4", "5", "6", "7", "8", "9"}


@pytest.mark.parametrize("fn", ["send_prompt", "send_slash", "interrupt", "clear_draft",
                                "answer_permission", "choose_option", "set_mode"])
def test_no_current_tab_default(fn):
    """DESIGN Tools 'Every tool that acts requires the tab argument; there is no current tab'."""
    f = getattr(A, fn)
    assert inspect.signature(f).parameters["tab"].default is inspect.Parameter.empty


async def test_missing_or_unknown_tab_refused(tmux_env):
    """DESIGN no 'current tab' / 'Never send to a tab not named in the call'."""
    with pytest.raises(ClarvisError):
        await A.interrupt(None)
    with pytest.raises(ClarvisError):
        await A.interrupt("ghost")


# ---- send_prompt ----------------------------------------------------------------------

async def test_send_prompt_types_verifies_enters(tmux_env, keylog):
    """DESIGN send_prompt: draft check, type, verify, Enter."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    r = await A.send_prompt(t.index, "hello world")
    tmux_env.wait_for(t, "● got: hello world")
    assert typed(keylog) == "hello world" and names(keylog)[-1] == "Enter"
    assert names(keylog).count("Enter") == 1
    assert isinstance(r, dict)


async def test_send_prompt_by_name_and_literal_metachars(tmux_env, keylog):
    """DESIGN send_prompt/tmux 'argv lists only': text arrives verbatim, tab by name."""
    t = tmux_env.claude("named", "--keylog", str(keylog))
    text = "run $(echo hi) `x` 'q' \"d\"; -t foo #1"
    await A.send_prompt("named", text)
    assert typed(keylog) == text


async def test_send_prompt_refuses_parked_draft(tmux_env, keylog):
    """DESIGN send_prompt 'Refuses if a draft is parked; clear_draft first'."""
    t = tmux_env.claude("c", "--draft", "parked", "--keylog", str(keylog))
    with pytest.raises(ClarvisError, match="(?i)draft"):
        await A.send_prompt(t.index, "new text")
    assert read_keylog(keylog) == []
    assert f"❯{NBSP}parked" in tmux_env.text(t)


async def test_send_prompt_same_text_draft_just_enters(tmux_env, keylog):
    """DESIGN send_prompt: a parked draft equal to the text just gets Enter (no double typing)."""
    t = tmux_env.claude("c", "--draft", "same text", "--keylog", str(keylog))
    await A.send_prompt(t.index, "same text")
    tmux_env.wait_for(t, "● got: same text")
    assert names(keylog) == ["Enter"]


async def test_send_prompt_over_placeholder_is_fine(tmux_env, keylog):
    """DESIGN send_prompt: ghost text is not a parked draft."""
    t = tmux_env.claude("c", "--placeholder", "try me", "--keylog", str(keylog))
    await A.send_prompt(t.index, "real")
    tmux_env.wait_for(t, "● got: real")


async def test_send_prompt_refuses_non_claude(tmux_env):
    """DESIGN Act 'all refuse non-Claude panes'."""
    s = tmux_env.shell("s")
    before = tmux_env.text(s)
    with pytest.raises(ClarvisError, match="(?i)claude"):
        await A.send_prompt(s.index, "rm -rf /tmp/nothing")
    assert tmux_env.text(s) == before


async def test_send_prompt_refuses_unrecognised_layout(tmux_env, keylog):
    """DESIGN Act 'refuse ... unrecognised box layout'."""
    t = tmux_env.claude("old", "--unrecognised", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.send_prompt(t.index, "hi")
    assert read_keylog(keylog) == []


async def test_concurrent_prompts_same_tab_are_serialised(tmux_env, keylog):
    """DESIGN tmux.py per-tab lock: two parallel prompts do not interleave keystrokes."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await asyncio.gather(A.send_prompt(t.index, "AAAAAAAA"), A.send_prompt(t.index, "BBBBBBBB"))
    out = tmux_env.text(t)
    assert "● got: AAAAAAAA" in out and "● got: BBBBBBBB" in out


# ---- send_slash -----------------------------------------------------------------------

@pytest.mark.parametrize("cmd", [
    "/model sonnet", "/model claude-sonnet-5-5", "/effort low", "/effort medium", "/effort high",
    "/effort xhigh", "/effort max", "/compact", "/clear", "/caveman:caveman ultra",
])
async def test_send_slash_allowed(tmux_env, keylog, cmd):
    """DESIGN send_slash allow-list: /model, /effort low|medium|high|xhigh|max, /compact, /clear, /caveman:caveman."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await A.send_slash(t.index, cmd, draft=False)
    tmux_env.wait_for(t, f"● got: {cmd}")


async def test_send_slash_installed_skill(tmux_env, keylog, claude_home):
    """DESIGN send_slash '... plus installed skills' (skill dir under CLARVIS_CLAUDE_HOME)."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await A.send_slash(t.index, "/investigate why is the build red", draft=False)
    tmux_env.wait_for(t, "● got: /investigate why is the build red")


@pytest.mark.parametrize("cmd", [
    "/effort ultra", "/effort", "/effort high; rm", "/rm -rf /", "/unknownskill", "hello there",
    "", " /clear", "/compact now", "/model", "/model a;b", "/clear\n/model x", "/investigate a\nb",
    "/investigate " + "a" * 501,
])
async def test_send_slash_rejected_sends_nothing(tmux_env, keylog, claude_home, cmd):
    """DESIGN send_slash: reject free text, newlines, >500 chars, anything off the allow-list."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.send_slash(t.index, cmd)
    assert read_keylog(keylog) == []


async def test_send_slash_500_chars_ok(tmux_env, keylog, claude_home):
    """DESIGN send_slash: arguments up to 500 chars are allowed."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await A.send_slash(t.index, "/investigate " + "a" * 500)
    assert typed(keylog).endswith("a" * 500)


async def test_send_slash_non_claude_and_unrecognised(tmux_env, keylog):
    """DESIGN Act 'all refuse non-Claude panes, unrecognised box layout'."""
    s = tmux_env.shell("s")
    old = tmux_env.claude("old", "--unrecognised", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.send_slash(s.index, "/clear")
    with pytest.raises(ClarvisError):
        await A.send_slash(old.index, "/clear")
    assert read_keylog(keylog) == []


async def test_send_slash_refuses_parked_draft(tmux_env, keylog):
    """DESIGN send_slash shares the draft guard: typing would append to the parked draft."""
    t = tmux_env.claude("c", "--draft", "parked", "--keylog", str(keylog))
    with pytest.raises(ClarvisError, match="(?i)draft"):
        await A.send_slash(t.index, "/clear")
    assert read_keylog(keylog) == []


# ---- interrupt / clear_draft ----------------------------------------------------------

async def test_interrupt_sends_escape(tmux_env, keylog):
    """DESIGN interrupt(tab) — Escape."""
    t = tmux_env.claude("c", "--busy", "--keylog", str(keylog))
    await A.interrupt(t.index)
    tmux_env.wait_for(t, "Interrupted by user")
    assert names(keylog) == ["Escape"]


async def test_interrupt_refuses_non_claude(tmux_env):
    """DESIGN Act 'all refuse non-Claude panes'."""
    s = tmux_env.shell("s")
    with pytest.raises(ClarvisError):
        await A.interrupt(s.index)


async def test_clear_draft_empties_box(tmux_env, keylog):
    """DESIGN clear_draft(tab) — C-u, verify empty."""
    t = tmux_env.claude("c", "--draft", "throw away", "--keylog", str(keylog))
    await A.clear_draft(t.index)
    tmux_env.wait_gone(t, "throw away")
    assert names(keylog) == ["C-u"] * 5  # one batch of five presses, checked after the batch


async def test_clear_draft_refuses_unrecognised_layout(tmux_env, keylog):
    """DESIGN Act 'refuse ... unrecognised box layout'."""
    t = tmux_env.claude("old", "--unrecognised", "--draft", "x", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.clear_draft(t.index)
    assert read_keylog(keylog) == []


# ---- permissions ----------------------------------------------------------------------

async def test_answer_permission_allow_is_enter_deny_is_escape(tmux_env, keylog, tmp_path):
    """DESIGN answer_permission(tab, allow|deny) — Enter or Escape."""
    k2 = tmp_path / "k2.jsonl"
    a = tmux_env.claude("a", "--permission", "--keylog", str(keylog))
    b = tmux_env.claude("b", "--permission", "--keylog", str(k2))
    await A.answer_permission(a.index, "allow")
    await A.answer_permission(b.index, "deny")
    tmux_env.wait_for(a, "permission: allow")
    tmux_env.wait_for(b, "permission: deny")
    assert names(keylog) == ["Enter"] and names(k2) == ["Escape"]


async def test_answer_permission_bad_decision(tmux_env, keylog):
    """DESIGN answer_permission accepts only allow|deny."""
    t = tmux_env.claude("c", "--permission", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.answer_permission(t.index, "maybe")
    assert read_keylog(keylog) == []


async def test_answer_permission_without_prompt_refused(tmux_env, keylog):
    """ASSUMED fail-closed rule: no permission prompt up means no Enter/Escape (Enter would submit a draft)."""
    t = tmux_env.claude("c", "--draft", "important", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.answer_permission(t.index, "allow")
    assert read_keylog(keylog) == []


@pytest.mark.parametrize("n,outcome", [(1, "allow"), (2, "always"), (3, "deny")])
async def test_choose_option_digits(tmux_env, keylog, n, outcome):
    """DESIGN 'option digits 1/2/3 via choose_option(tab, n)'."""
    t = tmux_env.claude("c", "--permission", "--keylog", str(keylog))
    await A.choose_option(t.index, n)
    tmux_env.wait_for(t, f"permission: {outcome}")
    assert names(keylog) == ["char"] and typed(keylog) == str(n)


@pytest.mark.parametrize("n", [0, 4, 9, -1, "x", "1; 2", None])
async def test_choose_option_rejects_other_keys(tmux_env, keylog, n):
    """DESIGN allowed key list: only 1,2,3 as digits."""
    t = tmux_env.claude("c", "--permission", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.choose_option(t.index, n)
    assert read_keylog(keylog) == []


async def test_choose_option_without_prompt_refused(tmux_env, keylog):
    """ASSUMED fail-closed rule: digits would be typed into the draft if no prompt is up."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.choose_option(t.index, 1)
    assert read_keylog(keylog) == []


# ---- set_mode tool ---------------------------------------------------------------------

async def test_set_mode_tool_reports_end_state(tmux_env):
    """DESIGN set_mode: reports where it ended."""
    t = tmux_env.claude("c")
    r = await A.set_mode(t.index, "plan")
    assert r["mode"] == "plan"
    tmux_env.wait_for(t, "plan mode on")


async def test_set_mode_tool_refusals(tmux_env, keylog):
    """DESIGN Act: set_mode refuses non-Claude and unrecognised layouts, and unreachable modes error."""
    s = tmux_env.shell("s")
    old = tmux_env.claude("old", "--unrecognised", "--keylog", str(keylog))
    stuck = tmux_env.claude("stuck", "--no-cycle")
    with pytest.raises(ClarvisError):
        await A.set_mode(s.index, "plan")
    with pytest.raises(ClarvisError):
        await A.set_mode(old.index, "plan")
    with pytest.raises(ClarvisError):
        await A.set_mode(stuck.index, "plan")
    assert read_keylog(keylog) == []


# ---- audit ----------------------------------------------------------------------------

CALLS = [
    ("send_prompt", [], lambda t: A.send_prompt(t, "audit me"), {"text": "audit me"}),
    ("send_slash", [], lambda t: A.send_slash(t, "/compact"), {"command": "/compact"}),
    ("interrupt", ["--busy"], lambda t: A.interrupt(t), {}),
    ("clear_draft", ["--draft", "x"], lambda t: A.clear_draft(t), {}),
    ("answer_permission", ["--permission"], lambda t: A.answer_permission(t, "allow"), {"decision": "allow"}),
    ("choose_option", ["--permission"], lambda t: A.choose_option(t, 2), {"n": 2}),
    ("set_mode", [], lambda t: A.set_mode(t, "plan"), {"target": "plan"}),
]


@pytest.mark.parametrize("tool,flags,call,args", CALLS, ids=[c[0] for c in CALLS])
async def test_every_acting_call_writes_one_audit_line(tmux_env, audit_lines, tool, flags, call, args):
    """DESIGN Rules 'Audit every acting call: tool, tab, resolved args, result, time' (JSONL)."""
    t = tmux_env.claude("aud", *flags)
    assert audit_lines() == []
    await call("aud")
    lines = audit_lines()
    assert len(lines) == 1
    line = lines[0]
    assert line["tool"] == tool
    assert line["tab"] == t.index  # resolved to the window index
    assert "result" in line and "time" in line
    for k, v in args.items():
        assert line["args"][k] == v


async def test_refused_call_is_audited_too(tmux_env, audit_lines):
    """ASSUMED: a refusal is an acting call that did not act; it still gets one audit line."""
    s = tmux_env.shell("s")
    with pytest.raises(ClarvisError):
        await A.send_prompt(s.index, "nope")
    lines = audit_lines()
    assert len(lines) == 1 and lines[0]["tool"] == "send_prompt" and lines[0]["tab"] == s.index
    assert "result" in lines[0]


async def test_audit_appends_never_rewrites(tmux_env, audit_lines):
    """DESIGN audit.py 'append-only JSONL': two calls, two lines, first unchanged."""
    t = tmux_env.claude("c", "--busy")
    await A.interrupt(t.index)
    first = audit_lines()[0]
    await A.interrupt(t.index)
    lines = audit_lines()
    assert len(lines) == 2 and lines[0] == first
