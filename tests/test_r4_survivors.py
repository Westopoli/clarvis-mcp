"""Round 4: tests closing the mutation survivors of the last saboteur run.
Every docstring names the DESIGN rule or module behaviour it proves."""
import asyncio
import json
import os
import stat
from pathlib import Path

import pytest

from conftest import read_keylog
from clarvis_mcp import audit, pane, tmux
from clarvis_mcp import tools_act as A
from clarvis_mcp import tools_read as R
from clarvis_mcp.errors import ClarvisError


# ---- tools_act: input validation -----------------------------------------------------------

async def test_send_prompt_rejects_every_control_char(tmux_env, keylog):
    """DESIGN send_prompt 'one line, no control characters': \\x01..\\x1f (bar TAB, LF/CR have their own
    tests) and DEL are all refused, and no key is sent."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    bad = [chr(c) for c in range(1, 0x20) if chr(c) != "\t"] + ["\x7f"]
    for ch in bad:
        with pytest.raises(ClarvisError):
            await A.send_prompt(t.index, f"a{ch}b")
    assert read_keylog(keylog) == []


async def test_send_prompt_returns_sent_text(tmux_env):
    """DESIGN send_prompt result: {"sent": text}."""
    t = tmux_env.claude("c")
    assert await A.send_prompt(t.index, "hello there") == {"sent": "hello there"}


async def test_send_refuses_key_outside_allow_list(tmux_env, keylog):
    """DESIGN key allow-list: _send itself refuses a key that is not on the list; nothing is sent."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    w = await tmux.resolve_tab(t.index)
    with pytest.raises(ClarvisError):
        await A._send(w, "C-d")
    assert read_keylog(keylog) == []


async def test_choose_option_true_is_refused_no_key(tmux_env, keylog):
    """DESIGN choose_option: option must be the integer 1, 2 or 3; boolean True is not option 1."""
    t = tmux_env.claude("c", "--permission", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.choose_option(t.index, True)
    assert read_keylog(keylog) == []


# ---- tools_act: slash allow-list -----------------------------------------------------------

@pytest.mark.parametrize("cmd", [None, 5, b"/compact", ["/compact"]])
def test_check_slash_non_string_is_clarvis_error(claude_home, cmd):
    """DESIGN send_slash allow-list: a non-string command is a ClarvisError, not a crash."""
    with pytest.raises(ClarvisError):
        A._check_slash(cmd)


def test_check_slash_skill_name_cannot_traverse(claude_home):
    """DESIGN send_slash: only an installed skill name is allowed; '/../x' and '/a/b' are refused
    even when a SKILL.md exists at that relative path."""
    (claude_home / "x").mkdir()
    (claude_home / "x" / "SKILL.md").write_text("x")
    (claude_home / "skills" / "a" / "b").mkdir(parents=True)
    (claude_home / "skills" / "a" / "b" / "SKILL.md").write_text("x")
    for cmd in ("/../x", "/a/b", "/../x arg"):
        with pytest.raises(ClarvisError):
            A._check_slash(cmd)


def test_check_slash_accepts_command_file_skill(claude_home):
    """DESIGN send_slash: a skill installed as commands/<name>.md is allowed."""
    (claude_home / "commands").mkdir()
    (claude_home / "commands" / "deploy.md").write_text("x")
    A._check_slash("/deploy now")
    with pytest.raises(ClarvisError):
        A._check_slash("/undeployed")


def test_check_slash_caveman_args_match_whole(claude_home):
    """DESIGN send_slash '/caveman:caveman': the whole argument must be safe text, not just a prefix."""
    A._check_slash("/caveman:caveman ultra")
    with pytest.raises(ClarvisError):
        A._check_slash("/caveman:caveman ok;rm")


def test_check_slash_model_arg_is_one_token(claude_home):
    """DESIGN send_slash '/model': one model token; a space-separated second word is refused."""
    A._check_slash("/model opus")
    with pytest.raises(ClarvisError):
        A._check_slash("/model opus 4")


# ---- tools_act: draft handling -------------------------------------------------------------

async def test_wait_draft_placeholder_is_not_a_draft(tmux_env, monkeypatch):
    """DESIGN draft guard: ghost (dim) text is not a draft: it never matches wanted text, and
    waiting for the empty draft passes over it."""
    monkeypatch.setattr(A, "_VERIFY_SECONDS", 0.3)
    t = tmux_env.claude("c", "--placeholder", "ghost text")
    w = await tmux.resolve_tab(t.index)
    await A._wait_draft(w, "")
    with pytest.raises(ClarvisError):
        await A._wait_draft(w, "ghost text")


async def test_clear_draft_retries_until_cleared(tmux_env, monkeypatch):
    """DESIGN clear_draft: C-u is retried until the box verifies empty (a stubborn box that ignores
    the first presses is still cleared)."""
    monkeypatch.setattr(A, "_VERIFY_SECONDS", 0.3)
    t = tmux_env.claude("c", "--draft", "stuck", "--cu-ignore-first", "3")
    assert await A.clear_draft(t.index) == {"cleared": True}
    assert "stuck" not in tmux_env.text(t)


# ---- tmux ----------------------------------------------------------------------------------

@pytest.mark.parametrize("keys", [[], ""])
async def test_send_keys_empty_refused(tmux_env, keylog, keys):
    """DESIGN key allow-list: an empty key list/string is refused, not passed to tmux."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await tmux.send_keys(t.index, keys)
    assert read_keylog(keylog) == []


@pytest.mark.parametrize("text", ["-x", "-l", "--", "-t foo"])
async def test_send_keys_literal_text_starting_with_dash(tmux_env, text):
    """tmux.send_keys literal: text beginning with '-' is typed verbatim, never parsed as a tmux flag."""
    t = tmux_env.claude("c")
    await tmux.send_keys(t.index, text, literal=True)
    tmux_env.wait_for(t, "❯\xa0" + text)


async def test_capture_honours_line_count(tmux_env):
    """DESIGN read_tab(tab, lines): capture returns exactly N lines, from scrollback beyond the screen."""
    t = tmux_env.shell("s")
    tmux_env.keys(t, "seq 1 300", "Enter")
    tmux_env.wait_for(t, "300")
    assert len((await tmux.capture(t.index, 10)).splitlines()) == 10
    assert len((await tmux.capture(t.index, 80)).splitlines()) == 80
    assert (await tmux.capture(t.index, 3)).splitlines()[-2] == "300"


def test_session_defaults_to_main(monkeypatch):
    """tmux.py: with CLARVIS_TMUX_SESSION unset (or empty) the session is 'main'."""
    monkeypatch.delenv("CLARVIS_TMUX_SESSION", raising=False)
    assert tmux._session() == "main"
    monkeypatch.setenv("CLARVIS_TMUX_SESSION", "")
    assert tmux._session() == "main"


async def test_capture_styled_joins_wrapped_lines(tmux_env):
    """tmux.capture_styled: a draft hard-wrapped by the terminal comes back as one line (-J)."""
    t = tmux_env.claude("c", "--draft", "y" * 200)
    tmux_env.wait_for(t, "y" * 100)
    assert "y" * 200 in await tmux.capture_styled(t.index)


async def test_resolve_tab_rejects_bool_and_blank(tmux_env):
    """DESIGN 'no current tab': None, booleans and blank strings are refused as 'a tab is required',
    even when a window is literally named like them."""
    for n in ("True", "False"):
        tmux_env.shell(n)
    for bad in (None, True, False, "", "  "):
        with pytest.raises(ClarvisError, match="required"):
            await tmux.resolve_tab(bad)


async def test_resolve_tab_strips_and_digits_mean_index(tmux_env):
    """tmux.resolve_tab: ' 1 ' resolves to window index 1; a digit string is an index, never a name,
    so a window named '1' at index 2 is not matched by '1'."""
    one = tmux_env.shell("first")
    named = tmux_env.shell("1")
    assert (one.index, named.index) == (1, 2)
    assert (await tmux.resolve_tab(" 1 ")).index == 1
    assert (await tmux.resolve_tab("1")).index == 1
    assert (await tmux.resolve_tab(1)).index == 1


@pytest.mark.parametrize("pid", ["", "-", "x1"])
def test_parse_non_numeric_pid_is_none(pid):
    """tmux._parse: a window line without a numeric pane pid gives pane_pid None, not a crash."""
    w = tmux._parse(tmux._SEP.join(["3", "n", "/tmp", "bash", pid, "%5", "@7"]))
    assert w.pane_pid is None and w.index == 3 and w.window_id == "@7"


async def test_new_window_returns_settled_command_and_cwd(tmux_env, tmp_path):
    """tmux.new_window: returns after the pane's child has exec'd; the Window carries the real command
    (never tmux's own) and the requested cwd. Repeated, as the pre-exec window is a race."""
    for i in range(6):
        w = await tmux.new_window(f"n{i}", str(tmp_path), "sleep 30")
        assert w.pane_command == "sleep"
        assert Path(w.cwd).resolve() == tmp_path.resolve()
        listed = {x.window_id: x for x in await tmux.list_windows()}
        assert listed[w.window_id].index == w.index


async def test_new_window_survives_index_shift(tmux_env):
    """tmux.new_window: the settled Window is found again by window_id even if indexes shift while
    waiting (a lower window closing)."""
    victim = tmux_env.shell("victim")
    tmux_env.keys(victim, "sleep 1; exit", "Enter")
    w = await tmux.new_window("shifty", None, "sleep 30")
    assert w.pane_command == "sleep"
    cur = {x.window_id: x for x in await tmux.list_windows()}
    assert w.window_id in cur


def test_tab_lock_keyed_by_socket(monkeypatch):
    """tmux.tab_lock: the same window_id on two tmux sockets gets two different locks."""
    monkeypatch.setenv("CLARVIS_TMUX_SOCKET", "sock-a")
    a = tmux.tab_lock("@4242")
    assert tmux.tab_lock("@4242") is a
    monkeypatch.setenv("CLARVIS_TMUX_SOCKET", "sock-b")
    assert tmux.tab_lock("@4242") is not a


def test_tab_lock_usable_from_a_second_event_loop():
    """tmux.tab_lock: a lock contended in one event loop does not break use in a later loop."""
    async def contend():
        lock = tmux.tab_lock("@4243")
        async with lock:
            other = asyncio.create_task(_take(lock))
            await asyncio.sleep(0.02)
        await other

    async def _take(lock):
        async with lock:
            pass

    asyncio.run(contend())
    asyncio.run(contend())


# ---- audit ---------------------------------------------------------------------------------

def test_ensure_writable_creates_nested_dirs(tmp_path, monkeypatch):
    """audit.py: a CLARVIS_AUDIT_PATH in a nested missing directory is created, not refused."""
    p = tmp_path / "a" / "b" / "c" / "audit.jsonl"
    monkeypatch.setenv("CLARVIS_AUDIT_PATH", str(p))
    audit.ensure_writable()
    assert p.exists()


async def test_read_only_audit_file_refuses_before_any_key(tmux_env, keylog, tmp_path, monkeypatch):
    """DESIGN 'audit must be writable before any key is sent': an existing read-only audit file
    refuses the act up front (ClarvisError), and no key is sent."""
    p = tmp_path / "ro.jsonl"
    p.write_text("")
    p.chmod(stat.S_IRUSR)
    if os.access(p, os.W_OK):
        pytest.skip("running as a user that ignores file modes")
    monkeypatch.setenv("CLARVIS_AUDIT_PATH", str(p))
    t = tmux_env.claude("c", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.send_prompt(t.index, "unaudited")
    assert read_keylog(keylog) == []


def test_record_non_json_values_are_stringified(audit_path):
    """audit.record: a non-JSON value (Path, set) in args/result is recorded as text, never raised."""
    audit.record("t", 1, {"p": Path("/x/y")}, {"s": {1}})
    line = json.loads(audit_path.read_text().splitlines()[0])
    assert line["args"]["p"] == "/x/y"
    assert isinstance(line["result"]["s"], str)


# ---- pane.parse_input_box / _is_rule -------------------------------------------------------

RULE = "─" * 40


def test_single_rule_is_unrecognised_not_a_crash():
    """pane.py: a capture with exactly one rule line is recognised=False (refuse), never an exception."""
    box = pane.parse_input_box(f"hello\n{RULE}\n❯\xa0draft\nmode line\n")
    assert box.recognised is False


def test_sgr_22_ends_dim():
    """pane.py: SGR 22 (normal intensity) ends ghost text, so dim-then-22-then-real text is a real draft."""
    box = pane.parse_input_box(f"{RULE}\n❯\xa0\x1b[2m\x1b[22mreal text\n{RULE}\n  ? for shortcuts\n")
    assert box.recognised and box.draft == "real text"
    assert box.is_placeholder is False


def test_sgr_bold_is_not_ghost():
    """pane.py: only SGR 2 (dim) marks ghost text; bold (SGR 1) is a real draft."""
    box = pane.parse_input_box(f"{RULE}\n❯\xa0\x1b[1mbold text\x1b[0m\n{RULE}\n  ? for shortcuts\n")
    assert box.draft == "bold text" and box.is_placeholder is False


def test_below_excludes_bottom_rule():
    """pane.py Box.below: only the non-blank rows under the box; the bottom rule is not one of them."""
    box = pane.parse_input_box(f"{RULE}\n❯\xa0hi\n{RULE}\n  status one\n\n  ? for shortcuts\n")
    assert box.below == ["status one", "? for shortcuts"]


@pytest.mark.parametrize("row,expected", [
    ("─" * 5, False), ("─" * 9, False), ("─" * 10, True),
    ("──────xxxx", True), ("─────xxxxx", False),
    ("hello ─ world, this is long text", False), ("", False),
])
def test_is_rule_length_and_ratio(row, expected):
    """pane.py: a rule is at least 10 characters and at least 60% '─'."""
    assert pane._is_rule(row) is expected


# ---- pane.is_busy / parse_permission / clean_lines -----------------------------------------

def _plain(lines):
    return pane.Box(plain="\n".join(lines))


def test_is_busy_only_in_last_fifteen_lines():
    """pane.is_busy: 'esc to interrupt' counts only in the last 15 lines, not in older scrollback."""
    filler = [f"line {i}" for i in range(14)]
    assert pane.is_busy(_plain(["esc to interrupt", *filler])) is True  # 15th from the end
    assert pane.is_busy(_plain(["esc to interrupt", *filler, "one more"])) is False
    assert pane.is_busy(_plain(["esc to interrupt", *filler, "x" * 3, *filler, "tail"])) is False


def test_parse_permission_returns_last_question():
    """pane.parse_permission: with two questions on screen the last one is the live one."""
    plain = ("Do you want to run A?\n ❯ 1. Yes\n   2. No\n\n"
             "Do you want to run B?\n ❯ 1. Yes B\n   2. No B\n")
    prompt, options = pane.parse_permission(plain)
    assert prompt.endswith("Do you want to run B?")
    assert "run A" not in prompt
    assert options == ["1. Yes B", "2. No B"]


def test_parse_permission_context_capped_at_eight_lines():
    """pane.parse_permission: at most 8 non-blank context lines above the question."""
    ctx = [f"ctx {i}" for i in range(10)]
    plain = "\n".join([*ctx, "Do you want to proceed?", " ❯ 1. Yes", "   2. No"])
    prompt, _ = pane.parse_permission(plain)
    assert prompt.splitlines() == [*ctx[2:], "Do you want to proceed?"]


def test_parse_permission_rule_ends_option_scan():
    """pane.parse_permission: a rule line before any option ends the scan; options below the rule belong
    to something else, so the question has no options and the result is None."""
    plain = f"Do you want to proceed?\n{RULE}\n 1. x\n 2. y\n"
    assert pane.parse_permission(plain) is None


def test_clean_lines_keeps_content_drops_chrome():
    """pane.clean_lines: chrome (rules, spinners, status rows, banners) is dropped; content lines that
    start with ❯ or ● are kept even when they mention a banner phrase."""
    raw = "\n".join([
        "● Claude Code v2 is mentioned in this answer",
        "❯ Claude Max came up in the question",
        "❯ plain prompt line",
        "Claude Code v2.1 Opus banner",
        "Claude Max plan banner",
        RULE,
        "✻",
        "⏵⏵ bypass permissions on",
        "⏸ plan mode on",
        "real content",
    ])
    out = pane.clean_lines(raw).splitlines()
    assert out == ["● Claude Code v2 is mentioned in this answer",
                   "❯ Claude Max came up in the question",
                   "❯ plain prompt line",
                   "real content"]


def test_clean_lines_collapses_blank_runs():
    """pane.clean_lines: any run of blank lines collapses to a single blank line."""
    assert pane.clean_lines("a\n\n\n\n\nb\n\n\nc") == "a\n\nb\n\nc"


# ---- tools_read ----------------------------------------------------------------------------

@pytest.mark.parametrize("lines", [True, False, "5", 2.5, None])
async def test_read_tab_lines_must_be_an_int(tmux_env, lines):
    """DESIGN read_tab(tab, lines): lines must be an integer >= 1; booleans, strings and floats refused."""
    t = tmux_env.shell("s")
    with pytest.raises(ClarvisError):
        await R.read_tab(t.index, lines)
