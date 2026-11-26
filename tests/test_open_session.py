"""DESIGN Open: open_session(project, name, mode?, model?, effort?) and open_window(dir, name).

Interfaces assumed (clarvis_mcp/tools_open.py, async, return dicts with "tab": int window index,
raise ClarvisError on refusal):
  open_session(project, name, mode=None, model=None, effort=None)
  open_window(dir, name)
Env: CLARVIS_PROJECTS_FILE, CLARVIS_CLAUDE_HOME, CLARVIS_SESSION_WAIT (seconds to wait for the registry
file, read at call time), CLARVIS_AUDIT_PATH. Audit line: tool "open_session"/"open_window",
tab = new window index (or None when it never opened), args has project/name (dir/name).
Session registry: $CLARVIS_CLAUDE_HOME/sessions/<pid>.json with sessionId == the --session-id given.
"""
import os
import time
import uuid

import pytest

from open_fixtures import call, blob, open_env  # noqa: F401
from clarvis_mcp import tools_open as T
from clarvis_mcp.errors import ClarvisError


def flag_val(argv, flag):
    return argv[argv.index(flag) + 1] if flag in argv else None


async def test_open_session_shell_window_then_claude_child(open_env):
    """DESIGN open_session 'shell window, then send-keys claude' so /exit leaves the shell (J-14)."""
    t = open_env
    r = await T.open_session("alpha", "work")
    idx = r["tab"]
    t.t.wait_for(idx, "fake claude ready", 5)
    w = t.win(idx)
    assert w["name"] == "work"
    assert open(f"/proc/{w['pid']}/comm").read().strip() in ("sh", "bash")  # pane process is a shell (sh when default-shell is /bin/sh)
    kids, todo = "", [str(w["pid"])]
    while todo:  # descendants: sh may sit above the interactive bash
        out = os.popen(f"ps --ppid {todo.pop()} -o pid=,args=").read().splitlines()
        kids += "\n".join(out) + "\n"
        todo += [ln.split()[0] for ln in out if ln.strip()]
    assert "claude" in kids  # claude is its child, not the pane command itself
    t.t.keys(idx, "C-c")  # fake claude exits like /exit
    time.sleep(0.5)
    assert any(x["index"] == idx for x in t.windows()), "window must survive claude exiting"
    assert t.win(idx)["cmd"] == "bash"


async def test_open_session_argv_and_session_id(open_env):
    """DESIGN open_session: claude gets --session-id <uuid>, run in the project dir."""
    r = await T.open_session("alpha", "w1")
    runs = open_env.wait_runs(1)
    assert len(runs) == 1
    argv = runs[0]["argv"]
    sid = flag_val(argv, "--session-id")
    assert str(uuid.UUID(sid)) == sid
    assert runs[0]["cwd"] == str(open_env.proj)
    assert isinstance(r["tab"], int)


async def test_session_ids_unique(open_env):
    """DESIGN open_session: each session gets its own --session-id."""
    await T.open_session("alpha", "a1")
    open_env.t.tmux("kill-window", "-t", f"main:a1")
    await T.open_session("alpha", "a2")
    runs = open_env.wait_runs(2)
    assert flag_val(runs[0]["argv"], "--session-id") != flag_val(runs[1]["argv"], "--session-id")


async def test_registry_file_matches_session_id(open_env):
    """DESIGN open_session 'registry wait': returns once sessions/<pid>.json carries our session id."""
    r = await T.open_session("alpha", "reg")
    sid = flag_val(open_env.wait_runs(1)[0]["argv"], "--session-id")
    import json
    files = list((open_env.claude_home / "sessions").glob("*.json"))
    assert sid in [json.loads(f.read_text())["sessionId"] for f in files]


@pytest.mark.parametrize("mode,expect", [
    ("plan", ("--permission-mode", "plan")),
    ("accept-edits", ("--permission-mode", "acceptEdits")),
    ("auto", ("--permission-mode", "auto")),
])
async def test_mode_maps_to_permission_mode(open_env, mode, expect):
    """DESIGN open_session mode?: non-bypass modes use --permission-mode <value>."""
    await T.open_session("alpha", "m", mode=mode)
    argv = open_env.wait_runs(1)[0]["argv"]
    assert flag_val(argv, expect[0]) == expect[1]
    assert "--dangerously-skip-permissions" not in argv


async def test_bypass_mode(open_env):
    """DESIGN open_session mode bypass: --dangerously-skip-permissions (or bypassPermissions mode)."""
    await T.open_session("alpha", "b", mode="bypass")
    argv = open_env.wait_runs(1)[0]["argv"]
    assert "--dangerously-skip-permissions" in argv or flag_val(argv, "--permission-mode") == "bypassPermissions"


async def test_default_mode_is_not_bypass(open_env):
    """DESIGN Rules: no silent bypass; no mode given and none in project => no bypass flag."""
    await T.open_session("alpha", "d")
    argv = open_env.wait_runs(1)[0]["argv"]
    assert "--dangerously-skip-permissions" not in argv
    assert flag_val(argv, "--permission-mode") in (None, "default")


async def test_model_and_effort_flags(open_env):
    """DESIGN open_session model?/effort?: passed as --model / --effort."""
    await T.open_session("alpha", "me", model="sonnet", effort="low")
    argv = open_env.wait_runs(1)[0]["argv"]
    assert flag_val(argv, "--model") == "sonnet" and flag_val(argv, "--effort") == "low"


async def test_project_defaults_apply_and_args_override(open_env):
    """DESIGN Projects: per-project defaults (mode/model/effort); call arguments win."""
    await T.open_session("full", "pd")
    argv = open_env.wait_runs(1)[0]["argv"]
    assert flag_val(argv, "--permission-mode") == "plan"
    assert flag_val(argv, "--model") == "opus" and flag_val(argv, "--effort") == "high"
    open_env.t.tmux("kill-window", "-t", "main:pd")
    await T.open_session("full", "pd2", mode="auto", model="haiku", effort="low")
    argv = open_env.wait_runs(2)[1]["argv"]
    assert flag_val(argv, "--permission-mode") == "auto"
    assert flag_val(argv, "--model") == "haiku" and flag_val(argv, "--effort") == "low"


@pytest.mark.parametrize("kw", [{"mode": "bogus"}, {"effort": "bogus"}])
async def test_invalid_mode_or_effort_refused(open_env, kw):
    """DESIGN Rules fail closed: unknown mode/effort refused; no window, no claude."""
    before = len(open_env.windows())
    with pytest.raises(ClarvisError):
        await T.open_session("alpha", "bad", **kw)
    assert len(open_env.windows()) == before and open_env.runs() == []


async def test_unknown_project_and_missing_dir_refused(open_env, tmp_path):
    """DESIGN Projects: unknown alias / nonexistent dir refused, nothing opened."""
    before = len(open_env.windows())
    with pytest.raises(ClarvisError):
        await T.open_session("nosuch", "x")
    with pytest.raises(ClarvisError):
        await T.open_session(str(tmp_path / "ghost"), "x")
    assert len(open_env.windows()) == before


async def test_absolute_path_project_any_dir(open_env, tmp_path):
    """DESIGN Projects: any existing directory works as the project (no allow-list)."""
    d = tmp_path / "anywhere"
    d.mkdir()
    await T.open_session(str(d), "any")
    assert open_env.wait_runs(1)[0]["cwd"] == str(d)


async def test_registry_timeout_is_a_clarvis_error(open_env, monkeypatch):
    """DESIGN open_session 'registry wait': if the session never registers, ClarvisError says so."""
    open_env.set_env("STUB_NO_REGISTRY", "1")
    monkeypatch.setenv("CLARVIS_SESSION_WAIT", "1")
    with pytest.raises(ClarvisError, match="(?i)regist"):
        await T.open_session("alpha", "slow")


async def test_open_session_audited(open_env, audit_lines):
    """DESIGN Rules: 'Audit every acting call: tool, tab, resolved args, result, time'."""
    r = await T.open_session("alpha", "aud", model="sonnet")
    lines = [l for l in audit_lines() if l["tool"] == "open_session"]
    assert len(lines) == 1 and lines[0]["tab"] == r["tab"]
    assert "aud" in blob(lines[0]["args"]) and "time" in lines[0]


async def test_open_session_refusal_audited(open_env, audit_lines):
    """DESIGN Rules: refusals are audited too (as for the other acting tools)."""
    with pytest.raises(ClarvisError):
        await T.open_session("nosuch", "x")
    assert any(l["tool"] == "open_session" and "nosuch" in blob(l["args"]) for l in audit_lines())


# ---- injection ----------------------------------------------------------------------------

async def _quiet(open_env, tmp_path, *markers):
    time.sleep(0.8)  # let any injected shell command run
    for m in markers:
        assert not m.exists(), f"shell injection created {m}"


async def test_name_with_shell_metachars_injects_nothing(open_env, tmp_path):
    """DESIGN tmux 'argv lists only, no shell strings': name='x; touch m' creates no marker."""
    marker = open_env.proj / "m"
    try:
        await T.open_session("alpha", "x; touch m")
    except ClarvisError:
        pass
    await _quiet(open_env, tmp_path, marker, tmp_path / "m")
    for run in open_env.runs():
        assert "touch" not in run["argv"] and "m" not in run["argv"]


async def test_name_with_quotes_and_substitution(open_env, tmp_path):
    """DESIGN tmux 'argv lists only': `$(...)`, backticks and quotes in name are inert."""
    m1, m2 = open_env.proj / "m1", open_env.proj / "m2"
    try:
        await T.open_session("alpha", "a$(touch m1)`touch m2`'\"q")
    except ClarvisError:
        pass
    await _quiet(open_env, tmp_path, m1, m2)


async def test_dir_with_metachars_is_quoted(open_env, tmp_path):
    """DESIGN open_session: a project dir with spaces/quotes/$() is passed verbatim (cwd correct, no injection)."""
    d = tmp_path / "my dir $(touch PWN) 'q' \"x\" ; touch PWN2"
    d.mkdir()
    r = await T.open_session(str(d), "qd")
    run = open_env.wait_runs(1)[0]
    assert run["cwd"] == str(d)
    await _quiet(open_env, tmp_path, d / "PWN", tmp_path / "PWN", d / "PWN2", tmp_path / "PWN2")


@pytest.mark.parametrize("field", ["model", "effort"])
async def test_model_effort_metachars_refused_or_verbatim(open_env, tmp_path, field):
    """DESIGN open_session: metachars in model/effort either refused or passed as ONE argv entry; never executed."""
    evil = "x; touch PWN3 $(touch PWN4)"
    kw = {field: evil}
    ok = True
    try:
        await T.open_session("alpha", "ev", **kw)
    except ClarvisError:
        ok = False
    await _quiet(open_env, tmp_path, open_env.proj / "PWN3", open_env.proj / "PWN4", tmp_path / "PWN3")
    if ok:
        argv = open_env.runs()[0]["argv"]
        assert flag_val(argv, f"--{field}") == evil


# ---- open_window --------------------------------------------------------------------------

async def test_open_window_plain_shell(open_env, tmp_path):
    """DESIGN open_window(dir, name): plain shell in dir, no claude."""
    d = tmp_path / "shelldir"
    d.mkdir()
    r = await T.open_window(str(d), "plain")
    idx = r["tab"]
    w = open_env.win(idx)
    assert w["name"] == "plain" and w["cmd"] == "bash"
    cwd = open_env.t.tmux("display-message", "-p", "-t", f"main:{idx}", "#{pane_current_path}").strip()
    assert cwd == str(d)
    assert open_env.runs() == []


async def test_open_window_refuses_missing_dir_and_audits(open_env, tmp_path, audit_lines):
    """DESIGN open_window: nonexistent dir refused; acting calls audited."""
    with pytest.raises(ClarvisError):
        await T.open_window(str(tmp_path / "ghost"), "g")
    r = await T.open_window(str(tmp_path), "ok")
    assert any(l["tool"] == "open_window" and l["tab"] == r["tab"] for l in audit_lines())


async def test_open_window_name_injection(open_env, tmp_path):
    """DESIGN tmux 'argv lists only': open_window name with metachars creates no marker."""
    try:
        await T.open_window(str(tmp_path), "x; touch OWM")
    except ClarvisError:
        pass
    await _quiet(open_env, tmp_path, tmp_path / "OWM")
