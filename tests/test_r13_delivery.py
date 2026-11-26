"""Round 13: text delivery that ignores pane mode (DESIGN.md "Text delivery that ignores pane mode").

Root cause (copy-mode incidents): text typed with `send-keys -l` into a pane the user's mouse wheel put in
copy-mode runs as copy-mode commands; f/F/t/T each open a `command-prompt` that stacks on the user's client
(44-60 Escapes needed), the tmux call blocks, and a separate "check mode, then send" guard loses text when the
wheel fires between the two calls.

Interfaces assumed (clarvis_mcp/tmux.py; all async, `tab` = window index or name):
  * tmux.deliver_text(tab, text): text goes through tmux buffers and is never typed. Per call one unique buffer
    name; text cut into chunks of at most 200 characters, each chunk
        tmux load-buffer -b <name> -          (chunk on STDIN, never an argv element)
        tmux paste-buffer -r -d -b <name> -t <pane_id>        (no -p; target is the pane id, `%N`)
    with a short gap between chunks. The call leaves no buffer behind (also when it fails). Text with a control
    character (< 0x20, 0x7f) or an empty/non-str text raises ClarvisError before ANY tmux call. It sends no
    key, no `-X`, no `if-shell` and never touches the pane mode.
  * tmux.press_key(tab, key): one named key (tmux.ALLOWED_KEYS). Exactly ONE tmux invocation after the tab is
    resolved:
        tmux if-shell -F -t <pane_id> '#{pane_in_mode}' 'send-keys -t <pane_id> -X cancel' \\; send-keys -t <pane_id> <key>
    (argv element ";" or "\\;" between the two commands). A key outside the allow-list raises ClarvisError before
    any tmux call. Timeout recovery: when that call times out (it is killed), and the pane is in a mode, the
    code runs `send-keys -t <pane_id> -X cancel` once and then `send-keys -K -c <client> C-g` once per attached
    client (clients from `list-clients -F '#{client_name}'`); a pane that is not in a mode gets neither. The
    ClarvisError that is raised still says "timed out", and names what was done (the words "cancel" and "C-g").
  * tmux.send_keys(tab, keys, literal=False) stays as the thin entry old callers use: literal=True is
    deliver_text, a list of keys is press_key per key (allow-list checked for all keys before any call).
  * tmux.ensure_normal (the separate cancel-then-recheck guard) is gone: no code path issues a separate
    pane_in_mode read right before a key, and none issues `send-keys -X cancel` except the timeout recovery.
  * Acting tools use them. `cancelled_mode: "copy-mode"` appears in the result and the audit line when the pane
    was in copy-mode when the tool started and the tool pressed at least one named key (that is when the guard
    cancels). A tool that only delivers text (write_draft) leaves the pane in copy-mode and reports nothing.
  * Validation (text, allow-list) still precedes any call that touches the pane.

Method: every clarvis-mcp tmux subprocess goes through ArgvSpy (create_subprocess_exec wrapper) that records argv,
exit code, duration, and tees every load-buffer stdin into a file, so the argv can be checked for shape and
for "text never in argv", and the chunks reassembled. Real copy-mode, real pty-attached clients (conftest
PtyClient) and a wheel hammer (SGR wheel-up written to the client pty every few ms) are used throughout.
"""
import asyncio
import json
import math
import os
import random
import subprocess
import time

import pytest

from conftest import SESSION, read_keylog
from open_fixtures import open_env  # noqa: F401  (fixture)
from test_r11_pane_mode import Stub, assert_all_dead
from clarvis_mcp import tmux
from clarvis_mcp import tools_act as A
from clarvis_mcp import tools_open as T
from clarvis_mcp.errors import ClarvisError

COPY = "copy-mode"
SLOW = 2.5  # no single tmux call may take longer than this (the tmux timeout is set to 3 s in hammer tests)
GUARD_FORM = "send-keys -t {p} -X cancel"


def rnd(n, seed=13):
    """n characters full of copy-mode commands (f F t T open prompts; : / ? jump and search)."""
    r = random.Random(seed)
    return "".join(r.choice("fFtT:/?abc def") for _ in range(n))


# ---- helpers ------------------------------------------------------------------------------------

def names(keylog):
    return [k["key"] for k in read_keylog(keylog)]


def typed(keylog):
    return "".join(k["text"] for k in read_keylog(keylog) if k["key"] == "char")


def non_char(keylog):
    return [n for n in names(keylog) if n != "char"]


def enter_copy_mode(env, tab):
    env.tmux("copy-mode", "-t", f"{SESSION}:{tab.index}")


def in_mode(env, tab):
    return env.tmux("display", "-p", "-t", f"{SESSION}:{tab.index}", "#{pane_in_mode}").strip() not in ("0", "")


def pane_id_of(env, tab):
    return env.tmux("display", "-p", "-t", f"{SESSION}:{tab.index}", "#{pane_id}").strip()


def buffers(env):
    return env.tmux("list-buffers", "-F", "#{buffer_name}").split()


def flag(sub, f):
    """Value after flag f in an argv, or None."""
    return sub[sub.index(f) + 1] if f in sub and sub.index(f) + 1 < len(sub) else None


async def bounded(coro, secs=30.0):
    return await asyncio.wait_for(coro, secs)


async def wait_typed(keylog, text, secs=8.0):
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if typed(keylog) == text:
            return
        await asyncio.sleep(0.05)
    got = typed(keylog)
    assert got == text, f"app received {len(got)} chars, expected {len(text)}; first difference at " \
        f"{next((i for i, (a, b) in enumerate(zip(got, text)) if a != b), min(len(got), len(text)))}"


async def wait_names(keylog, want, secs=15.0):
    end = time.monotonic() + secs
    while time.monotonic() < end and len(names(keylog)) < len(want):
        await asyncio.sleep(0.05)
    assert names(keylog) == want


def audit_cancelled(line):
    if line.get("cancelled_mode"):
        return line["cancelled_mode"]
    res = line.get("result")
    return res.get("cancelled_mode") if isinstance(res, dict) else None


class ArgvSpy:
    def __init__(self, env, tmp_path):
        self.env = env
        self.dir = tmp_path / "argv_spy"
        self.dir.mkdir()
        self.calls = []  # dict(sub, t0, dur, rc, file)
        self.copy_on_new_window = False

    def run(self, *a):
        return subprocess.run(["tmux", "-L", self.env.socket, *a], capture_output=True, text=True, env=self.env.env)

    def install(self, mp):
        orig = asyncio.create_subprocess_exec

        async def fake(*argv, **kw):
            if not argv or argv[0] != "tmux":
                return await orig(*argv, **kw)
            sub = list(argv[1:])
            if sub[:1] == ["-L"]:
                sub = sub[2:]
            rec = {"sub": sub, "t0": time.monotonic(), "dur": None, "rc": None, "file": None}
            self.calls.append(rec)
            run = argv
            if sub and sub[0] == "load-buffer":
                rec["file"] = self.dir / f"chunk{len(self.calls)}"
                run = ("bash", "-c", 'tee "$1" | "${@:2}"', "bash", str(rec["file"]), *argv)
            elif sub and sub[0] == "new-window" and self.copy_on_new_window:
                r = self.run(*sub)
                self.run("copy-mode", "-t", r.stdout.strip().split("|~|")[5])
                run = ("printf", "%s", r.stdout)
            proc = await orig(*run, **kw)
            real = proc.communicate

            async def communicate(*a, **k):
                try:
                    return await real(*a, **k)
                finally:
                    rec["dur"] = time.monotonic() - rec["t0"]
                    rec["rc"] = proc.returncode

            proc.communicate = communicate
            return proc

        mp.setattr(asyncio, "create_subprocess_exec", fake)
        mp.setattr(asyncio.subprocess, "create_subprocess_exec", fake)

    def of(self, name):
        return [c for c in self.calls if c["sub"] and c["sub"][0] == name]

    @property
    def subs(self):
        return {c["sub"][0] for c in self.calls if c["sub"]}

    def chunks(self):
        return [c["file"].read_bytes().decode("utf-8") if c["file"].exists() else "" for c in self.of("load-buffer")]

    def guards(self):
        return self.of("if-shell")

    def slowest(self):
        return max((c["dur"] if c["dur"] is not None else 999.0 for c in self.calls), default=0.0)

    def failed(self):
        """Calls that exited non-zero. A best-effort delete-buffer cleanup may fail ('no buffer': -d already took it)."""
        return [c["sub"] for c in self.calls if c["rc"] not in (0, None) and c["sub"][0] != "delete-buffer"]

    def reset(self):
        self.calls.clear()


@pytest.fixture
def argv(tmux_env, tmp_path, monkeypatch):
    s = ArgvSpy(tmux_env, tmp_path)
    s.install(monkeypatch)
    return s


@pytest.fixture
def stub(tmux_env, tmp_path, monkeypatch):
    return Stub(tmp_path, monkeypatch)


@pytest.fixture
def mm_home(claude_home):
    d = claude_home / "skills" / "manager-mode"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: manager-mode\n---\n")
    return claude_home


EDGE = {
    "semicolon": "a;",
    "backslash-semicolon": "a\\;",
    "dashes": "-x --foo",
    "format-chars": "#{pane_id} %1 $HOME",
    "copy-mode-keys": "f F t T : / ?",
    "unicode": "héllo wörld ✓ 日本語 🙂 ünï",
    "padded": "  x  y  ",
    "509-fFtT": rnd(509, 5),
    "long-2300": rnd(2300, 6),
}


def assert_guard_form(sub, pane, key=None):
    """if-shell -F -t <pane> '#{pane_in_mode}' 'send-keys -t <pane> -X cancel' ; send-keys -t <pane> <key>"""
    assert sub[:5] == ["if-shell", "-F", "-t", pane, "#{pane_in_mode}"], sub
    assert sub[5] == GUARD_FORM.format(p=pane), sub
    assert sub[6] in (";", "\\;"), sub
    assert sub[7:10] == ["send-keys", "-t", pane], sub
    assert len(sub) >= 11 and all(k in tmux.ALLOWED_KEYS for k in sub[10:]), sub
    if key is not None:
        assert sub[10:] == [key], sub


# ---- (1) text delivery: buffers, never send-keys -l, never argv --------------------------------------

@pytest.mark.parametrize("label", list(EDGE))
async def test_text_goes_through_buffers_and_arrives_exactly(tmux_env, argv, keylog, label):
    """R13 (1): load-buffer (stdin) + paste-buffer -r -d to the pane id; never send-keys, never the text as an
    argv element; chunks of at most 200 chars that reassemble to the text; no buffer left; the app got it all."""
    text = EDGE[label]
    t = tmux_env.claude("c", "--keylog", str(keylog))
    pid = pane_id_of(tmux_env, t)
    await bounded(tmux.deliver_text(t.index, text))
    await wait_typed(keylog, text)
    assert argv.of("send-keys") == [], "text must never be typed with send-keys (-l)"
    loads, pastes = argv.of("load-buffer"), argv.of("paste-buffer")
    chunks = argv.chunks()
    assert len(loads) == len(pastes) == len(chunks) == math.ceil(len(text) / 200)
    assert all(0 < len(c) <= 200 for c in chunks)
    assert "".join(chunks) == text
    for l, p, c in zip(loads, pastes, chunks):
        name = flag(l["sub"], "-b")
        assert name and l["sub"][-1] == "-" and len(l["sub"]) == 4, f"load-buffer -b <name> - expected: {l['sub']}"
        assert flag(p["sub"], "-b") == name, "each paste takes the buffer just loaded"
        assert "-r" in p["sub"] and "-d" in p["sub"] and "-p" not in p["sub"], p["sub"]
        assert flag(p["sub"], "-t") == pid, f"paste must target the pane id {pid}: {p['sub']}"
    for call in argv.calls:
        for a in call["sub"]:
            assert not any(c in a for c in chunks), f"the text leaked into argv: {call['sub']}"
    assert buffers(tmux_env) == [], "buffers must be deleted after delivery"
    assert argv.failed() == []


async def test_buffer_names_are_unique_per_call(tmux_env, argv, keylog):
    """R13 (1): every call has its own buffer name (two calls never share one), none is a fixed name."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await bounded(tmux.deliver_text(t.index, rnd(450, 1)))
    first = {flag(c["sub"], "-b") for c in argv.of("load-buffer")}
    argv.reset()
    await bounded(tmux.deliver_text(t.index, rnd(450, 2)))
    second = {flag(c["sub"], "-b") for c in argv.of("load-buffer")}
    assert first and second and not (first & second)
    assert None not in first | second and all(n.strip() for n in first | second)
    await wait_typed(keylog, rnd(450, 1) + rnd(450, 2))
    assert buffers(tmux_env) == []


async def test_concurrent_deliveries_to_two_tabs_do_not_cross(tmux_env, argv, tmp_path):
    """R13 (1): unique buffers mean two simultaneous deliveries to different tabs never clobber each other."""
    la, lb = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    a, b = tmux_env.claude("a", "--keylog", str(la)), tmux_env.claude("b", "--keylog", str(lb))
    ta, tb = rnd(1200, 3), rnd(1200, 4)
    await bounded(asyncio.gather(tmux.deliver_text(a.index, ta), tmux.deliver_text(b.index, tb)))
    await wait_typed(la, ta)
    await wait_typed(lb, tb)
    assert buffers(tmux_env) == []
    assert argv.of("send-keys") == []


async def test_buffer_deleted_when_the_paste_fails(tmux_env, argv, stub, monkeypatch):
    """R13 (1): a paste that hangs (killed on timeout) must not leave its buffer in the server."""
    monkeypatch.setenv("CLARVIS_TMUX_TIMEOUT", "0.5")
    t = tmux_env.claude("c")
    stub.hang("paste-buffer")
    with pytest.raises(ClarvisError, match="timed out"):
        await bounded(tmux.deliver_text(t.index, "left behind?"))
    stub.release()
    assert buffers(tmux_env) == []
    assert_all_dead(stub.hung())


async def test_send_keys_literal_entry_never_uses_dash_l(tmux_env, argv, keylog):
    """R13 (1): the old send_keys(..., literal=True) entry is delivery, not `send-keys -l`; a list of keys is
    one guarded invocation per key."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await tmux.send_keys(t.index, "-x ;", literal=True)
    await wait_typed(keylog, "-x ;")
    await tmux.send_keys(t.index, ["Down", "Up"])
    assert argv.of("send-keys") == []
    assert len(argv.guards()) == 2
    await wait_names(keylog, ["char"] * 4 + ["Down", "Up"])


# ---- (8) refusals before any tmux call ----------------------------------------------------------------

BAD = ["a\nb", "a\rb", "a\tb", "\x1b[A", "a\x7fb", "a\x00b", "line one\nline two", ""]


@pytest.mark.parametrize("bad", BAD, ids=repr)
async def test_deliver_text_refuses_control_chars_before_any_tmux_call(tmux_env, argv, bad):
    """R13 (8): text with a newline or control character is refused before any tmux call at all."""
    t = tmux_env.claude("c")
    argv.reset()
    with pytest.raises(ClarvisError):
        await tmux.deliver_text(t.index, bad)
    assert argv.calls == []


@pytest.mark.parametrize("tool", ["send_prompt", "write_draft", "set_manager_mode"])
@pytest.mark.parametrize("bad", BAD[:-1], ids=repr)
async def test_tools_refuse_control_chars_before_touching_the_pane(tmux_env, argv, keylog, audit_lines, mm_home, tool, bad):
    """R13 (8): tools still refuse control characters; nothing is pasted, loaded, pressed or typed."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    call = {"send_prompt": A.send_prompt, "write_draft": A.write_draft, "set_manager_mode": A.set_manager_mode}[tool]
    argv.reset()
    with pytest.raises(ClarvisError):
        await bounded(call(t.index, bad))
    assert not (argv.subs & {"load-buffer", "paste-buffer", "send-keys", "if-shell", "delete-buffer"}), argv.subs
    assert read_keylog(keylog) == []
    assert "refused" in audit_lines()[-1]["result"]


# ---- (3) named keys: one invocation, guard inside -----------------------------------------------------

KEYS = {"Enter": ("Enter", ""), "Escape": ("Escape", ""), "Up": ("Up", ""), "Down": ("Down", ""),
        "Left": ("Left", ""), "Right": ("Right", ""), "Tab": ("Tab", ""), "BTab": ("BTab", ""),
        "C-u": ("C-u", ""), "Space": ("char", " ")}
KEYS.update({str(d): ("char", str(d)) for d in range(1, 10)})


@pytest.mark.parametrize("key", list(KEYS))
@pytest.mark.parametrize("start", ["normal", "copy"])
async def test_named_key_is_one_guarded_invocation(tmux_env, argv, keylog, key, start):
    """R13 (3)+(4): a named key is exactly ONE tmux invocation (after the tab lookup), of the if-shell guard form;
    it reaches the app once, from a normal pane and from copy-mode (which it leaves), with no failing call."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    pid = pane_id_of(tmux_env, t)
    if start == "copy":
        enter_copy_mode(tmux_env, t)
    argv.reset()
    await bounded(tmux.press_key(t.index, key))
    rest = [c for c in argv.calls if c["sub"][0] != "list-windows"]
    assert len(rest) == 1, [c["sub"] for c in rest]
    assert_guard_form(rest[0]["sub"], pid, key)
    want_name, want_text = KEYS[key]
    await wait_names(keylog, [want_name])
    assert read_keylog(keylog)[0]["text"] == want_text
    assert not in_mode(tmux_env, t)
    assert argv.failed() == []


async def test_key_outside_allow_list_is_refused_before_any_tmux_call(tmux_env, argv, keylog):
    """R13 (3): the allow-list is enforced before any tmux call, including the tab lookup."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    argv.reset()
    for bad in ["q", "C-g", "Delete", "", "Enter; kill-server", "Enter Enter", "-X", "F1", None, 5]:
        with pytest.raises(ClarvisError):
            await tmux.press_key(t.index, bad)
    with pytest.raises(ClarvisError):
        await tmux.send_keys(t.index, ["Enter", "q"])
    assert argv.calls == []
    assert read_keylog(keylog) == []


# ---- (4) no separate "check then send" -----------------------------------------------------------------

KEY_TOOLS = {
    "send_prompt": ([], lambda t: A.send_prompt(t, "hello there")),
    "send_slash": ([], lambda t: A.send_slash(t, "/compact", draft=False)),
    "interrupt": (["--busy"], lambda t: A.interrupt(t)),
    "clear_draft": (["--draft", "x"], lambda t: A.clear_draft(t)),
    "answer_permission": (["--permission"], lambda t: A.answer_permission(t, "allow")),
    "choose_option": (["--permission"], lambda t: A.choose_option(t, 2)),
    "set_mode": ([], lambda t: A.set_mode(t, "plan")),
    "menu_next": (["--menu"], lambda t: A.menu_next(t)),
}


@pytest.mark.parametrize("tool", list(KEY_TOOLS))
async def test_no_check_then_send_and_no_send_keys_outside_the_guard(tmux_env, argv, audit_path, tool):
    """R13 (4): in a normal flow no tool issues a bare send-keys or a cancel of its own; every key press is a
    guard invocation, and the call right before it is never a pane_in_mode read (a separate check)."""
    flags, call = KEY_TOOLS[tool]
    t = tmux_env.claude("c", *flags)
    argv.reset()
    await bounded(call(t.index))
    assert argv.of("send-keys") == []
    assert argv.guards(), "the tool pressed no key through the guard"
    for i, c in enumerate(argv.calls):
        if c["sub"][0] == "if-shell":
            assert argv.calls[i - 1]["sub"][0] != "display" or "pane_in_mode" not in " ".join(argv.calls[i - 1]["sub"]), \
                "a pane_mode read directly before a key press is the separate check-then-send"
            assert_guard_form(c["sub"], pane_id_of(tmux_env, t))
    assert argv.failed() == []


# ---- (2) delivery while the pane is in copy-mode, a prompt is open, or the wheel is firing -------------

@pytest.mark.parametrize("n", [509, 3000])
async def test_delivery_in_copy_mode_leaves_the_mode_alone(tmux_env, argv, keylog, n):
    """R13 (2): a pane in copy-mode receives the text exactly; the delivery itself neither cancels nor sends keys."""
    text = rnd(n, 7)
    t = tmux_env.claude("c", "--keylog", str(keylog))
    enter_copy_mode(tmux_env, t)
    argv.reset()
    await bounded(tmux.deliver_text(t.index, text))
    await wait_typed(keylog, text)
    assert in_mode(tmux_env, t), "delivery must not change the pane mode"
    assert not (argv.subs & {"send-keys", "if-shell", "copy-mode"}), argv.subs
    assert buffers(tmux_env) == [] and argv.failed() == []


@pytest.mark.parametrize("prompts", ["one", "stacked-3"])
async def test_delivery_with_a_client_prompt_open(tmux_env, argv, keylog, pty_client, prompts):
    """R13 (2): copy-mode AND a command-prompt open on the attached client (one deliberate, or three stacked by
    stray f keys): the text still arrives exactly and fast; the mode is unchanged."""
    text = rnd(1100, 8)
    t = tmux_env.claude("c", "--keylog", str(keylog))
    enter_copy_mode(tmux_env, t)
    stray = None
    try:
        if prompts == "one":
            tmux_env.tmux("command-prompt", "-b", "-t", pty_client.name, "-p", "test", "display-message %%")
        else:
            stray = subprocess.Popen(["tmux", "-L", tmux_env.socket, "send-keys", "-t", f"{SESSION}:{t.index}", "-l", "fff"],
                                     env=tmux_env.env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            time.sleep(0.5)
            assert stray.poll() is None, "the stray f keys did not leave blocked prompts here"
        time.sleep(0.2)
        argv.reset()
        await bounded(tmux.deliver_text(t.index, text), 20)
        await wait_typed(keylog, text)
        assert in_mode(tmux_env, t)
        assert argv.slowest() < SLOW and not (argv.subs & {"send-keys", "if-shell"})
        assert buffers(tmux_env) == []
    finally:
        if stray:
            stray.kill()
            stray.wait()


async def test_text_delivery_during_wheel_hammer(tmux_env, argv, keylog, pty_client, monkeypatch):
    """R13 (2) regression: a 3000-char multi-chunk delivery while real wheel events hit the client every few ms
    arrives EXACT, no call blocks, nothing was cancelled or pressed, and no prompt stacked."""
    monkeypatch.setenv("CLARVIS_TMUX_TIMEOUT", "3")
    text = rnd(3000, 9)
    t = tmux_env.claude("c", "--keylog", str(keylog))
    argv.reset()
    with pty_client.wheel_hammer() as h:
        await bounded(tmux.deliver_text(t.index, text), 40)
        await wait_typed(keylog, text)
    assert h.count > 100, "the hammer barely fired"
    time.sleep(0.3)
    assert in_mode(tmux_env, t), "sanity: the wheel events did put the pane in copy-mode"
    assert not (argv.subs & {"send-keys", "if-shell", "copy-mode"}), argv.subs
    assert argv.slowest() < SLOW and argv.failed() == []
    assert buffers(tmux_env) == []
    assert pty_client.escapes_needed(t) == 1, "prompts stacked on the client"


async def test_write_draft_3000_chars_during_wheel_hammer(tmux_env, argv, keylog, pty_client, monkeypatch):
    """R13 (2)+(6): the tool path under the hammer: write_draft of 3000 chars verifies, nothing blocks, zero Escapes."""
    monkeypatch.setenv("CLARVIS_TMUX_TIMEOUT", "3")
    text = rnd(3000, 10)
    t = tmux_env.claude("c", "--wrap", "--keylog", str(keylog))
    with pty_client.wheel_hammer():
        r = await bounded(A.write_draft(t.index, text), 40)
    assert r["written"] == text
    await wait_typed(keylog, text)
    assert argv.slowest() < SLOW and argv.failed() == []
    assert pty_client.escapes_needed(t) == 1


async def test_200_enter_and_escape_under_wheel_hammer(tmux_env, argv, keylog, pty_client, monkeypatch):
    """R13 (3) regression: 200 Enter/Escape presses while the wheel fires: none blocks, none fails, each key
    reaches the app exactly once, no prompt is left."""
    monkeypatch.setenv("CLARVIS_TMUX_TIMEOUT", "3")
    t = tmux_env.claude("c", "--keylog", str(keylog))
    seq = ["Enter" if i % 2 == 0 else "Escape" for i in range(200)]
    argv.reset()
    with pty_client.wheel_hammer() as h:
        for key in seq:
            await bounded(tmux.press_key(t.index, key), 10)
    assert h.count > 100
    await wait_names(keylog, seq)
    assert len(argv.guards()) == 200 and argv.of("send-keys") == []
    assert argv.slowest() < SLOW and argv.failed() == []
    assert pty_client.escapes_needed(t) == 1


# ---- (5) timeout recovery -----------------------------------------------------------------------------

def recovery_calls(argv):
    cancels = [i for i, c in enumerate(argv.calls) if c["sub"][0] == "send-keys" and "-X" in c["sub"]]
    cgs = [i for i, c in enumerate(argv.calls) if c["sub"][0] == "send-keys" and "-K" in c["sub"]]
    return cancels, cgs


async def test_timed_out_key_in_copy_mode_cancels_then_c_g_per_client(tmux_env, argv, stub, pty_clients, monkeypatch):
    """R13 (5): the key call hangs (stub), is killed at the timeout; the pane was in copy-mode, so: `-X cancel` once,
    then `send-keys -K -c <client> C-g` once for EACH attached client; the error says timed out and what was done."""
    monkeypatch.setenv("CLARVIS_TMUX_TIMEOUT", "0.5")
    c1, c2 = pty_clients(), pty_clients()
    t = tmux_env.claude("c")
    pid = pane_id_of(tmux_env, t)
    enter_copy_mode(tmux_env, t)
    stub.hang("if-shell")
    argv.reset()
    t0 = time.monotonic()
    with pytest.raises(ClarvisError) as ei:
        await bounded(tmux.press_key(t.index, "Enter"), 20)
    assert time.monotonic() - t0 < 12
    msg = str(ei.value)
    assert "timed out" in msg and "cancel" in msg.lower() and "C-g" in msg, msg
    assert_all_dead(stub.hung())
    cancels, cgs = recovery_calls(argv)
    guard = next(i for i, c in enumerate(argv.calls) if c["sub"][0] == "if-shell")
    assert len(cancels) == 1 and argv.calls[cancels[0]]["sub"] == ["send-keys", "-t", pid, "-X", "cancel"]
    got = sorted(flag(argv.calls[i]["sub"], "-c") for i in cgs)
    assert got == sorted([c1.name, c2.name]), "C-g once per attached client"
    assert all(argv.calls[i]["sub"][-1] == "C-g" for i in cgs)
    assert guard < cancels[0] < min(cgs)
    assert not in_mode(tmux_env, t), "the recovery cancel must have taken the pane out of copy-mode"


async def test_timed_out_key_on_a_normal_pane_sends_no_recovery(tmux_env, argv, stub, pty_client, keylog, monkeypatch):
    """R13 (5): the same hang but the pane was NOT in a mode: no `-X cancel`, no C-g (it would reach the app)."""
    monkeypatch.setenv("CLARVIS_TMUX_TIMEOUT", "0.5")
    t = tmux_env.claude("c", "--keylog", str(keylog))
    stub.hang("if-shell")
    argv.reset()
    with pytest.raises(ClarvisError, match="timed out"):
        await bounded(tmux.press_key(t.index, "Enter"), 20)
    cancels, cgs = recovery_calls(argv)
    assert cancels == [] and cgs == []
    assert_all_dead(stub.hung())
    time.sleep(0.3)
    assert read_keylog(keylog) == []


async def test_timed_out_key_with_no_client_attached_cancels_only(tmux_env, argv, stub, monkeypatch):
    """R13 (5): in a mode but nobody attached: the cancel runs, there is no client to send C-g to."""
    monkeypatch.setenv("CLARVIS_TMUX_TIMEOUT", "0.5")
    t = tmux_env.claude("c")
    enter_copy_mode(tmux_env, t)
    stub.hang("if-shell")
    argv.reset()
    with pytest.raises(ClarvisError, match="timed out"):
        await bounded(tmux.press_key(t.index, "Escape"), 20)
    cancels, cgs = recovery_calls(argv)
    assert len(cancels) == 1 and cgs == []
    assert not in_mode(tmux_env, t)


async def test_tool_timeout_is_audited_with_what_was_done(tmux_env, argv, stub, pty_client, audit_lines, monkeypatch):
    """R13 (5): an acting tool whose key hangs refuses with the timeout and recovery text; the audit line carries it."""
    monkeypatch.setenv("CLARVIS_TMUX_TIMEOUT", "0.5")
    t = tmux_env.claude("c", "--busy")
    enter_copy_mode(tmux_env, t)
    stub.hang("if-shell")
    with pytest.raises(ClarvisError, match="timed out"):
        await bounded(A.interrupt(t.index), 20)
    (line,) = audit_lines()
    assert line["tool"] == "interrupt" and "timed out" in line["result"]["refused"]
    assert "C-g" in line["result"]["refused"]
    assert not tmux.tab_lock((await tmux.resolve_tab(t.index)).window_id).locked()


STORM = """#!/bin/bash
# tmux double for the incident: the guarded key call itself becomes the process that opens eight stacked
# command-prompts on the attached client and blocks (as the old `send-keys -l ffffffff` did). Everything else
# is the real tmux. Killing this process (what the timeout does) drops the queued prompts, not the active one.
args=("$@")
[ "${args[0]}" = "-L" ] && sock="${args[1]}" && args=("${args[@]:2}")
if [ "${args[0]}" = "if-shell" ]; then
  exec "$CLARVIS_REAL_TMUX" -L "$sock" send-keys -t "$CLARVIS_STORM_PANE" -l ffffffff
fi
exec "$CLARVIS_REAL_TMUX" "$@"
"""


async def test_eight_stacked_prompts_end_at_zero_in_bounded_time(tmux_env, argv, keylog, pty_client, tmp_path, monkeypatch):
    """R13 (5): the key call blocks with eight prompts stacked on the real attached client (the incident). The call
    is killed at the timeout, the recovery (`-X cancel`, one C-g per client) runs, and afterwards the client has
    ZERO prompts stacked: one Escape leaves copy-mode. Bounded time, and the error says what was done."""
    import shutil
    import stat
    d = tmp_path / "stormtmux"
    d.mkdir()
    (d / "tmux").write_text(STORM)
    (d / "tmux").chmod((d / "tmux").stat().st_mode | stat.S_IEXEC)
    t = tmux_env.claude("c", "--keylog", str(keylog))
    monkeypatch.setenv("CLARVIS_REAL_TMUX", shutil.which("tmux"))
    monkeypatch.setenv("CLARVIS_STORM_PANE", pane_id_of(tmux_env, t))
    monkeypatch.setenv("PATH", f"{d}:{os.environ['PATH']}")
    monkeypatch.setenv("CLARVIS_TMUX_TIMEOUT", "2")
    enter_copy_mode(tmux_env, t)
    t0 = time.monotonic()
    with pytest.raises(ClarvisError) as ei:
        await bounded(tmux.press_key(t.index, "Enter"), 30)
    assert time.monotonic() - t0 < 15
    msg = str(ei.value)
    assert "timed out" in msg and "cancel" in msg.lower() and "C-g" in msg, msg
    cancels, cgs = recovery_calls(argv)
    assert len([i for i in cancels if argv.calls[i]["sub"][-2:] == ["-X", "cancel"]]) == 1
    assert [flag(argv.calls[i]["sub"], "-c") for i in cgs] == [pty_client.name]
    monkeypatch.setenv("PATH", os.environ["PATH"].split(":", 1)[1])  # the probe below runs on the real tmux
    assert pty_client.escapes_needed(t) == 1, "prompts are still stacked on the client"


# ---- (6) every acting tool uses the new delivery, from a pane in copy-mode ---------------------------------

MENU2 = ["--menu", "--menu-tab", "1"]
# name -> (claude flags, call(tab), allowed non-char keys, typed text, base result subset, text expected on screen)
CASES = {
    "send_prompt": ([], lambda t: A.send_prompt(t, "hello there"), {"Enter"}, "hello there", {"sent": "hello there"}, None),
    "write_draft": ([], lambda t: A.write_draft(t, "park me"), set(), "park me", {"written": "park me"}, "park me"),
    "send_slash": ([], lambda t: A.send_slash(t, "/compact", draft=False), {"Enter"}, "/compact", {"sent": "/compact"}, None),
    "set_caveman_mode": ([], lambda t: A.set_caveman_mode(t, "lite", draft=False), {"Enter"}, "/caveman:caveman lite",
                         {"sent": "/caveman:caveman lite"}, None),
    "set_manager_mode": ([], lambda t: A.set_manager_mode(t, "plan the day", draft=False), {"Enter"}, "/manager-mode plan the day",
                         {"sent": "/manager-mode plan the day"}, None),
    "interrupt": (["--busy"], lambda t: A.interrupt(t), {"Escape"}, "", {"sent": "Escape"}, None),
    "clear_draft": (["--draft", "x"], lambda t: A.clear_draft(t), {"C-u"}, "", {"cleared": True}, None),
    "answer_permission": (["--permission"], lambda t: A.answer_permission(t, "allow"), {"Enter"}, "",
                          {"decision": "allow"}, None),
    "choose_option_permission": (["--permission"], lambda t: A.choose_option(t, 2), set(), "2", {"option": 2}, None),
    "choose_option_free_text": (MENU2, lambda t: A.choose_option(t, text="kiwi menu text"), {"Down"}, "kiwi menu text",
                                {"chosen": "kiwi menu text"}, "kiwi menu text"),
    "menu_next": (["--menu"], lambda t: A.menu_next(t), {"Tab", "Right"}, "", {"moved": "next"}, "Which fruits?"),
    "menu_submit": (MENU2, lambda t: A.menu_submit(t), {"Down", "Enter"}, "", {}, "Review your answers"),
    "set_mode": ([], lambda t: A.set_mode(t, "plan"), {"BTab"}, "", {"status": "set", "mode": "plan"}, None),
}
# Digit keys are named keys too: they land as a typed "char", so the permission choice shows under typed text
# but still goes through the guard (choose_option_permission has no Enter; its one key is the digit).
DIGIT_ONLY = {"choose_option_permission"}
AUDIT_TOOL = {"choose_option_permission": "choose_option", "choose_option_free_text": "choose_option"}


@pytest.mark.parametrize("tool", list(CASES))
async def test_tool_delivers_from_copy_mode(tmux_env, argv, keylog, audit_lines, mm_home, tool):
    """R13 (6): pane in copy-mode at call start. Text lands exactly, each key lands and goes through the guard, no
    call fails ('not in a mode' included), nothing is lost, no bare send-keys. cancelled_mode is reported
    (result and audit) when the guard had a mode to cancel, i.e. a named key was pressed; a text-only tool
    reports nothing and leaves the pane in copy-mode (delivery does not change the mode)."""
    flags, call, allowed, want_text, base, screen = CASES[tool]
    t = tmux_env.claude("c", *flags, "--keylog", str(keylog))
    enter_copy_mode(tmux_env, t)
    argv.reset()
    r = await bounded(call(t.index))
    assert {k: r[k] for k in base} == base
    await wait_typed(keylog, want_text)
    keys = non_char(keylog)
    assert set(keys) <= allowed and (bool(keys) == bool(allowed))
    pressed = len(argv.guards())
    expect_cancel = pressed > 0
    assert pressed == (1 if tool in DIGIT_ONLY else len(keys)), "one guarded invocation per key press"
    assert expect_cancel == bool(allowed or tool in DIGIT_ONLY)
    assert argv.of("send-keys") == [], "no bare send-keys: text is pasted, keys are guarded"
    assert argv.failed() == [], argv.failed()
    assert buffers(tmux_env) == []
    if screen:
        assert screen in tmux_env.text(t)
    (line,) = audit_lines()
    assert line["tool"] == AUDIT_TOOL.get(tool, tool) and "refused" not in str(line["result"])
    if expect_cancel:
        assert r.get("cancelled_mode") == COPY
        assert audit_cancelled(line) == COPY
        assert not in_mode(tmux_env, t)
    else:
        assert "cancelled_mode" not in r and audit_cancelled(line) is None
        assert in_mode(tmux_env, t)


@pytest.mark.parametrize("tool", list(CASES))
async def test_tool_on_a_normal_pane_reports_no_cancel(tmux_env, argv, keylog, audit_lines, mm_home, tool):
    """R13 (6): a normal pane: same landing, no cancelled_mode in the result or the audit line."""
    flags, call, allowed, want_text, base, screen = CASES[tool]
    t = tmux_env.claude("c", *flags, "--keylog", str(keylog))
    r = await bounded(call(t.index))
    assert "cancelled_mode" not in r and {k: r[k] for k in base} == base
    await wait_typed(keylog, want_text)
    assert audit_cancelled(audit_lines()[0]) is None
    assert argv.of("send-keys") == [] and argv.failed() == []


async def test_open_session_types_its_command_into_a_copy_mode_window(open_env, argv, monkeypatch):
    """R13 (6): open_session's typing (the `claude ...` line, then Enter) into a new window the wheel already put
    in copy-mode: delivered whole by paste, Enter guarded, nothing typed with send-keys."""
    monkeypatch.setenv("CLARVIS_SESSION_WAIT", "5")
    argv.copy_on_new_window = True
    r = await bounded(T.open_session("alpha", "wheel"), 30)
    runs = open_env.wait_runs(1)
    assert len(runs) == 1 and "--session-id" in runs[0]["argv"], "the claude command never reached the new shell"
    assert isinstance(r["tab"], int)
    assert argv.of("send-keys") == [] and argv.guards()
    assert buffers(open_env.t) == []


async def test_run_plan_types_all_its_lines_into_a_copy_mode_window(open_env, argv, monkeypatch):
    """R13 (6): run_plan (open_session typing, then /model, /effort and the prompt via send_startup) from a
    window that starts in copy-mode: every line arrives exactly, in order."""
    monkeypatch.setenv("CLARVIS_SESSION_WAIT", "5")
    plan = open_env.proj / "plan.md"
    plan.write_text("---\nstatus: ready\n---\n# Plan\nDo it.\n")
    argv.copy_on_new_window = True
    r = await bounded(T.run_plan("full", str(plan)), 40)
    assert open_env.submitted(timeout=6) == ["/model opus", "/effort high", f"Run the plan at {plan}"]
    assert isinstance(r["tab"], int)
    assert argv.of("send-keys") == [] and argv.failed() == []
    assert buffers(open_env.t) == []


# ---- (7) long text: no [Pasted text] placeholder ----------------------------------------------------------

async def test_fake_claude_collapses_one_big_burst(tmux_env, keylog):
    """Harness proof for (7): the fake's --paste-collapse behaves like the real thing, so one 3000-char
    `send-keys -l` burst becomes a placeholder, which is what chunked delivery must avoid."""
    t = tmux_env.claude("c", "--wrap", "--paste-collapse", "400", "--keylog", str(keylog))
    tmux_env.tmux("send-keys", "-t", f"{SESSION}:{t.index}", "-l", rnd(3000, 11))
    time.sleep(0.5)
    assert "paste" in names(keylog)
    assert "[Pasted text" in tmux_env.text(t)


@pytest.mark.parametrize("tool", ["send_prompt", "write_draft"])
async def test_3000_char_text_makes_no_placeholder_and_verifies(tmux_env, argv, keylog, tool):
    """R13 (7): a 3000-char send_prompt / write_draft never collapses into [Pasted text]; the verify passes."""
    text = rnd(3000, 12)
    t = tmux_env.claude("c", "--wrap", "--paste-collapse", "400", "--keylog", str(keylog))
    r = await bounded(getattr(A, tool)(t.index, text), 40)
    assert r == {"sent": text} or r == {"written": text}
    await wait_typed(keylog, text)
    assert "paste" not in names(keylog)
    assert "[Pasted text" not in tmux_env.text(t)
    assert all(len(c) <= 200 for c in argv.chunks()) and len(argv.chunks()) == 15


async def test_menu_free_text_of_600_chars_is_chunked_and_exact(tmux_env, argv, keylog):
    """R13 (6)+(7): choose_option(text=...) types through the same delivery: 600 chars, three chunks, exact."""
    text = rnd(600, 14).strip() or "x"
    t = tmux_env.claude("m", *MENU2, "--paste-collapse", "400", "--keylog", str(keylog))
    enter_copy_mode(tmux_env, t)
    r = await bounded(A.choose_option(t.index, text=text), 40)
    assert r["chosen"] == text
    await wait_typed(keylog, text)
    assert "paste" not in names(keylog)
    assert argv.of("send-keys") == []
