"""Round 11: a pane in a tmux mode (the user's mouse wheel enters copy-mode) must never receive keys as copy-mode commands.

Root cause: the wheel puts a Claude pane in copy-mode; clarvis-mcp then `send-keys -l` its text, and in
copy-mode the keys are copy-mode commands ('f' opens a `command-prompt (jump forward)`, ':' goes to a
line, 'q' quits...). The tmux call hangs (a client is attached) or fails 'not in a mode' once per
leftover key. clarvis-mcp never cancelled anything, never asked for the pane mode, and had no timeouts.

REVISED by R13 (DESIGN "Text delivery that ignores pane mode"): the separate cancel-then-recheck guard
(`tmux.ensure_normal`, `-X cancel` calls before send-keys, the "stuck in tmux mode ... nothing was sent"
refusal) is gone. Text is pasted through buffers (works in any mode, leaves the mode alone); a named key is
ONE invocation `if-shell -F ... 'send-keys -X cancel' \\; send-keys <key>`. The tests of the removed guard were
deleted (Test-defect: they assert a separate ensure_normal/-X cancel call before send-keys); the ones that
survive here keep their R11 intent against the new mechanism. R13's own tests: tests/test_r13_delivery.py.

Interfaces (clarvis_mcp/tmux.py, clarvis_mcp/tools_*.py; everything async, `tab` = index/name):
  * Every tmux subprocess call has a timeout: default 5 s, env CLARVIS_TMUX_TIMEOUT (float, read at call
    time). On expiry the process is killed (no leftover) and ClarvisError('tmux <subcommand> timed out
    after <N> s; the pane may be stuck in a mode or prompt') is raised; the tab lock is released.
  * tmux.pane_mode(tab) -> {"in_mode": bool, "mode": str}; from `display -p -t <pane>
    '#{pane_in_mode}|#{pane_mode}'`; mode is 'none' when not in a mode, else tmux's name ('copy-mode').
  * Every acting tool that presses a named key from a pane in copy-mode adds 'cancelled_mode': '<mode>' to
    the tool result and the audit line (at the top of the line or in line['result']); text-only delivery
    (write_draft) leaves the mode alone and reports nothing.
  * Reads never cancel: tab_status, roster rows and read_draft gain 'pane_mode' ('none' or the mode
    name); read_tab flags it too. read_tab returns a str today, so the flag may be a dict key OR text:
    the test accepts either (see test_read_tab_flags_copy_mode). The screen is still returned.
  * No tool-set change.

Method: every clarvis-mcp tmux subprocess goes through a spy on asyncio.create_subprocess_exec that records each
call (kinds: bare send-keys, `-X cancel`, guarded key press = if-shell, paste-buffer, pane-mode read), asks the
REAL throwaway server before any bare `send-keys` whether the target pane is in a mode and records a violation
if so, and can put new windows into copy-mode the moment they exist. Real copy-mode on the throwaway server is
used throughout; tests that need a hang attach a real pty client (`tmux attach` on a pty).
"""
import asyncio
import fcntl
import json
import os
import pty
import select
import shutil
import stat
import struct
import subprocess
import termios
import threading
import time

import pytest

from conftest import SESSION, read_keylog
from open_fixtures import open_env  # noqa: F401  (fixture)
from clarvis_mcp import sessions, tmux
from clarvis_mcp import tools_act as A
from clarvis_mcp import tools_read as R
from clarvis_mcp.errors import ClarvisError

COPY = "copy-mode"
# ~509 chars full of copy-mode commands: f (jump prompt) : ; q and friends.
HANG_TEXT = (("note f: go to line; q quits, then j k h l / ? n N g G space b " * 12)[:508] + ".")


# ---- helpers ------------------------------------------------------------------------------------

def names(keylog):
    return [k["key"] for k in read_keylog(keylog)]


def typed(keylog):
    return "".join(k["text"] for k in read_keylog(keylog) if k["key"] == "char")


def non_char(keylog):
    return [n for n in names(keylog) if n != "char"]


def enter_copy_mode(env, tab):
    env.tmux("copy-mode", "-t", f"{SESSION}:{tab.index}")


def real_mode(env, tab):
    """(pane_in_mode as str, pane_mode) straight from the throwaway server, test side."""
    out = env.tmux("display", "-p", "-t", f"{SESSION}:{tab.index}", "#{pane_in_mode}|#{pane_mode}").strip()
    n, _, m = out.partition("|")
    return n, m


def in_mode(env, tab):
    return real_mode(env, tab)[0] not in ("0", "")


def pane_id_of(env, tab):
    return env.tmux("display", "-p", "-t", f"{SESSION}:{tab.index}", "#{pane_id}").strip()


def audit_cancelled(line):
    if line.get("cancelled_mode"):
        return line["cancelled_mode"]
    res = line.get("result")
    return res.get("cancelled_mode") if isinstance(res, dict) else None


async def bounded(coro, secs=12.0):
    """Hung tmux calls must fail the test, not the suite."""
    return await asyncio.wait_for(coro, secs)


class Spy:
    """Wraps asyncio.create_subprocess_exec for `tmux` calls only. See the module docstring."""

    def __init__(self, env):
        self.env = env
        self.calls = []            # dict(sub, kind, pane, t0)
        self.violations = []       # bare send-keys (no -X) issued while the target pane was in a mode
        self.procs = []
        self.copy_on_new_window = False   # new windows are put in copy-mode the moment they exist
        self._injected = False

    # -- test-side tmux (synchronous, not recorded)
    def run(self, *a):
        return subprocess.run(["tmux", "-L", self.env.socket, *a], capture_output=True, text=True, env=self.env.env)

    def _pane(self, sub):
        if "-t" not in sub:
            return None, None
        r = self.run("display", "-p", "-t", sub[sub.index("-t") + 1], "#{pane_id}|#{pane_in_mode}")
        pid, _, n = r.stdout.strip().partition("|")
        return pid or None, n

    def install(self, mp):
        orig = asyncio.create_subprocess_exec

        async def fake(*argv, **kw):
            if not argv or argv[0] != "tmux":
                return await orig(*argv, **kw)
            sub = list(argv[1:])
            if sub[:1] == ["-L"]:
                sub = sub[2:]
            run = self._plan(argv, sub)
            proc = await orig(*run, **kw)
            self.procs.append(proc)
            return proc

        mp.setattr(asyncio, "create_subprocess_exec", fake)
        mp.setattr(asyncio.subprocess, "create_subprocess_exec", fake)

    def _plan(self, argv, sub):
        rec = {"sub": sub, "kind": "other", "pane": None, "t0": time.monotonic()}
        self.calls.append(rec)
        cmd = sub[0] if sub else ""
        if cmd == "send-keys" and "-X" in sub:
            rec["kind"] = "cancel"  # a separate cancel: only the timeout recovery may issue one
            rec["pane"], _ = self._pane(sub)
            return argv
        if cmd == "if-shell":
            rec["kind"] = "press"  # the guarded key press: cancel-if-in-mode and the key in ONE invocation
            rec["pane"], _ = self._pane(sub)
            return argv
        if cmd == "paste-buffer":
            rec["kind"] = "paste"
            rec["pane"], _ = self._pane(sub)
            return argv
        if cmd == "send-keys":
            rec["kind"] = "keys"
            rec["pane"], n = self._pane(sub)
            if n not in (None, "0", ""):
                self.violations.append(sub)
            return argv
        if cmd == "display" and any("pane_in_mode" in a for a in sub):
            rec["kind"] = "mode"
            rec["pane"], _ = self._pane(sub)
            return argv
        if cmd == "new-window" and self.copy_on_new_window:
            r = self.run(*sub)
            self.run("copy-mode", "-t", r.stdout.strip().split("|~|")[5])
            return ("printf", "%s", r.stdout)
        return argv

    def of(self, kind):
        return [c for c in self.calls if c["kind"] == kind]

    @property
    def cancels(self):
        return self.of("cancel")

    @property
    def keys(self):
        return self.of("keys")

    @property
    def presses(self):
        return self.of("press")

    @property
    def pastes(self):
        return self.of("paste")

    def clean(self):
        assert self.violations == [], f"bare keys were sent into a pane in a mode: {self.violations}"
        for c in self.cancels:
            assert c["sub"][c["sub"].index("-X") + 1:] == ["cancel"], c["sub"]


@pytest.fixture
def spy(tmux_env, monkeypatch):
    s = Spy(tmux_env)
    s.install(monkeypatch)
    return s


@pytest.fixture
def mm_home(claude_home):
    d = claude_home / "skills" / "manager-mode"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: manager-mode\n---\n")
    return claude_home


@pytest.fixture
def client(tmux_env):
    """A real tmux client on a pty, attached to the test session: what makes 'f' open a prompt (hang)."""
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
    env = dict(tmux_env.env, TERM="xterm-256color")
    p = subprocess.Popen(["tmux", "-L", tmux_env.socket, "attach", "-t", tmux_env.session],
                         stdin=slave, stdout=slave, stderr=slave, env=env, start_new_session=True)
    os.close(slave)
    stop = threading.Event()

    def drain():
        while True:
            try:
                if select.select([master], [], [], 0.2)[0]:
                    if not os.read(master, 65536):
                        return
                elif stop.is_set():
                    return
            except OSError:
                return

    th = threading.Thread(target=drain, daemon=True)
    th.start()
    end = time.time() + 5
    while time.time() < end and not tmux_env.tmux("list-clients", check=False).strip():
        time.sleep(0.05)
    assert tmux_env.tmux("list-clients").strip(), "could not attach a pty client to the throwaway server"
    yield p
    stop.set()
    p.kill()
    p.wait()
    th.join(2)
    os.close(master)


# ---- tmux.pane_mode -----------------------------------------------------------------------------

async def test_pane_mode_normal_pane(tmux_env):
    """R11 spec 2: a pane in no mode reports in_mode False and mode 'none'."""
    t = tmux_env.claude("c")
    assert await tmux.pane_mode(t.index) == {"in_mode": False, "mode": "none"}


async def test_pane_mode_copy_mode_then_back(tmux_env):
    """R11 spec 2: copy-mode shows as in_mode True, mode 'copy-mode'; leaving it reads 'none' again."""
    t = tmux_env.claude("c")
    enter_copy_mode(tmux_env, t)
    assert await tmux.pane_mode(t.index) == {"in_mode": True, "mode": COPY}
    assert await tmux.pane_mode(t.name) == {"in_mode": True, "mode": COPY}
    tmux_env.tmux("send-keys", "-t", f"{SESSION}:{t.index}", "-X", "cancel")
    assert await tmux.pane_mode(t.index) == {"in_mode": False, "mode": "none"}


async def test_pane_mode_other_mode_names_the_mode(tmux_env):
    """R11 spec 2: any tmux mode is named (here the tree chooser), not just copy-mode."""
    t = tmux_env.claude("c")
    tmux_env.tmux("choose-tree", "-t", f"{SESSION}:{t.index}")
    assert await tmux.pane_mode(t.index) == {"in_mode": True, "mode": "tree-mode"}


async def test_pane_mode_unknown_tab_raises(tmux_env):
    """R11 spec 2: an unknown tab is an error like everywhere else."""
    with pytest.raises(ClarvisError):
        await tmux.pane_mode("ghost")


# ---- acting tools: copy-mode is cancelled, then the action works ---------------------------------

# name -> (claude flags, call(tab), expected non-char keys, typed text, base result subset)
CASES = {
    "send_prompt": ([], lambda t: A.send_prompt(t, "hello there"), ["Enter"], "hello there", {"sent": "hello there"}),
    "write_draft": ([], lambda t: A.write_draft(t, "park me"), [], "park me", {"written": "park me"}),
    "send_slash": ([], lambda t: A.send_slash(t, "/compact", draft=False), ["Enter"], "/compact", {"sent": "/compact"}),
    "set_caveman_mode": ([], lambda t: A.set_caveman_mode(t, "lite", draft=False), ["Enter"], "/caveman:caveman lite",
                         {"sent": "/caveman:caveman lite"}),
    "set_manager_mode": ([], lambda t: A.set_manager_mode(t, "plan the day", draft=False), ["Enter"],
                         "/manager-mode plan the day", {"sent": "/manager-mode plan the day"}),
    "interrupt": (["--busy"], lambda t: A.interrupt(t), ["Escape"], "", {"sent": "Escape"}),
    "clear_draft": (["--draft", "x"], lambda t: A.clear_draft(t), ["C-u"] * 5, "", {"cleared": True}),
    "answer_permission": (["--permission"], lambda t: A.answer_permission(t, "allow"), ["Enter"], "",
                          {"decision": "allow"}),
    "choose_option": (["--permission"], lambda t: A.choose_option(t, 2), [], "2", {"option": 2}),
    "set_mode": ([], lambda t: A.set_mode(t, "plan"), ["BTab"], "", {"status": "set", "mode": "plan"}),
}


@pytest.mark.parametrize("tool", list(CASES))
async def test_tool_acts_from_copy_mode(tmux_env, spy, keylog, audit_lines, mm_home, tool):
    """R11 spec 3 (revised by R13): pane in copy-mode => the tool's text arrives intact (pasted, whatever the mode)
    and each of its keys arrives once through ONE guarded invocation that leaves the mode; a tool that presses a
    key reports cancelled_mode in result and audit; write_draft (text only) leaves the pane in copy-mode and
    reports nothing. No bare send-keys, no separate -X cancel, ever."""
    flags, call, want_keys, want_text, base = CASES[tool]
    pressed_a_key = bool(want_keys) or tool == "choose_option"  # choose_option's one key is the digit
    t = tmux_env.claude("c", *flags, "--keylog", str(keylog))
    enter_copy_mode(tmux_env, t)
    r = await bounded(call(t.index))
    assert {k: r[k] for k in base} == base
    for _ in range(40):  # the fake logs keys asynchronously: wait for the log, do not race it
        if typed(keylog) == want_text and set(non_char(keylog)) >= set(want_keys):
            break
        await asyncio.sleep(0.05)
    assert typed(keylog) == want_text
    assert set(non_char(keylog)) == set(want_keys) and (want_keys or non_char(keylog) == [])
    if want_keys:
        assert non_char(keylog)[0] == want_keys[0]
    assert spy.cancels == [] and spy.keys == [], "no bare send-keys and no separate cancel"
    assert len(spy.presses) == len(non_char(keylog)) + (1 if tool == "choose_option" else 0)
    assert {c["pane"] for c in spy.presses + spy.pastes} <= {pane_id_of(tmux_env, t)}
    spy.clean()
    (line,) = audit_lines()
    assert line["tool"] == tool and "refused" not in str(line["result"])
    if pressed_a_key:
        assert r.get("cancelled_mode") == COPY and audit_cancelled(line) == COPY
        assert not in_mode(tmux_env, t)
    else:
        assert "cancelled_mode" not in r and audit_cancelled(line) is None
        assert in_mode(tmux_env, t), "text delivery alone must not change the pane mode"


@pytest.mark.parametrize("tool", list(CASES))
async def test_tool_on_normal_pane_adds_nothing(tmux_env, spy, keylog, audit_lines, mm_home, tool):
    """R11 spec 3: a normal pane costs zero -X calls, the result has no cancelled_mode, the audit neither."""
    flags, call, want_keys, want_text, base = CASES[tool]
    t = tmux_env.claude("c", *flags, "--keylog", str(keylog))
    r = await bounded(call(t.index))
    assert "cancelled_mode" not in r and {k: r[k] for k in base} == base
    assert spy.cancels == [] and typed(keylog) == want_text
    assert audit_cancelled(audit_lines()[0]) is None
    spy.clean()


async def test_tool_only_touches_the_named_tab_of_three(tmux_env, spy, tmp_path):
    """R11 spec 3: three Claude tabs all in copy-mode; a tool on the middle one pastes, presses and leaves the mode only there."""
    logs = {n: tmp_path / f"{n}.jsonl" for n in "abc"}
    tabs = {n: tmux_env.claude(n, "--keylog", str(logs[n])) for n in "abc"}
    for t in tabs.values():
        enter_copy_mode(tmux_env, t)
    r = await bounded(A.send_prompt(tabs["b"].index, "only b"))
    assert r["cancelled_mode"] == COPY
    assert typed(logs["b"]) == "only b"
    assert read_keylog(logs["a"]) == [] and read_keylog(logs["c"]) == []
    assert in_mode(tmux_env, tabs["a"]) and in_mode(tmux_env, tabs["c"]) and not in_mode(tmux_env, tabs["b"])
    pid = pane_id_of(tmux_env, tabs["b"])
    assert {c["pane"] for c in spy.pastes} == {pid} and {c["pane"] for c in spy.presses} == {pid}
    assert spy.cancels == [] and spy.keys == []
    spy.clean()


@pytest.mark.parametrize("kind", ["unrecognised", "non-claude"])
async def test_copy_mode_pane_that_is_not_a_recognised_claude_is_still_refused(tmux_env, spy, keylog, audit_lines, kind):
    """R11 spec 3: the tool proceeds only when the pane is normal AND the Claude box is recognised; otherwise
    the usual refusal and no key."""
    if kind == "unrecognised":
        t = tmux_env.claude("old", "--unrecognised", "--keylog", str(keylog))
        want = "not recognised"
    else:
        t = tmux_env.impostor("imp", "--keylog", str(keylog))
        want = "not a Claude pane"
    enter_copy_mode(tmux_env, t)
    with pytest.raises(ClarvisError, match=want):
        await bounded(A.send_prompt(t.index, "hi"))
    assert spy.keys == [] and read_keylog(keylog) == []
    spy.clean()
    (line,) = audit_lines()
    assert want in line["result"]["refused"]


# ---- the exact text that used to hang, with a real client attached --------------------------------

async def test_long_text_with_copy_mode_commands_arrives_intact(tmux_env, spy, client, keylog, audit_lines):
    """R11 root cause: with a client attached, a 509-char text containing f : ; q sent into a copy-mode pane
    hung tmux. Now: cancelled first, finishes within seconds, arrives byte for byte."""
    assert len(HANG_TEXT) == 509
    t = tmux_env.claude("c", "--wrap", "--keylog", str(keylog))
    enter_copy_mode(tmux_env, t)
    t0 = time.monotonic()
    r = await bounded(A.send_prompt(t.index, HANG_TEXT), 15)
    assert time.monotonic() - t0 < 6
    assert r["cancelled_mode"] == COPY and r["sent"] == HANG_TEXT
    assert typed(keylog) == HANG_TEXT and non_char(keylog) == ["Enter"]
    assert not in_mode(tmux_env, t)
    spy.clean()
    assert audit_cancelled(audit_lines()[0]) == COPY


async def test_open_command_prompt_is_cleared_and_text_arrives(tmux_env, spy, client, keylog):
    """R11 root cause, prompt state: a stray 'f' in copy-mode opened `(jump forward)` on the client and the
    send-keys that did it is still blocked (tmux leaves that process blocked even after the cancel, so only
    the pane's state and the arriving text are asserted). A tool call now cancels the mode and the text
    arrives intact."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    enter_copy_mode(tmux_env, t)
    stray = subprocess.Popen(["tmux", "-L", tmux_env.socket, "send-keys", "-t", f"{SESSION}:{t.index}", "f"],
                             env=tmux_env.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        time.sleep(0.4)
        if stray.poll() is not None:
            pytest.skip("a lone 'f' did not leave a blocked command-prompt on this tmux; not reproducible here")
        r = await bounded(A.send_prompt(t.index, "after the prompt"), 15)
        assert r["cancelled_mode"] == COPY
        assert typed(keylog) == "after the prompt" and non_char(keylog) == ["Enter"]
        assert not in_mode(tmux_env, t)
        spy.clean()
    finally:
        stray.kill()
        stray.wait()


# ---- sessions: send_startup and start_session --------------------------------------------------

async def test_send_startup_from_copy_mode(tmux_env, spy, keylog):
    """R11 spec 3 (tools_open send paths): the plan runner's startup lines arrive whole from a pane in copy-mode
    (pasted; each Enter is one guarded press that leaves the mode)."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    enter_copy_mode(tmux_env, t)
    w = next(x for x in await tmux.list_windows() if x.index == t.index)
    await bounded(sessions.send_startup(w, ["/compact", "then do the thing"]))
    assert typed(keylog) == "/compactthen do the thing" and non_char(keylog) == ["Enter", "Enter"]
    assert len(spy.presses) == 2 and spy.cancels == [] and spy.keys == [] and not in_mode(tmux_env, t)
    spy.clean()


async def test_start_session_types_its_command_into_a_new_window_that_is_in_copy_mode(open_env, spy, monkeypatch):
    """R11 spec 3 (tools_open send paths): a new window the wheel already put in copy-mode still gets the
    `claude ...` command line, pasted (not typed as copy-mode commands), and its Enter leaves the mode."""
    from clarvis_mcp import tools_open as T
    monkeypatch.setenv("CLARVIS_SESSION_WAIT", "3")
    spy.copy_on_new_window = True
    r = await bounded(T.open_session("alpha", "wheel"), 20)
    assert len(open_env.wait_runs(1)) == 1, "the claude command never reached the new window's shell"
    assert isinstance(r["tab"], int)
    assert spy.cancels == [] and spy.keys == [] and len(spy.presses) >= 1
    spy.clean()


# ---- read tools: report the mode, never cancel ------------------------------------------------------

async def test_tab_status_and_read_draft_report_pane_mode(tmux_env, spy):
    """R11 spec 4: tab_status and read_draft carry 'pane_mode': 'none' normally, the mode name in copy-mode,
    and still answer from the screen."""
    t = tmux_env.claude("c", "--draft", "keep me")
    assert (await R.tab_status(t.index))["pane_mode"] == "none"
    assert (await R.read_draft(t.index))["pane_mode"] == "none"
    enter_copy_mode(tmux_env, t)
    st = await R.tab_status(t.index)
    assert st["pane_mode"] == COPY and st["draft"] == "keep me" and st["state"] == "idle"
    rd = await R.read_draft(t.index)
    assert rd["pane_mode"] == COPY and rd["draft"] == "keep me" and rd["present"] is True
    assert spy.cancels == [] and spy.keys == [] and in_mode(tmux_env, t)


async def test_roster_rows_report_pane_mode(tmux_env, spy):
    """R11 spec 4: every roster row (Claude or not) carries pane_mode; only the pane in copy-mode shows it."""
    c = tmux_env.claude("c")
    s = tmux_env.shell("s")
    enter_copy_mode(tmux_env, c)
    rows = {r["index"]: r for r in await R.roster()}
    assert rows[c.index]["pane_mode"] == COPY
    assert rows[s.index]["pane_mode"] == "none" and rows[0]["pane_mode"] == "none"
    enter_copy_mode(tmux_env, s)
    assert {r["index"]: r for r in await R.roster()}[s.index]["pane_mode"] == COPY
    assert spy.cancels == [] and spy.keys == []


async def test_read_tab_flags_copy_mode(tmux_env, spy):
    """R11 spec 4: read_tab on a pane in copy-mode still returns the screen but flags pane_mode. read_tab
    returns a str today; a dict with a 'pane_mode' key or text naming the mode are both accepted. A normal
    pane never mentions copy-mode."""
    t = tmux_env.claude("c")
    await A.send_prompt(t.index, "marker line")
    tmux_env.wait_for(t, "● got: marker line")

    def flat(r):
        return json.dumps(r) if isinstance(r, dict) else r

    assert COPY not in flat(await R.read_tab(t.index))
    enter_copy_mode(tmux_env, t)
    r = await R.read_tab(t.index)
    assert "marker line" in flat(r), "the screen must still be returned"
    assert COPY in flat(r), "the caller must be told the pane is in copy-mode"
    if isinstance(r, dict):
        assert r["pane_mode"] == COPY
    assert in_mode(tmux_env, t)


async def test_reads_never_cancel(tmux_env, spy):
    """R11 spec 4: no read tool sends any key or -X command; the pane is still in copy-mode afterwards."""
    t = tmux_env.claude("c")
    enter_copy_mode(tmux_env, t)
    await R.roster()
    await R.read_tab(t.index)
    await R.tab_status(t.index)
    await R.read_draft(t.index)
    await R.pending_permission(t.index)
    assert [c for c in spy.calls if c["sub"][0] == "send-keys"] == []
    assert in_mode(tmux_env, t)


# ---- timeouts in tmux.py ------------------------------------------------------------------------

STUB = """#!/bin/bash
# test double for tmux. CLARVIS_STUB_FLAG names the subcommand to hang ('*' = all; send-keys spares -X).
args=("$@")
[ "${args[0]}" = "-L" ] && args=("${args[@]:2}")
sub="${args[0]}"
want=$(cat "$CLARVIS_STUB_FLAG" 2>/dev/null)
hang=0
if [ "$want" = "*" ]; then hang=1
elif [ -n "$want" ] && [ "$want" = "$sub" ]; then
  hang=1
  for a in "${args[@]}"; do [ "$a" = "-X" ] && hang=0; done
fi
if [ $hang = 1 ]; then echo $$ >> "$CLARVIS_STUB_PIDS"; exec sleep 60; fi
exec "$CLARVIS_REAL_TMUX" "$@"
"""


class Stub:
    def __init__(self, tmp_path, monkeypatch):
        d = tmp_path / "stubtmux"
        d.mkdir()
        self.flag, self.pids = tmp_path / "hang.flag", tmp_path / "hung.pids"
        script = d / "tmux"
        script.write_text(STUB)
        script.chmod(script.stat().st_mode | stat.S_IEXEC)
        monkeypatch.setenv("CLARVIS_REAL_TMUX", shutil.which("tmux"))
        monkeypatch.setenv("CLARVIS_STUB_FLAG", str(self.flag))
        monkeypatch.setenv("CLARVIS_STUB_PIDS", str(self.pids))
        monkeypatch.setenv("PATH", f"{d}:{os.environ['PATH']}")

    def hang(self, what="*"):
        self.flag.write_text(what)

    def release(self):
        self.flag.unlink(missing_ok=True)

    def hung(self):
        return [int(x) for x in self.pids.read_text().split()] if self.pids.exists() else []


def alive(pid):
    try:
        return open(f"/proc/{pid}/stat").read().rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False


def assert_all_dead(pids):
    end = time.time() + 1.5
    while time.time() < end and any(alive(p) for p in pids):
        time.sleep(0.05)
    assert [p for p in pids if alive(p)] == [], "a hung tmux process was left running"


@pytest.fixture
def stub(tmux_env, tmp_path, monkeypatch):
    return Stub(tmp_path, monkeypatch)


async def test_hung_tmux_call_times_out_and_is_killed(tmux_env, stub, monkeypatch):
    """R11 spec 1: a tmux call that never returns raises ClarvisError('tmux <sub> timed out after N s; the pane
    may be stuck in a mode or prompt') after CLARVIS_TMUX_TIMEOUT, and the process is gone."""
    monkeypatch.setenv("CLARVIS_TMUX_TIMEOUT", "0.5")
    stub.hang("*")
    t0 = time.monotonic()
    with pytest.raises(ClarvisError, match=r"tmux list-windows timed out after 0\.5\d*\s*s.*stuck in a mode or prompt"):
        await bounded(tmux.list_windows(), 10)
    assert 0.4 <= time.monotonic() - t0 < 3
    assert len(stub.hung()) == 1
    assert_all_dead(stub.hung())


async def test_timeout_env_is_read_at_call_time(tmux_env, stub, monkeypatch):
    """R11 spec 1: CLARVIS_TMUX_TIMEOUT is read on every call, not at import."""
    stub.hang("*")
    for secs, lo, hi in (("0.3", 0.25, 1.2), ("1.2", 1.1, 2.5)):
        monkeypatch.setenv("CLARVIS_TMUX_TIMEOUT", secs)
        t0 = time.monotonic()
        with pytest.raises(ClarvisError, match="timed out"):
            await bounded(tmux.list_windows(), 10)
        assert lo <= time.monotonic() - t0 < hi
    assert_all_dead(stub.hung())


async def test_default_timeout_is_five_seconds(tmux_env, stub, monkeypatch):
    """R11 spec 1: with the env unset, a hung call gives up after about 5 s (this test takes ~5 s)."""
    monkeypatch.delenv("CLARVIS_TMUX_TIMEOUT", raising=False)
    stub.hang("*")
    t0 = time.monotonic()
    with pytest.raises(ClarvisError, match=r"timed out after 5"):
        await bounded(tmux.list_windows(), 15)
    assert 4.5 <= time.monotonic() - t0 < 8
    assert_all_dead(stub.hung())


async def test_timeout_releases_the_tab_lock_and_next_call_runs(tmux_env, stub, monkeypatch, keylog, audit_lines):
    """R11 spec 1 (revised by R13: text is delivered by paste-buffer, so that is the call that hangs): a call that
    hangs inside an acting tool times out, the refusal is audited, the tab lock is free, and the next call (and one
    queued behind it) goes through."""
    monkeypatch.setenv("CLARVIS_TMUX_TIMEOUT", "0.5")
    t = tmux_env.claude("c", "--keylog", str(keylog))
    w = next(x for x in await tmux.list_windows() if x.index == t.index)
    stub.hang("paste-buffer")
    first = asyncio.ensure_future(A.send_prompt(t.index, "first"))
    await asyncio.sleep(0.2)
    queued = asyncio.ensure_future(A.write_draft(t.index, "second"))
    await asyncio.sleep(0.1)
    stub.release()  # the hung call stays hung; calls after this one are healthy
    r1, r2 = await bounded(asyncio.gather(first, queued, return_exceptions=True), 15)
    assert isinstance(r1, ClarvisError) and "timed out" in str(r1)
    assert r2 == {"written": "second"}
    assert not tmux.tab_lock(w.window_id).locked()
    assert typed(keylog) == "second" and "Enter" not in names(keylog)
    assert_all_dead(stub.hung())
    lines = audit_lines()
    assert [l["tool"] for l in lines] == ["send_prompt", "write_draft"]
    assert "timed out" in lines[0]["result"]["refused"]
    r3 = await bounded(A.clear_draft(t.index))
    assert r3["cleared"] is True
