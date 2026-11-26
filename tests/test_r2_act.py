"""Round 2 (mutation survivors + audit gaps) for clarvis_mcp/tools_act.py, audit.py, modes.py.
Every test names the DESIGN rule it proves. Interfaces as in test_tools_act.py."""
import asyncio
import json
import time
from datetime import datetime

import pytest

from conftest import read_keylog
from clarvis_mcp import audit, tmux
from clarvis_mcp import tools_act as A
from clarvis_mcp.errors import ClarvisError


def names(keylog):
    return [k["key"] for k in read_keylog(keylog)]


# ---- A1: newline / CR guards ------------------------------------------------------------

@pytest.mark.parametrize("cmd", ["/compact\nrm", "/clear\r", "/investigate a\nb", "/investigate a\rb",
                                 "/model sonnet\nrm", "/effort high\n"])
def test_check_slash_alone_refuses_line_breaks(claude_home, cmd):
    """DESIGN send_slash 'reject ... newlines': the allow-list check itself refuses any CR/LF."""
    with pytest.raises(ClarvisError):
        A._check_slash(cmd)


@pytest.mark.parametrize("cmd", ["/compact\nrm", "/investigate a\rb"])
async def test_send_slash_line_break_sends_no_key(tmux_env, keylog, claude_home, cmd):
    """DESIGN send_slash: a multi-line command is refused before any key is sent."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.send_slash(t.index, cmd)
    assert read_keylog(keylog) == []


@pytest.mark.parametrize("text", ["a\nb", "a\rb", "a\r\nb", "\n", "", "line\n"])
async def test_send_prompt_multiline_refused_no_key(tmux_env, keylog, text):
    """DESIGN send_prompt: one non-empty line only; refusal sends no key."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.send_prompt(t.index, text)
    assert read_keylog(keylog) == []


# ---- A2: no allow_same shortcut for slash -------------------------------------------------

async def test_send_slash_parked_equal_draft_refused_no_enter(tmux_env, keylog):
    """DESIGN send_slash shares the draft guard: a parked draft equal to the command is still
    refused (only send_prompt may 'just Enter' an identical draft)."""
    t = tmux_env.claude("c", "--draft", "/compact", "--keylog", str(keylog))
    with pytest.raises(ClarvisError, match="(?i)draft"):
        await A.send_slash(t.index, "/compact")
    assert read_keylog(keylog) == []


# ---- A3: choose_option argument types ------------------------------------------------------

async def test_choose_option_4_message(tmux_env, keylog):
    """DESIGN choose_option 'option digits 1/2/3': 4 is refused with the stated reason."""
    t = tmux_env.claude("c", "--permission", "--keylog", str(keylog))
    with pytest.raises(ClarvisError, match="option must be 1, 2 or 3"):
        await A.choose_option(t.index, 4)
    assert read_keylog(keylog) == []


@pytest.mark.parametrize("n", [True, False, 1.0, 2.0, "1", " 1", "１"], ids=repr)
async def test_choose_option_wrong_types_refused(tmux_env, keylog, n):
    """DESIGN choose_option(tab, n): n is the int 1, 2 or 3; bool, float and str are refused, no key."""
    t = tmux_env.claude("c", "--permission", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.choose_option(t.index, n)
    assert read_keylog(keylog) == []


# ---- A6: clear_draft verify -----------------------------------------------------------------

async def test_clear_draft_raises_when_cu_leaves_text(tmux_env, keylog, audit_lines):
    """DESIGN clear_draft 'C-u, verify empty': text still there after C-u is an error, and audited."""
    t = tmux_env.claude("c", "--draft", "stubborn", "--ignore-cu", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.clear_draft(t.index)
    assert names(keylog) and set(names(keylog)) == {"C-u"}
    assert len(audit_lines()) == 1


# ---- A9: set_mode refusals send no BTab -------------------------------------------------------

async def test_set_mode_non_claude_and_unrecognised_send_no_btab(tmux_env, tmp_path):
    """DESIGN Act 'all refuse non-Claude panes, unrecognised box layout': set_mode sends no BTab."""
    k1, k2 = tmp_path / "k1.jsonl", tmp_path / "k2.jsonl"
    imp = tmux_env.impostor("imp", "--keylog", str(k1))
    old = tmux_env.claude("old", "--unrecognised", "--keylog", str(k2))
    for t in (imp, old):
        with pytest.raises(ClarvisError):
            await A.set_mode(t.index, "plan")
    assert read_keylog(k1) == [] and read_keylog(k2) == []


# ---- A11: post-type verify ---------------------------------------------------------------------

async def test_send_prompt_typed_text_never_in_box_no_enter(tmux_env, keylog):
    """DESIGN send_prompt 'type, verify, Enter': if the typed text never shows in the box, error and no Enter."""
    t = tmux_env.claude("c", "--drop-chars", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.send_prompt(t.index, "hello")
    assert "Enter" not in names(keylog) and names(keylog)


# ---- B12: every acting tool x every refusal kind ----------------------------------------------

TOOLS = {
    "send_prompt": ([], lambda t: A.send_prompt(t, "hi"), lambda t: A.send_prompt(t, "a\nb")),
    "send_slash": ([], lambda t: A.send_slash(t, "/compact"), lambda t: A.send_slash(t, "hello")),
    "interrupt": (["--busy"], lambda t: A.interrupt(t), None),
    "clear_draft": (["--draft", "x"], lambda t: A.clear_draft(t), None),
    "answer_permission": (["--permission"], lambda t: A.answer_permission(t, "allow"),
                          lambda t: A.answer_permission(t, "maybe")),
    "choose_option": (["--permission"], lambda t: A.choose_option(t, 2), lambda t: A.choose_option(t, 4)),
    "set_mode": ([], lambda t: A.set_mode(t, "plan"), lambda t: A.set_mode(t, "turbo")),
}
KINDS = ["unknown-tab", "non-claude", "unrecognised", "bad-arg"]


def _is_error_result(r) -> bool:
    return isinstance(r, dict) and ("refused" in r or "error" in r)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("tool", list(TOOLS))
async def test_every_acting_tool_refusal_kinds(tmux_env, tmp_path, audit_lines, claude_home, tool, kind):
    """DESIGN Rules 'Fail closed' + 'Audit every acting call': refusal raises ClarvisError, sends no key,
    writes exactly one audit line carrying the error (tab None when the tab never resolved)."""
    flags, good, bad = TOOLS[tool]
    log = tmp_path / "k.jsonl"
    bystander = tmux_env.claude("bystander", *flags, "--keylog", str(log))
    if kind == "unknown-tab":
        call, want_tab = (lambda: good("ghost")), None
    elif kind == "non-claude":
        t = tmux_env.impostor("imp", *flags, "--keylog", str(log))
        call, want_tab = (lambda: good(t.index)), t.index
    elif kind == "unrecognised":
        t = tmux_env.claude("old", "--unrecognised", *[f for f in flags if f != "--busy"], "--keylog", str(log))
        call, want_tab = (lambda: good(t.index)), t.index
    else:
        if bad is None:
            pytest.skip(f"{tool} takes no argument besides the tab")
        call, want_tab = (lambda: bad(bystander.index)), bystander.index
    with pytest.raises(ClarvisError):
        await call()
    assert read_keylog(log) == []
    lines = audit_lines()
    assert len(lines) == 1
    assert lines[0]["tool"] == tool and lines[0]["tab"] == want_tab
    assert _is_error_result(lines[0]["result"])


READS = ["roster", "read_tab", "tab_status", "read_draft", "pending_permission"]


@pytest.mark.parametrize("tool", READS)
async def test_read_tools_write_no_audit_line(tmux_env, audit_lines, tool):
    """DESIGN tools_read: reads are not acting calls and write no audit line (success or refusal)."""
    from clarvis_mcp import tools_read as R
    c = tmux_env.claude("c")
    s = tmux_env.shell("s")
    f = getattr(R, tool)
    for t in ([None] if tool == "roster" else [c.index, s.index, "ghost"]):
        try:
            await (f() if tool == "roster" else f(t))
        except ClarvisError:
            pass
    assert audit_lines() == []


@pytest.mark.parametrize("tool", ["tab_status", "pending_permission", "read_draft"])
async def test_claude_reads_refuse_non_claude_and_unrecognised(tmux_env, tool):
    """DESIGN Rules fail closed: Claude-specific reads refuse a non-Claude pane and an unknown layout."""
    from clarvis_mcp import tools_read as R
    s = tmux_env.shell("s")
    imp = tmux_env.impostor("imp")
    old = tmux_env.claude("old", "--unrecognised")
    for t in (s, imp, old):
        with pytest.raises(ClarvisError):
            await getattr(R, tool)(t.index)


# ---- B13: key allow-list ----------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["C-d", "PageUp", "Enter; x", "C-z", "BSpace", "F1", ""])
async def test_tmux_layer_refuses_disallowed_keys(tmux_env, keylog, bad):
    """DESIGN Act allowed key list: a key outside Enter,Escape,Up,Down,Tab,BTab,C-c,C-u,1,2,3 never
    reaches the pane, even when sent through tmux.send_keys directly."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await tmux.send_keys(t.index, [bad])
    assert read_keylog(keylog) == []


async def test_tmux_layer_one_bad_key_blocks_whole_batch(tmux_env, keylog):
    """DESIGN Act allowed key list: a batch with one disallowed key sends none of it (no partial send)."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await tmux.send_keys(t.index, ["Enter", "C-d"])
    assert read_keylog(keylog) == []


@pytest.mark.parametrize("bad", ["C-d", "PageUp", "Enter; x"])
async def test_act_send_helper_refuses_disallowed_keys(tmux_env, keylog, bad):
    """DESIGN Act allowed key list: the act layer's key sender refuses anything off the list."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    w = await tmux.resolve_tab(t.index)
    with pytest.raises(ClarvisError):
        await A._send(w, bad)
    assert read_keylog(keylog) == []


CTRL = ["\x1b", "\x03", "\x15", "\x04", "\t", "\x00"]


@pytest.mark.parametrize("which", ["prompt", "skill", "caveman", "model"])
@pytest.mark.parametrize("ch", CTRL, ids=lambda c: f"{ord(c):02x}")
async def test_control_chars_refused_in_prompt_and_slash(tmux_env, keylog, claude_home, ch, which):
    """DESIGN Act allowed key list: a control character smuggled in text (Escape, C-c, C-u ...) is
    refused; it would act as a key, not text."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    call = {"prompt": lambda: A.send_prompt(t.index, f"a{ch}b"),
            "skill": lambda: A.send_slash(t.index, f"/investigate a{ch}b"),
            "caveman": lambda: A.send_slash(t.index, f"/caveman:caveman a{ch}b"),
            "model": lambda: A.send_slash(t.index, f"/model a{ch}b")}[which]
    with pytest.raises(ClarvisError):
        await call()
    assert read_keylog(keylog) == []


# ---- B14: no broadcast ------------------------------------------------------------------------

@pytest.mark.parametrize("tool", list(TOOLS))
async def test_acting_on_one_of_three_tabs_touches_only_it(tmux_env, tmp_path, claude_home, tool):
    """DESIGN Rules 'Never send to a tab not named in the call. No broadcast.'"""
    flags, good, _ = TOOLS[tool]
    logs = [tmp_path / f"k{i}.jsonl" for i in range(3)]
    tabs = [tmux_env.claude(f"t{i}", *flags, "--keylog", str(logs[i])) for i in range(3)]
    await good(tabs[1].index)
    assert read_keylog(logs[1]) != []
    assert read_keylog(logs[0]) == [] and read_keylog(logs[2]) == []


# ---- B15: lock across tools -------------------------------------------------------------------

async def test_prompt_and_set_mode_on_one_tab_do_not_interleave(tmux_env, keylog):
    """DESIGN tmux.py per-tab lock: send_prompt and set_mode in parallel on one tab run one after the
    other; the keylog is all of one then all of the other, never mixed."""
    t = tmux_env.claude("c", "--char-delay", "30", "--keylog", str(keylog))
    text = "twenty chars of text"
    await asyncio.gather(A.send_prompt(t.index, text), A.set_mode(t.index, "plan"))
    seq = names(keylog)
    prompt = ["char"] * len(text) + ["Enter"]
    btabs = ["BTab"] * 2
    assert seq in (prompt + btabs, btabs + prompt), seq


# ---- B16: allowed slash, no gating -------------------------------------------------------------

@pytest.mark.parametrize("cmd", ["/compact", "/clear", "/model sonnet", "/effort high"])
async def test_send_slash_sends_exactly_one_enter(tmux_env, keylog, cmd):
    """DESIGN send_slash: type the command, then exactly one Enter."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await A.send_slash(t.index, cmd, draft=False)
    assert names(keylog).count("Enter") == 1 and names(keylog)[-1] == "Enter"


async def test_bypass_and_clear_are_plain_audited_calls(tmux_env, audit_lines):
    """DESIGN Rules 'Bypass and /clear are plain calls ... always audit-logged': no gating, one line each."""
    t = tmux_env.claude("c")
    r = await A.set_mode(t.index, "bypass")
    assert r["mode"] == "bypass"
    await A.send_slash(t.index, "/clear", draft=False)
    tmux_env.wait_for(t, "● got: /clear")
    lines = audit_lines()
    assert [l["tool"] for l in lines] == ["set_mode", "send_slash"]
    assert not any(_is_error_result(l["result"]) for l in lines)
    assert lines[0]["args"]["target"] == "bypass" and lines[1]["args"]["command"] == "/clear"


# ---- B17: audit --------------------------------------------------------------------------------

def test_audit_creates_missing_parent_dirs(tmp_path, monkeypatch):
    """DESIGN audit.py: writes ~/.local/state/clarvis-mcp/audit.jsonl; a missing parent directory is created."""
    p = tmp_path / "a" / "b" / "c" / "audit.jsonl"
    monkeypatch.setenv("CLARVIS_AUDIT_PATH", str(p))
    audit.record("t", 1, {"x": 1}, {"ok": True})
    assert json.loads(p.read_text())["tool"] == "t"


async def test_unwritable_audit_fails_closed_before_any_key(tmux_env, keylog, tmp_path, monkeypatch):
    """DESIGN Rules 'Audit every acting call': if the audit cannot be written the call fails closed,
    and no key has been sent (the act must not happen unaudited)."""
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv("CLARVIS_AUDIT_PATH", str(blocker / "sub" / "audit.jsonl"))
    t = tmux_env.claude("c", "--keylog", str(keylog))
    with pytest.raises(Exception):
        await A.send_prompt(t.index, "unaudited")
    assert read_keylog(keylog) == []


async def test_twenty_parallel_calls_twenty_json_lines(tmux_env, audit_lines):
    """DESIGN audit.py 'append-only JSONL': 20 parallel acting calls give 20 complete JSON lines."""
    tabs = [tmux_env.claude(f"t{i}", "--busy") for i in range(4)]
    await asyncio.gather(*(A.interrupt(tabs[i % 4].index) for i in range(20)))
    lines = audit_lines()
    assert len(lines) == 20 and all(l["tool"] == "interrupt" for l in lines)


async def test_audit_threads_do_not_tear_lines(audit_path, audit_lines):
    """DESIGN audit.py 'append-only JSONL': concurrent writers with big payloads never tear a line."""
    def w(i):
        audit.record("big", i, {"blob": "x" * 20000}, {"i": i})
    await asyncio.gather(*(asyncio.to_thread(w, i) for i in range(20)))
    assert sorted(l["tab"] for l in audit_lines()) == list(range(20))


async def test_audit_time_parses_and_is_recent(tmux_env, audit_lines):
    """DESIGN Rules 'Audit every acting call: ... time': an ISO timestamp with offset, within a minute of now."""
    t = tmux_env.claude("c", "--busy")
    await A.interrupt(t.index)
    stamp = datetime.strptime(audit_lines()[0]["time"], "%Y-%m-%dT%H:%M:%S%z")
    assert abs(time.time() - stamp.timestamp()) < 60


async def test_unreached_set_mode_audit_records_where_it_ended(tmux_env, audit_lines):
    """DESIGN set_mode 'error if not reached, reports where it ended': the audit line says where."""
    t = tmux_env.claude("stuck", "--no-cycle")
    with pytest.raises(ClarvisError, match="default"):
        await A.set_mode(t.index, "plan")
    (line,) = audit_lines()
    assert line["tab"] == t.index and _is_error_result(line["result"])
    assert "default" in json.dumps(line["result"]) and "plan" in json.dumps(line["result"])
