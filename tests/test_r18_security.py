"""Round 18: security posture (DESIGN 'Security posture (phase 2, decided 2026-11-25)').

Every test here opts out of the conftest default CLARVIS_ALLOW_ALL=1 through the `allow_list` fixture, except the
bypass-confirm, limiter and token tests, which are orthogonal to the allow-list and keep the default.

Interfaces assumed:
  config.toml (clarvis_mcp.config.load(), read at call time):
    [allow]   tabs (list of str: exact window names or shell-style globs), dirs (list of str, `~` expanded).
              A bare index entry (an integer, or a string of digits) is a config error: ClarvisError naming `tabs`
              from config.load() and from every tool that reads the config (no key sent).
    [limits]  per_address, global, window_seconds, lockout_seconds, access_token_seconds, refresh_token_days (int).
    [confirm] bypass_tabs (bool).
    Unknown keys inside these tables, and wrong types, raise ClarvisError naming the key.
  CLARVIS_ALLOW_ALL=1: every tab and dir allowed (tests only).
  Allow check: a tab is allowed if its window name matches a `tabs` entry (fnmatch) or its pane cwd as tmux reports
    it is an allowed dir or lies below one (whole path components, both sides resolved). Every tool that takes `tab`
    refuses a tab that is not allowed, before any key, with ClarvisError whose text is exactly
    "tab N (name) is not allowed; add its name or directory to [allow] in config.toml".
  roster(): the list of allowed tabs' rows (row shape unchanged); when any tab is hidden the list ends with one
    element {"hidden": <count>} and nothing else in it; no such element when nothing is hidden.
  open_session / open_window / run_plan: the project dir, the window dir and the plan file, resolved, must be an
    allowed dir or below one; refusal is a ClarvisError whose text contains "[allow]", nothing opened, claude never
    started.
  doctor: a check row with id `allow`: WARN when [allow] is missing or empty, PASS when it holds an entry.
  serve: with CLARVIS_ALLOW_ALL set and no --insecure-local, exits 1 with a message naming CLARVIS_ALLOW_ALL.
  oauth: module-level `now` (default time.time, wall clock, looked up at call time) is the limiter's only clock;
    limiter state lives in <state dir>/limiter.json (0600, replaced by rename, epoch seconds), is honoured by a new
    process, and drops expired entries on load; `limiter` keeps reset() and __len__ (addresses with state).
    consent(): `global` wrong passphrases from any addresses within window_seconds lock the form for everyone for
    lockout_seconds: 429 + integer Retry-After, passphrase not compared (secrets.compare_digest not called).
    Provider._issue reads [limits] at call time: OAuthToken.expires_in == access_token_seconds; stored access and
    refresh `expires_at` are int epoch seconds; load_access_token / load_refresh_token return None once past it;
    any save drops expired refresh tokens from oauth.json. Provider reads time through time.time().
  cli: `unlock` clears all limiter state, prints each cleared address (and the word "global" when a global
    lockout was cleared), exit 0; a running process honours it on its next consent post. `revoke-all` leaves the
    limiter alone.
  confirm: a function named `confirm_action(code: str)` in server._TOOLS. With [confirm] bypass_tabs = true, every
    acting tool (clarvis_mcp.tools_act, takes `tab`) aimed at a tab whose mode line reads bypass returns, when
    called directly or over MCP, {"needs_confirmation": True, "code": "<6 digits>", "summary": "<tool> on tab N:
    <short args>"} and sends no key. The pending call's source is audit.current_source (the MCP session id over
    the wire). confirm_action raises ClarvisError, sending no key, for a wrong, expired (> 120 s; time read through
    time.time() / time.monotonic() at call time), reused or other-source code; otherwise it returns the pending
    call's own result. Audit: the pending call writes a line for its tool holding the code and needs_confirmation;
    confirm_action writes a line holding the code; a refused confirm_action is audited with "refused".
  NOT covered (open question, reported): menu_next and menu_submit on a bypass tab. A question menu replaces the
    input box and the mode line, so there is no state in which those tools are valid and the bypass mode is visible.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import secrets
import shlex
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

import clarvis_mcp.oauth as O
from conftest import TEST_PASSPHRASE, Tab, read_keylog
from open_fixtures import call, open_env  # noqa: F401
from clarvis_mcp import audit, server
from clarvis_mcp import tools_act as A
from clarvis_mcp import tools_open as T
from clarvis_mcp import tools_read as R
from clarvis_mcp.errors import ClarvisError

REPO = Path(__file__).resolve().parent.parent
RUN_CLI = "import sys; from clarvis_mcp.cli import main; sys.exit(main(sys.argv[1:]))"
URL = "https://clarvis.example.test"
MSG = "tab {i} ({n}) is not allowed; add its name or directory to [allow] in config.toml"
DAY = 86400

TOOLFN = {fn.__name__: fn for fn in server._TOOLS}
TAB_TOOLS = [fn.__name__ for fn in server._TOOLS if "tab" in inspect.signature(fn).parameters]
ACTING = [n for n in TAB_TOOLS if TOOLFN[n].__module__ == "clarvis_mcp.tools_act"]
READS = [n for n in TAB_TOOLS if n not in ACTING]
MENU_ONLY = {"menu_next", "menu_submit"}  # mode line hidden while a menu is up: see the module docstring

# tool -> (fake claude flags, keyword args): a state and arguments under which the call is valid.
CALLS = {
    "read_tab": ([], {}), "tab_status": ([], {}), "read_draft": ([], {}), "pending_permission": ([], {}),
    "read_plan": ([], {}), "read_transcript": ([], {}),
    "send_prompt": ([], {"text": "hello there"}),
    "write_draft": ([], {"text": "hello there"}),
    "send_slash": ([], {"command": "/compact"}),
    "interrupt": ([], {}),
    "clear_draft": (["--draft", "seed"], {}),
    "replace_draft": (["--draft", "seed"], {"text": "fresh"}),
    "append_draft": (["--draft", "seed"], {"text": "more"}),
    "submit_draft": (["--draft", "seed"], {"expected_text": "seed"}),
    "answer_permission": (["--permission"], {"decision": "allow"}),
    "choose_option": (["--permission"], {"n": 1}),
    "set_mode": ([], {"target": "plan"}),
    "set_manager_mode": ([], {"text": "docs/spec.md"}),
    "set_caveman_mode": ([], {"level": "ultra"}),
    "menu_next": (["--menu"], {"direction": "next"}),
    "menu_submit": (["--menu", "--menu-tab", "1"], {}),
}


# ---------------------------------------------------------------- helpers and fixtures

@pytest.fixture(autouse=True)
def _no_default_tmux(monkeypatch):
    """Nothing here may reach the default tmux server; tmux_env (instantiated later) overrides this."""
    monkeypatch.setenv("CLARVIS_TMUX_SOCKET", f"clarvis-test-absent-{os.getpid()}")


@pytest.fixture
def skills(claude_home):
    """claude_home plus the manager-mode skill (set_manager_mode refuses without it)."""
    (claude_home / "skills" / "manager-mode").mkdir(parents=True)
    (claude_home / "skills" / "manager-mode" / "SKILL.md").write_text("---\nname: manager-mode\n---\n")
    return claude_home


def claude_at(env, name: str, cwd: Path, *flags: str) -> Tab:
    """A fake claude window whose pane cwd is `cwd` (tmux new-window -c)."""
    cmd = f"PATH={shlex.quote(str(env.binroot))}:$PATH exec claude " + " ".join(map(shlex.quote, flags))
    out = env.tmux("new-window", "-t", f"{env.session}:", "-n", name, "-c", str(cwd), "-P", "-F", "#{window_index}",
                   cmd)
    tab = Tab(int(out.strip()), name)
    env.wait_for(tab, "fake claude ready", 5)
    return tab


def windows(env) -> list[str]:
    return env.tmux("list-windows", "-t", f"{env.session}:", "-F", "#{window_name}").split()


def mkdirs(*paths: Path) -> None:
    for p in paths:
        p.mkdir(parents=True, exist_ok=True)


def write_config(dirs, body: str) -> None:
    (dirs.config / "config.toml").write_text(body)


def config_is_valid() -> None:
    """The refusal under test must come from the allow-list, not from a config the code cannot read."""
    from clarvis_mcp import config
    config.load()


async def refused(coro, tab: Tab) -> None:
    with pytest.raises(ClarvisError) as e:
        await coro
    assert str(e.value) == MSG.format(i=tab.index, n=tab.name)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def cli(capsys, *argv):
    from clarvis_mcp.cli import main
    try:
        rc = main(list(argv))
    except SystemExit as e:
        rc = e.code
    out, err = capsys.readouterr()
    return (0 if rc is None else rc), out, err


def cli_subprocess(*argv, **extra):
    env = dict(os.environ, **extra)
    env.pop("CLARVIS_ALLOW_ALL", None)
    return subprocess.run([sys.executable, "-c", RUN_CLI, *argv], cwd=REPO, env=env, capture_output=True,
                          text=True, timeout=60)


def checks(out: str) -> dict[str, tuple[str, str]]:
    rows = {}
    for line in out.splitlines():
        m = re.match(r"\s*(PASS|WARN|FAIL)\s+([a-z_]+)\b", line)
        if m:
            rows[m.group(2)] = (m.group(1), line)
    return rows


def mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


# ================================================================ allow-list: matching

async def test_exact_name_allows_only_that_name(allow_list, tmux_env, keylog):
    """DESIGN Allow-list: a `tabs` entry matches the window name exactly; no prefix or substring match."""
    allow_list(tabs=["api"])
    api = tmux_env.claude("api", "--keylog", str(keylog))
    near = [tmux_env.claude(n) for n in ("api2", "xapi", "API")]
    assert isinstance(await R.read_tab(api.index), str)
    assert isinstance(await R.read_tab("api"), str)
    await A.send_prompt("api", "allowed hello")
    tmux_env.wait_for(api, "● got: allowed hello")
    for t in near:
        await refused(R.read_tab(t.index), t)
        await refused(R.tab_status(t.name), t)


async def test_glob_allows_matching_names_only(allow_list, tmux_env):
    """DESIGN Allow-list: shell-style globs such as "api-*"."""
    allow_list(tabs=["api-*"])
    ok = [tmux_env.claude(n) for n in ("api-one", "api-two")]
    bad = [tmux_env.claude(n) for n in ("apiary", "web-api-one", "api")]
    for t in ok:
        assert isinstance(await R.tab_status(t.index), dict)
    for t in bad:
        await refused(R.tab_status(t.index), t)


async def test_cwd_inside_allowed_dir_allows(allow_list, tmux_env, tmp_path):
    """DESIGN Allow-list: a tab is allowed when its pane cwd is inside an allowed dir (the dir itself or below)."""
    proj = tmp_path / "proj"
    mkdirs(proj / "sub" / "deeper")
    allow_list(dirs=[proj])
    at_root = claude_at(tmux_env, "w-root", proj)
    below = claude_at(tmux_env, "w-below", proj / "sub" / "deeper")
    for t in (at_root, below):
        assert isinstance(await R.read_draft(t.index), dict)


async def test_sibling_dir_with_shared_prefix_is_not_inside(allow_list, tmux_env, tmp_path):
    """DESIGN Allow-list 'inside an allowed dir': whole path components, not a string prefix."""
    proj, evil, parent = tmp_path / "proj", tmp_path / "proj-evil", tmp_path
    mkdirs(proj, evil / "x")
    allow_list(dirs=[proj])
    for t in (claude_at(tmux_env, "w-evil", evil), claude_at(tmux_env, "w-evil-x", evil / "x"),
              claude_at(tmux_env, "w-parent", parent)):
        await refused(R.read_draft(t.index), t)


async def test_symlink_into_outside_dir_does_not_escape(allow_list, tmux_env, tmp_path):
    """DESIGN Allow-list: a symlink inside an allowed dir that points outside it does not make the target allowed."""
    proj, outside = tmp_path / "proj", tmp_path / "outside"
    mkdirs(proj, outside)
    (proj / "link").symlink_to(outside, target_is_directory=True)
    allow_list(dirs=[proj])
    t = claude_at(tmux_env, "w-link", proj / "link")
    await refused(R.read_tab(t.index), t)


async def test_tilde_in_dirs_is_expanded(allow_list, tmux_env, tmp_path, monkeypatch):
    """DESIGN Allow-list: `dirs` entries have `~` expanded."""
    home = tmp_path / "home"
    mkdirs(home / "work" / "x")
    monkeypatch.setenv("HOME", str(home))
    allow_list(dirs=["~/work"])
    t = claude_at(tmux_env, "w-home", home / "work" / "x")
    assert isinstance(await R.tab_status(t.index), dict)


@pytest.mark.parametrize("tabs", [["3"], [3], ["api", "0"]], ids=["digit-string", "integer", "mixed"])
async def test_bare_index_entry_is_a_config_error(allow_list, tmux_env, keylog, tabs):
    """DESIGN Allow-list: never bare indexes (they shift): an index entry is refused as a config error, and no
    tool acts while the config is invalid."""
    allow_list(tabs=tabs)
    from clarvis_mcp import config
    with pytest.raises(ClarvisError, match="tabs"):
        config.load()
    t = tmux_env.claude("api", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.send_prompt(t.index, "should not arrive")
    time.sleep(0.3)
    assert read_keylog(keylog) == []
    with pytest.raises(ClarvisError):
        await R.read_tab(t.index)


# ================================================================ allow-list: refuse until configured

@pytest.mark.parametrize("config", ["missing", "empty-lists"])
@pytest.mark.parametrize("tool", TAB_TOOLS)
async def test_no_allow_list_refuses_every_tab_tool(allow_list, tmux_env, skills, keylog, tool, config):
    """DESIGN Allow-list 'refuse until configured': with [allow] missing or empty every tab tool (read and act)
    refuses with the exact message and sends no key."""
    assert tool in CALLS, f"new tab tool {tool}: add a valid call for it to CALLS"
    if config == "empty-lists":
        allow_list(tabs=[], dirs=[])
    flags, kwargs = CALLS[tool]
    t = tmux_env.claude("blocked", *flags, "--keylog", str(keylog))
    await refused(call(TOOLFN[tool], t.index, **kwargs), t)
    time.sleep(0.3)
    assert read_keylog(keylog) == []


async def test_empty_allow_table_refuses(allow_list, tmux_env, keylog):
    """DESIGN Allow-list: an empty [allow] table allows nothing."""
    allow_list(extra="[allow]\n")
    t = tmux_env.claude("blocked", "--keylog", str(keylog))
    await refused(A.send_prompt(t.name, "nope"), t)
    await refused(R.read_tab(t.name), t)
    time.sleep(0.3)
    assert read_keylog(keylog) == []


# ================================================================ allow-list: roster

async def test_roster_lists_only_allowed_tabs_plus_hidden_count(allow_list, tmux_env, tmp_path):
    """DESIGN Allow-list: roster lists only allowed tabs plus a count of hidden ones; hidden names never leak."""
    proj, outside = tmp_path / "proj", tmp_path / "outside"
    mkdirs(proj, outside)
    allow_list(tabs=["api"], dirs=[proj])
    tmux_env.claude("api")
    claude_at(tmux_env, "web", proj)
    claude_at(tmux_env, "secretwin", outside)
    tmux_env.shell("plainshell")
    total = len(windows(tmux_env))
    r = await R.roster()
    assert isinstance(r, list) and r[-1] == {"hidden": total - 2}, r
    assert sorted(row["name"] for row in r[:-1]) == ["api", "web"]
    blob = json.dumps(r)
    assert "secretwin" not in blob and "plainshell" not in blob and str(outside) not in blob


async def test_roster_without_allow_list_hides_everything(allow_list, tmux_env):
    """DESIGN Allow-list: empty or missing [allow] allows nothing; roster only counts the hidden tabs."""
    tmux_env.claude("api")
    tmux_env.shell("plainshell")
    assert await R.roster() == [{"hidden": len(windows(tmux_env))}]


async def test_roster_has_no_hidden_element_when_nothing_hidden(allow_list, tmux_env):
    """Interface: the {"hidden": n} element appears only when n > 0."""
    allow_list(tabs=["*"])
    tmux_env.claude("api")
    r = await R.roster()
    assert all("hidden" not in row for row in r), r
    assert sorted(row["name"] for row in r) == sorted(windows(tmux_env))


# ================================================================ allow-list: open tools

async def test_open_session_inside_allowed_dir_works(allow_list, open_env):
    """DESIGN Allow-list: open_session works when the project dir is inside an allowed dir."""
    allow_list(dirs=[open_env.proj])
    r = await T.open_session("alpha", "inside")
    assert isinstance(r["tab"], int)
    assert len(open_env.wait_runs(1)) == 1


@pytest.mark.parametrize("case", ["no-allow", "other-dir", "string-prefix", "sibling-abs", "symlink-abs"])
async def test_open_session_outside_allowed_dirs_refused(allow_list, open_env, tmp_path, case):
    """DESIGN Allow-list: open_session requires the project dir inside an allowed dir (components, resolved)."""
    other, evil, outside = tmp_path / "other", tmp_path / "proj-evil", tmp_path / "outside"
    mkdirs(other, evil, outside)
    (open_env.proj / "link").symlink_to(outside, target_is_directory=True)
    project = {"sibling-abs": str(evil), "symlink-abs": str(open_env.proj / "link")}.get(case, "alpha")
    allowed = {"no-allow": None, "other-dir": [other], "string-prefix": [tmp_path / "pro"]}.get(case, [open_env.proj])
    if allowed is not None:
        allow_list(dirs=allowed)
    config_is_valid()
    before = len(open_env.windows())
    with pytest.raises(ClarvisError, match=r"\[allow\]"):
        await T.open_session(project, "outside")
    assert len(open_env.windows()) == before and open_env.runs() == []


async def test_open_window_inside_allowed_dir_works(allow_list, open_env):
    """DESIGN Allow-list: open_window works for a dir inside an allowed dir."""
    mkdirs(open_env.proj / "sub")
    allow_list(dirs=[open_env.proj])
    r = await T.open_window(str(open_env.proj / "sub"), "w-in")
    assert isinstance(r["tab"], int)


@pytest.mark.parametrize("case", ["no-allow", "outside", "sibling", "symlink"])
async def test_open_window_outside_allowed_dirs_refused(allow_list, open_env, tmp_path, case):
    """DESIGN Allow-list: open_window requires its dir inside an allowed dir; a symlink out does not escape."""
    outside, evil = tmp_path / "outside", tmp_path / "proj-evil"
    mkdirs(outside, evil)
    (open_env.proj / "link").symlink_to(outside, target_is_directory=True)
    if case != "no-allow":
        allow_list(dirs=[open_env.proj])
    target = {"no-allow": open_env.proj, "outside": outside, "sibling": evil, "symlink": open_env.proj / "link"}[case]
    config_is_valid()
    before = len(open_env.windows())
    with pytest.raises(ClarvisError, match=r"\[allow\]"):
        await T.open_window(str(target), "w-out")
    assert len(open_env.windows()) == before


async def test_run_plan_inside_allowed_dir_works(allow_list, open_env):
    """DESIGN Allow-list: run_plan works when the project dir and the plan file are inside allowed dirs."""
    plan = open_env.proj / "plan.md"
    plan.write_text("# Plan\nDo it.\n")
    allow_list(dirs=[open_env.proj])
    await T.run_plan("alpha", str(plan))
    assert open_env.submitted(timeout=5) == [f"Run the plan at {plan}"]


@pytest.mark.parametrize("case", ["plan-outside", "project-outside", "plan-symlink-out", "no-allow"])
async def test_run_plan_outside_allowed_dirs_refused(allow_list, open_env, tmp_path, case):
    """DESIGN Allow-list: run_plan requires the project dir AND the plan file inside allowed dirs."""
    elsewhere = tmp_path / "elsewhere"
    mkdirs(elsewhere)
    outside_plan = elsewhere / "plan.md"
    outside_plan.write_text("# Plan\n")
    inside_plan = open_env.proj / "plan.md"
    inside_plan.write_text("# Plan\n")
    (open_env.proj / "plan-link.md").symlink_to(outside_plan)
    plan, allowed = {
        "plan-outside": (outside_plan, [open_env.proj]),
        "project-outside": (outside_plan, [elsewhere]),
        "plan-symlink-out": (open_env.proj / "plan-link.md", [open_env.proj]),
        "no-allow": (inside_plan, None),
    }[case]
    if allowed is not None:
        allow_list(dirs=allowed)
    config_is_valid()
    before = len(open_env.windows())
    with pytest.raises(ClarvisError, match=r"\[allow\]"):
        await T.run_plan("alpha", str(plan))
    assert len(open_env.windows()) == before and open_env.runs() == []


# ================================================================ allow-list: doctor and serve

@pytest.mark.parametrize("case,status", [("missing", "WARN"), ("empty", "WARN"), ("tabs", "PASS"), ("dirs", "PASS")])
def test_doctor_warns_on_empty_allow_list(allow_list, capsys, monkeypatch, tmp_path, case, status):
    """DESIGN Allow-list: doctor WARNs when the allow-list is empty (row id `allow`)."""
    monkeypatch.setenv("CLARVIS_PORT", str(free_port()))
    if case == "empty":
        allow_list(tabs=[], dirs=[])
    elif case == "tabs":
        allow_list(tabs=["api"])
    elif case == "dirs":
        allow_list(dirs=[tmp_path])
    rc, out, err = cli(capsys, "doctor", "--offline")
    rows = checks(out)
    assert rows.get("allow", ("MISSING",))[0] == status, out + err


def test_serve_refuses_allow_all_without_insecure_local(clarvis_dirs):
    """DESIGN Allow-list: CLARVIS_ALLOW_ALL=1 exists only for tests and is refused by serve unless --insecure-local."""
    write_config(clarvis_dirs, f'public_url = "{URL}"\n\n[allow]\ntabs = ["api"]\n')
    env = dict(os.environ, CLARVIS_ALLOW_ALL="1", CLARVIS_PORT=str(free_port()))
    try:
        r = subprocess.run([sys.executable, "-c", RUN_CLI, "serve"], cwd=REPO, env=env, capture_output=True,
                           text=True, timeout=20)
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"serve did not refuse CLARVIS_ALLOW_ALL within 20 s (it is serving): {e.output!r}")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "CLARVIS_ALLOW_ALL" in r.stdout + r.stderr


def test_serve_accepts_allow_all_with_insecure_local(clarvis_dirs):
    """DESIGN Allow-list: with --insecure-local (loopback) serve runs under CLARVIS_ALLOW_ALL=1."""
    port = free_port()
    env = dict(os.environ, CLARVIS_ALLOW_ALL="1", CLARVIS_PORT=str(port))
    p = subprocess.Popen([sys.executable, "-c", RUN_CLI, "serve", "--insecure-local"], cwd=REPO, env=env,
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:
        end = time.time() + 30
        while True:
            if p.poll() is not None:
                pytest.fail(f"serve exited {p.returncode}: {p.stdout.read()}")
            try:
                r = httpx.get(f"http://127.0.0.1:{port}/.well-known/oauth-authorization-server", timeout=2)
                break
            except httpx.TransportError:
                if time.time() > end:
                    pytest.fail("serve never answered")
                time.sleep(0.2)
        assert r.status_code == 200
    finally:
        p.terminate()
        try:
            p.wait(10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(10)


# ================================================================ config: the three new tables

def test_full_security_config_loads(clarvis_dirs, tmp_path):
    """DESIGN Security posture: [allow], [limits] and [confirm] with every documented key are valid config."""
    write_config(clarvis_dirs, (
        '[allow]\ntabs = ["api", "web-*"]\n'
        f'dirs = ["~/proj", {json.dumps(str(tmp_path))}]\n\n'
        "[limits]\nper_address = 5\nglobal = 20\nwindow_seconds = 900\nlockout_seconds = 900\n"
        "access_token_seconds = 900\nrefresh_token_days = 30\n\n"
        "[confirm]\nbypass_tabs = false\n"))
    from clarvis_mcp import config
    config.load()


@pytest.mark.parametrize("body,key", [
    ('[allow]\ntabs = ["api"]\ndirz = []\n', "dirz"),
    ("[limits]\nper_adress = 3\n", "per_adress"),
    ("[limits]\nwindw_seconds = 3\n", "windw_seconds"),
    ("[limits]\nrefresh_days = 3\n", "refresh_days"),
    ("[confirm]\nbypas_tabs = true\n", "bypas_tabs"),
])
def test_unknown_key_in_security_tables_refused(clarvis_dirs, body, key):
    """DESIGN Security posture: unknown keys inside [allow], [limits], [confirm] are refused like the rest."""
    write_config(clarvis_dirs, body)
    from clarvis_mcp import config
    with pytest.raises(ClarvisError, match=key):
        config.load()


@pytest.mark.parametrize("body,key", [
    ('[allow]\ntabs = "api"\n', "tabs"),
    ("[allow]\ndirs = 5\n", "dirs"),
    ('[limits]\nper_address = "5"\n', "per_address"),
    ("[limits]\nglobal = true\n", "global"),
    ('[confirm]\nbypass_tabs = "yes"\n', "bypass_tabs"),
])
def test_wrong_type_in_security_tables_refused(clarvis_dirs, body, key):
    """DESIGN Config file: wrong types are refused naming the key (phase 1 rule, applied to the new tables)."""
    write_config(clarvis_dirs, body)
    from clarvis_mcp import config
    with pytest.raises(ClarvisError, match=key):
        config.load()


# ================================================================ sign-in limits: helpers

def pending_id() -> str:
    cid = secrets.token_urlsafe(16)
    O.provider.pending[cid] = {
        "client_id": "c1", "t": time.time(),
        "params": {"scopes": [], "code_challenge": "x", "redirect_uri": "http://localhost/cb",
                   "redirect_uri_provided_explicitly": True, "state": "s", "resource": None},
    }
    return cid


def post(addr: str, pw: str, cid: str | None = None):
    app = Starlette(routes=[Route("/consent", O.consent, methods=["GET", "POST"])])
    c = TestClient(app, client=(addr, 5000), follow_redirects=False)
    return c.post("/consent", data={"id": cid or pending_id(), "pw": pw})


def fail(addr: str, n: int = 1) -> None:
    for _ in range(n):
        r = post(addr, "wrong-guess")
        assert r.status_code == 401, (addr, r.status_code)


def addrs(n: int, base: str = "198.51.100") -> list[str]:
    return [f"{base}.{i + 1}" for i in range(n)]


@pytest.fixture
def clock(monkeypatch):
    """The limiter's clock (oauth.now), starting at the real wall clock."""
    O.limiter.reset()
    t = [time.time()]
    monkeypatch.setattr(O, "now", lambda: t[0])
    yield t
    O.limiter.reset()


@pytest.fixture
def spy_compare(monkeypatch):
    calls = []
    real = secrets.compare_digest
    monkeypatch.setattr(secrets, "compare_digest", lambda a, b: calls.append(1) or real(a, b))
    return calls


_CONSENT_SCRIPT = r"""
import json, secrets, sys, time
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient
import clarvis_mcp.oauth as O
out = []
for addr, pw in json.loads(sys.argv[1]):
    cid = secrets.token_urlsafe(16)
    O.provider.pending[cid] = {"client_id": "c1", "t": time.time(), "params": {
        "scopes": [], "code_challenge": "x", "redirect_uri": "http://localhost/cb",
        "redirect_uri_provided_explicitly": True, "state": "s", "resource": None}}
    app = Starlette(routes=[Route("/consent", O.consent, methods=["GET", "POST"])])
    r = TestClient(app, client=(addr, 5000), follow_redirects=False).post("/consent", data={"id": cid, "pw": pw})
    out.append({"status": r.status_code, "retry_after": r.headers.get("Retry-After"), "tracked": len(O.limiter)})
print(json.dumps(out))
"""


def new_process_posts(*posts: tuple[str, str]) -> list[dict]:
    """Consent posts from a brand-new Python process (a restarted server) on the same state dir."""
    r = subprocess.run([sys.executable, "-c", _CONSENT_SCRIPT, json.dumps(posts)], cwd=REPO, env=dict(os.environ),
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout.strip().splitlines()[-1])


def limiter_file(dirs) -> Path:
    return dirs.state / "limiter.json"


def epoch_numbers(obj) -> list[float]:
    """Every number in a JSON value that looks like an epoch timestamp (after 2001)."""
    if isinstance(obj, bool):
        return []
    if isinstance(obj, (int, float)):
        return [obj] if obj > 1e9 else []
    if isinstance(obj, dict):
        return [x for v in obj.values() for x in epoch_numbers(v)]
    if isinstance(obj, list):
        return [x for v in obj for x in epoch_numbers(v)]
    return []


# ================================================================ sign-in limits: global lockout

@pytest.mark.parametrize("spread", [(20, 1), (5, 4), (10, 2)], ids=["20x1", "5x4", "10x2"])
def test_global_lockout_from_any_mix_of_addresses(clock, spy_compare, spread):
    """DESIGN Sign-in limits: `global` (20) wrong passphrases from any mix of addresses within the window lock the
    consent form for everyone: 429 + Retry-After, the passphrase is not checked, no code is issued."""
    n_addr, each = spread
    for a in addrs(n_addr):
        fail(a, each)
    codes = len(O.provider.codes)
    spy_compare.clear()
    cid = pending_id()
    r = post("203.0.113.99", TEST_PASSPHRASE, cid)
    assert r.status_code == 429
    ra = r.headers["Retry-After"]
    assert ra.isdigit() and 1 <= int(ra) <= 900
    assert spy_compare == []
    assert cid in O.provider.pending and len(O.provider.codes) == codes
    clock[0] += 400
    r = post("203.0.113.98", TEST_PASSPHRASE)
    assert r.status_code == 429 and abs(int(r.headers["Retry-After"]) - 500) <= 1
    clock[0] += 501
    assert post("203.0.113.97", TEST_PASSPHRASE).status_code == 302


def test_global_count_only_within_window(clock):
    """DESIGN Sign-in limits: only failures within window_seconds count toward the global limit."""
    for a in addrs(19):
        fail(a)
    clock[0] += 901
    for a in addrs(19, "192.0.2"):  # 401 each: the 19 old ones have left the window
        fail(a)
    fail("203.0.113.50")  # the 20th recent failure
    assert post("203.0.113.51", TEST_PASSPHRASE).status_code == 429


def test_per_address_lockout_still_independent(clock):
    """DESIGN Sign-in limits 'per-address behaviour as today': 5 from one address lock it, not the others."""
    fail("1.2.3.4", 5)
    assert post("1.2.3.4", TEST_PASSPHRASE).status_code == 429
    assert post("5.6.7.8", TEST_PASSPHRASE).status_code == 302


# ================================================================ sign-in limits: persistence

def test_limiter_file_is_0600_atomic_and_wall_clock(clarvis_dirs):
    """DESIGN Sign-in limits: <state>/limiter.json, 0600, atomic writes, stored as wall-clock epoch seconds."""
    O.limiter.reset()
    try:
        t0 = time.time()
        fail("1.2.3.4")
        t1 = time.time()
        f = limiter_file(clarvis_dirs)
        assert f.is_file() and mode(f) == 0o600
        stamps = epoch_numbers(json.loads(f.read_text()))
        assert stamps, f"no epoch-seconds timestamp in {f.read_text()!r}"
        assert all(t0 - 5 <= s <= t1 + 5 for s in stamps), (t0, stamps, t1)
        ino = f.stat().st_ino
        fail("1.2.3.4")
        assert f.stat().st_ino != ino  # replaced by rename, not rewritten in place
        assert mode(f) == 0o600
        leftovers = [p.name for p in clarvis_dirs.state.iterdir() if p.name.startswith(".") or p.suffix == ".tmp"]
        assert leftovers == []
        assert "wrong-guess" not in f.read_text()
    finally:
        O.limiter.reset()


def test_per_address_lockout_survives_restart(clock, clarvis_dirs):
    """DESIGN Sign-in limits: limiter state survives restarts (a new process on the same state dir)."""
    fail("1.2.3.4", 5)
    locked, other = new_process_posts(("1.2.3.4", TEST_PASSPHRASE), ("5.6.7.8", TEST_PASSPHRASE))
    assert locked["status"] == 429 and locked["retry_after"].isdigit() and 1 <= int(locked["retry_after"]) <= 900
    assert other["status"] == 302


def test_global_lockout_survives_restart(clock, clarvis_dirs):
    """DESIGN Sign-in limits: a global lockout survives restarts too."""
    for a in addrs(20):
        fail(a)
    (r,) = new_process_posts(("203.0.113.99", TEST_PASSPHRASE))
    assert r["status"] == 429 and int(r["retry_after"]) >= 1


def test_failures_survive_restart_and_keep_counting(clock, clarvis_dirs):
    """DESIGN Sign-in limits: failures (not only lockouts) persist: 4 here + 1 after a restart lock the address."""
    fail("1.2.3.4", 4)
    first, second = new_process_posts(("1.2.3.4", "wrong-guess"), ("1.2.3.4", TEST_PASSPHRASE))
    assert first["status"] == 401 and second["status"] == 429


def test_expired_entries_dropped_on_load(clock, clarvis_dirs):
    """DESIGN Sign-in limits: expired entries are dropped on load."""
    clock[0] = time.time() - 3000  # long past window (900) and lockout (900)
    fail("1.2.3.4", 5)
    fail("9.9.9.9", 3)
    wrong, ok = new_process_posts(("7.7.7.7", "wrong-guess"), ("1.2.3.4", TEST_PASSPHRASE))
    assert wrong["status"] == 401 and wrong["tracked"] == 1
    assert ok["status"] == 302
    text = limiter_file(clarvis_dirs).read_text()
    assert "1.2.3.4" not in text and "9.9.9.9" not in text and "7.7.7.7" in text


# ================================================================ sign-in limits: unlock, revoke-all

@pytest.mark.parametrize("kind", ["address", "global"])
def test_unlock_clears_and_prints(clock, clarvis_dirs, kind):
    """DESIGN Sign-in limits: `clarvis-mcp unlock` resets the limiter and prints what it cleared; the running
    server honours it on the next post."""
    if kind == "address":
        fail("1.2.3.4", 5)
        assert post("1.2.3.4", TEST_PASSPHRASE).status_code == 429
    else:
        for a in addrs(20):
            fail(a)
        assert post("203.0.113.99", TEST_PASSPHRASE).status_code == 429
    r = cli_subprocess("unlock")
    assert r.returncode == 0, r.stdout + r.stderr
    if kind == "address":
        assert "1.2.3.4" in r.stdout
        assert post("1.2.3.4", TEST_PASSPHRASE).status_code == 302
    else:
        assert "global" in r.stdout.lower()
        assert post("203.0.113.99", TEST_PASSPHRASE).status_code == 302


def test_revoke_all_does_not_reset_limiter(clock, clarvis_dirs):
    """DESIGN Sign-in limits: revoke-all does not reset the limiter."""
    fail("1.2.3.4", 5)
    r = cli_subprocess("revoke-all")
    assert r.returncode == 0, r.stdout + r.stderr
    assert post("1.2.3.4", TEST_PASSPHRASE).status_code == 429
    assert "1.2.3.4" in limiter_file(clarvis_dirs).read_text()


# ================================================================ sign-in limits: [limits] values honoured

def test_limits_per_address_and_lockout_seconds(clock, clarvis_dirs):
    """DESIGN [limits] per_address and lockout_seconds: 2 failures lock the address for 30 s (not window_seconds)."""
    write_config(clarvis_dirs, "[limits]\nper_address = 2\nwindow_seconds = 60\nlockout_seconds = 30\n")
    fail("1.2.3.4", 2)
    r = post("1.2.3.4", TEST_PASSPHRASE)
    assert r.status_code == 429 and 1 <= int(r.headers["Retry-After"]) <= 30
    assert post("5.6.7.8", TEST_PASSPHRASE).status_code == 302
    clock[0] += 31
    assert post("1.2.3.4", TEST_PASSPHRASE).status_code == 302


def test_limits_window_seconds(clock, clarvis_dirs):
    """DESIGN [limits] window_seconds: failures older than the window do not count."""
    write_config(clarvis_dirs, "[limits]\nper_address = 2\nwindow_seconds = 60\n")
    fail("1.2.3.4")
    clock[0] += 61
    fail("1.2.3.4")
    assert post("1.2.3.4", TEST_PASSPHRASE).status_code == 302
    fail("1.2.3.4", 2)
    assert post("1.2.3.4", TEST_PASSPHRASE).status_code == 429


def test_limits_global_override(clock, clarvis_dirs, spy_compare):
    """DESIGN [limits] global: 3 failures from 3 addresses lock everyone for lockout_seconds."""
    write_config(clarvis_dirs, "[limits]\nglobal = 3\nlockout_seconds = 30\n")
    for a in addrs(3):
        fail(a)
    spy_compare.clear()
    r = post("203.0.113.99", TEST_PASSPHRASE)
    assert r.status_code == 429 and 1 <= int(r.headers["Retry-After"]) <= 30
    assert spy_compare == []
    clock[0] += 31
    assert post("203.0.113.99", TEST_PASSPHRASE).status_code == 302


def test_default_limits_lock_after_five_and_twenty(clock):
    """DESIGN [limits] defaults: per_address 5, global 20 (4 per address over 5 addresses = 20 locks globally,
    while 4 per address over 4 addresses = 16 does not)."""
    for a in addrs(4):
        fail(a, 4)
    assert post("203.0.113.99", TEST_PASSPHRASE).status_code == 302
    O.limiter.reset()
    for a in addrs(5, "192.0.2"):
        fail(a, 4)
    assert post("203.0.113.99", TEST_PASSPHRASE).status_code == 429


# ================================================================ shorter tokens

@pytest.fixture
def skew(monkeypatch):
    """Shift time.time() and time.monotonic() forward by off[0] seconds (read at call time)."""
    off = [0.0]
    rt, rm = time.time, time.monotonic
    monkeypatch.setattr(time, "time", lambda: rt() + off[0])
    monkeypatch.setattr(time, "monotonic", lambda: rm() + off[0])
    return off


CLIENT = SimpleNamespace(client_id="c0")


async def test_access_token_default_900_seconds(clarvis_dirs, skew):
    """DESIGN Shorter tokens: access_token_seconds defaults to 900; an expired access token is refused."""
    p = O.Provider()
    tok = p._issue("c0", [], None)
    assert tok.expires_in == 900
    assert abs(p.access[tok.access_token]["expires_at"] - (time.time() + 900)) <= 5
    skew[0] = 880
    assert await p.load_access_token(tok.access_token) is not None
    skew[0] = 905
    assert await p.load_access_token(tok.access_token) is None


async def test_access_token_seconds_honoured(clarvis_dirs, skew):
    """DESIGN [limits] access_token_seconds."""
    write_config(clarvis_dirs, "[limits]\naccess_token_seconds = 120\n")
    p = O.Provider()
    tok = p._issue("c0", [], None)
    assert tok.expires_in == 120
    skew[0] = 100
    assert await p.load_access_token(tok.access_token) is not None
    skew[0] = 125
    assert await p.load_access_token(tok.access_token) is None


async def test_refresh_token_default_30_days(clarvis_dirs, skew):
    """DESIGN Shorter tokens: refresh_token_days defaults to 30; an expired refresh token is refused."""
    p = O.Provider()
    tok = p._issue("c0", [], None)
    exp = p.refresh[tok.refresh_token]["expires_at"]
    assert isinstance(exp, int) and abs(exp - (time.time() + 30 * DAY)) <= 5
    skew[0] = 29 * DAY
    assert await p.load_refresh_token(CLIENT, tok.refresh_token) is not None
    skew[0] = 31 * DAY
    assert await p.load_refresh_token(CLIENT, tok.refresh_token) is None


async def test_refresh_token_days_honoured(clarvis_dirs, skew):
    """DESIGN [limits] refresh_token_days."""
    write_config(clarvis_dirs, "[limits]\nrefresh_token_days = 2\n")
    p = O.Provider()
    tok = p._issue("c0", [], None)
    skew[0] = 1 * DAY
    assert await p.load_refresh_token(CLIENT, tok.refresh_token) is not None
    skew[0] = 3 * DAY
    assert await p.load_refresh_token(CLIENT, tok.refresh_token) is None


async def test_expired_refresh_tokens_swept_on_save(clarvis_dirs, skew):
    """DESIGN Shorter tokens: expired refresh tokens are swept on save."""
    p = O.Provider()
    old = p._issue("c0", [], None)
    skew[0] = 31 * DAY
    new = p._issue("c0", [], None)  # a save
    saved = json.loads((clarvis_dirs.state / "oauth.json").read_text())["refresh"]
    assert new.refresh_token in saved and old.refresh_token not in saved


# ================================================================ bypass confirm: direct calls

@pytest.fixture
def confirm_on(clarvis_dirs):
    write_config(clarvis_dirs, "[confirm]\nbypass_tabs = true\n")


def confirm_action():
    fn = TOOLFN.get("confirm_action")
    assert fn is not None, "confirm_action is not in server._TOOLS"
    return fn


def other_code(code: str) -> str:
    return f"{(int(code) + 1) % 1_000_000:06d}"


def bypass(env, name: str, log: Path, *flags: str) -> Tab:
    return env.claude(name, "--mode", "bypass", *flags, "--keylog", str(log))


def assert_pending(r, tool: str, tab: Tab) -> str:
    assert isinstance(r, dict) and r.get("needs_confirmation") is True, r
    assert isinstance(r["code"], str) and re.fullmatch(r"\d{6}", r["code"]), r
    assert r["summary"].startswith(f"{tool} on tab {tab.index}"), r
    return r["code"]


@pytest.mark.parametrize("cfg", ["absent", "false"])
@pytest.mark.parametrize("tool,kwargs,want", [
    ("send_prompt", {"text": "plain act"}, {"sent": "plain act"}),
    ("write_draft", {"text": "plain draft"}, {"written": "plain draft"}),
    ("set_mode", {"target": "auto"}, {"status": "set", "mode": "auto", "steps": 1}),
])
async def test_bypass_confirm_off_by_default(clarvis_dirs, tmux_env, keylog, tool, kwargs, want, cfg):
    """DESIGN Bypass confirm 'off by default': acting on a bypass tab acts normally."""
    if cfg == "false":
        write_config(clarvis_dirs, "[confirm]\nbypass_tabs = false\n")
    t = bypass(tmux_env, "byp", keylog)
    assert await call(TOOLFN[tool], t.index, **kwargs) == want
    assert read_keylog(keylog) != []


@pytest.mark.parametrize("tool", [n for n in ACTING if n not in MENU_ONLY])
async def test_bypass_tab_acting_tool_needs_confirmation(confirm_on, tmux_env, skills, keylog, audit_lines, tool):
    """DESIGN Bypass confirm: any acting tool aimed at a bypass tab does not act; it returns needs_confirmation with
    a 6-digit code and a summary, sends no key, and the audit records the pending code."""
    assert tool in CALLS, f"new acting tool {tool}: add a valid call for it to CALLS"
    flags, kwargs = CALLS[tool]
    t = bypass(tmux_env, "byp", keylog, *flags)
    code = assert_pending(await call(TOOLFN[tool], t.index, **kwargs), tool, t)
    time.sleep(0.3)
    assert read_keylog(keylog) == []
    lines = [l for l in audit_lines() if l["tool"] == tool]
    assert lines and code in json.dumps(lines[-1]) and "needs_confirmation" in json.dumps(lines[-1]), lines


@pytest.mark.parametrize("tool", READS)
async def test_read_tools_never_need_confirmation(confirm_on, tmux_env, keylog, tool):
    """DESIGN Bypass confirm: read tools never need confirmation."""
    flags, kwargs = CALLS[tool]
    t = bypass(tmux_env, "byp", keylog, *flags)
    try:
        r = await call(TOOLFN[tool], t.index, **kwargs)
    except ClarvisError as e:  # read_plan / read_transcript: no session here; their own refusal, not a confirm
        assert "confirm" not in str(e).lower()
    else:
        assert not (isinstance(r, dict) and r.get("needs_confirmation")), r
    rows = [row for row in await R.roster() if row.get("index") == t.index]
    assert rows and not rows[0].get("needs_confirmation")


@pytest.mark.parametrize("mode_name", ["default", "plan", "accept-edits", "auto"])
async def test_non_bypass_tabs_unaffected(confirm_on, tmux_env, keylog, mode_name):
    """DESIGN Bypass confirm: only tabs in bypass mode need confirmation."""
    t = tmux_env.claude("nb", "--mode", mode_name, "--keylog", str(keylog))
    assert await A.send_prompt(t.index, "normal tab") == {"sent": "normal tab"}
    tmux_env.wait_for(t, "● got: normal tab")


async def test_confirm_action_runs_the_exact_pending_call_once(confirm_on, tmux_env, tmp_path, audit_lines):
    """DESIGN Bypass confirm: confirm_action(code) runs that exact pending call once and returns its result; the
    other pending call is untouched; a reused code is refused; the audit records the confirmation."""
    la, lb = tmp_path / "a.jsonl", tmp_path / "b.jsonl"
    ta, tb = bypass(tmux_env, "byp-a", la), bypass(tmux_env, "byp-b", lb)
    pa = assert_pending(await A.send_prompt(ta.index, "alpha one"), "send_prompt", ta)
    pb = assert_pending(await A.send_prompt(tb.index, "beta two"), "send_prompt", tb)
    assert pa != pb
    assert read_keylog(la) == [] and read_keylog(lb) == []
    assert await call(confirm_action(), pa) == {"sent": "alpha one"}
    tmux_env.wait_for(ta, "● got: alpha one")
    time.sleep(0.3)
    assert read_keylog(lb) == [] and "alpha one" not in tmux_env.text(tb)
    n = len(read_keylog(la))
    with pytest.raises(ClarvisError):
        await call(confirm_action(), pa)
    time.sleep(0.3)
    assert len(read_keylog(la)) == n
    assert await call(confirm_action(), pb) == {"sent": "beta two"}
    tmux_env.wait_for(tb, "● got: beta two")
    lines = audit_lines()
    assert any(l["tool"] == "confirm_action" and pa in json.dumps(l) for l in lines), lines
    assert any(l["result"] == {"sent": "alpha one"} for l in lines), lines


@pytest.mark.parametrize("kind", ["other-digits", "not-digits", "empty"])
async def test_wrong_code_refused(confirm_on, tmux_env, keylog, audit_lines, kind):
    """DESIGN Bypass confirm: a wrong code is refused, sends no key, and the refusal is audited."""
    t = bypass(tmux_env, "byp", keylog)
    code = assert_pending(await A.send_prompt(t.index, "guarded"), "send_prompt", t)
    bad = {"other-digits": other_code(code), "not-digits": "12a456", "empty": ""}[kind]
    with pytest.raises(ClarvisError):
        await call(confirm_action(), bad)
    time.sleep(0.3)
    assert read_keylog(keylog) == []
    assert any(l["tool"] == "confirm_action" and "refused" in json.dumps(l["result"]) for l in audit_lines())


async def test_expired_code_refused(confirm_on, tmux_env, keylog, skew):
    """DESIGN Bypass confirm: the pending call is stored for 120 s; an expired code is refused, no key."""
    t = bypass(tmux_env, "byp", keylog)
    code = assert_pending(await A.send_prompt(t.index, "too late"), "send_prompt", t)
    skew[0] = 121
    with pytest.raises(ClarvisError):
        await call(confirm_action(), code)
    time.sleep(0.3)
    assert read_keylog(keylog) == []


async def test_code_valid_within_120_seconds(confirm_on, tmux_env, keylog, skew):
    """DESIGN Bypass confirm: a code confirmed inside its 120 s runs the call."""
    t = bypass(tmux_env, "byp", keylog)
    code = assert_pending(await A.send_prompt(t.index, "in time"), "send_prompt", t)
    skew[0] = 100
    assert await call(confirm_action(), code) == {"sent": "in time"}
    tmux_env.wait_for(t, "● got: in time")


async def test_code_from_another_source_refused(confirm_on, tmux_env, keylog):
    """DESIGN Bypass confirm: only the MCP session (source) that created the code may confirm it."""
    t = bypass(tmux_env, "byp", keylog)
    tok = audit.current_source.set("chat-A")
    try:
        code = assert_pending(await A.send_prompt(t.index, "chat A only"), "send_prompt", t)
    finally:
        audit.current_source.reset(tok)
    tok = audit.current_source.set("chat-B")
    try:
        with pytest.raises(ClarvisError):
            await call(confirm_action(), code)
    finally:
        audit.current_source.reset(tok)
    time.sleep(0.3)
    assert read_keylog(keylog) == []


# ================================================================ bypass confirm: over the MCP wire

def parse(result):
    """Tool result -> python value (structured content, else JSON in the text blocks)."""
    sc = getattr(result, "structuredContent", None)
    if sc is not None:
        return sc["result"] if isinstance(sc, dict) and set(sc) == {"result"} else sc
    vals = []
    for c in result.content:
        try:
            vals.append(json.loads(c.text))
        except ValueError:
            vals.append(c.text)
    return vals[0] if len(vals) == 1 else vals


@pytest.fixture
async def live(confirm_on, tmp_path, monkeypatch):
    """In-process server on a random port with [confirm] bypass_tabs = true; yields (url, token)."""
    monkeypatch.setenv("CLARVIS_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
    provider = O.Provider()
    token = provider._issue("test-client", [], None).access_token
    app = server.build_app(provider=provider, host_allow=["127.0.0.1:*", "localhost:*"]).streamable_http_app()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
    task = asyncio.create_task(srv.serve(sockets=[sock]))
    for _ in range(200):
        if srv.started:
            break
        await asyncio.sleep(0.05)
    assert srv.started
    try:
        yield f"http://127.0.0.1:{port}/mcp", token
    finally:
        srv.should_exit = True
        await task
        sock.close()


def session(live):
    url, token = live
    return streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"})


async def test_confirm_flow_over_the_wire_one_session(live, tmux_env, keylog):
    """DESIGN Bypass confirm over MCP: needs_confirmation, then confirm_action in the same session acts."""
    t = bypass(tmux_env, "byp", keylog)
    async with session(live) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            assert "confirm_action" in [x.name for x in (await s.list_tools()).tools]
            first = await s.call_tool("send_prompt", {"tab": "byp", "text": "wire hello"})
            assert not first.isError
            code = assert_pending(parse(first), "send_prompt", t)
            time.sleep(0.3)
            assert read_keylog(keylog) == []
            second = await s.call_tool("confirm_action", {"code": code})
    assert not second.isError, second.content
    assert parse(second) == {"sent": "wire hello"}
    tmux_env.wait_for(t, "● got: wire hello")


async def test_confirm_across_sessions_refused_over_the_wire(live, tmux_env, keylog):
    """DESIGN Bypass confirm over MCP: a code created in one MCP session is refused in another; no key."""
    t = bypass(tmux_env, "byp", keylog)
    async with session(live) as (r, w, _):
        async with ClientSession(r, w) as a:
            await a.initialize()
            code = assert_pending(parse(await a.call_tool("send_prompt", {"tab": "byp", "text": "session A"})),
                                  "send_prompt", t)
            async with session(live) as (r2, w2, _):
                async with ClientSession(r2, w2) as b:
                    await b.initialize()
                    res = await b.call_tool("confirm_action", {"code": code})
    assert res.isError
    time.sleep(0.3)
    assert read_keylog(keylog) == []
    assert "session A" not in tmux_env.text(t)
