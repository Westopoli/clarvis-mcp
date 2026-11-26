"""Round 8: set_manager_mode(tab, text) and set_caveman_mode(tab, level="ultra") (DESIGN Act).

Interfaces assumed (clarvis_mcp/tools_act.py, async, like the other acting tools):
  set_manager_mode(tab, text) -> same result shape as send_slash ({"sent": "/manager-mode <text>"}).
  set_caveman_mode(tab, level="ultra") -> {"sent": "/caveman:caveman <level>"}.
  Both are wrappers over the send_slash path: exactly one line typed, exactly one Enter, nothing else.
  Refusals raise ClarvisError (including a non-str / None text or level, never a TypeError), send no key,
  and write ONE audit line whose tool is the wrapper's own name (not "send_slash"), tab = resolved window
  index (None when the tab never resolved), result {"refused": ...}. A success also writes ONE audit line
  (no second "send_slash" line); the line's args carry the given text / level.
  `tab` has no default. Levels are matched exactly and case-sensitively.
  set_manager_mode: text required (non-empty after strip), no control chars or newline, <= 500 chars,
  needs the manager-mode skill installed (CLARVIS_CLAUDE_HOME skills/manager-mode/SKILL.md); the refusal
  message names "manager-mode". No refusal or warning on a bypass tab.
  Server tool names: set_manager_mode(tab, text), set_caveman_mode(tab, level). The wire tests live here
  (not in test_server.py) and reuse its live/provider fixtures.
"""
import inspect
import json

import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from conftest import read_keylog
from test_server import live, parse, provider  # noqa: F401  (fixtures)
from clarvis_mcp import tools_act as A
from clarvis_mcp.errors import ClarvisError

LEVELS = ["lite", "full", "ultra", "wenyan-lite", "wenyan-full", "wenyan-ultra", "off"]


def names(keylog):
    return [k["key"] for k in read_keylog(keylog)]


def typed(keylog):
    return "".join(k["text"] for k in read_keylog(keylog) if k["key"] == "char")


@pytest.fixture
def mm_home(claude_home):
    d = claude_home / "skills" / "manager-mode"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text("---\nname: manager-mode\n---\n")
    return claude_home


def got_lines(tmux_env, tab):
    return [l for l in tmux_env.text(tab).splitlines() if "● got:" in l]


@pytest.mark.parametrize("fn", ["set_manager_mode", "set_caveman_mode"])
def test_tab_has_no_default(fn):
    """DESIGN Act: every acting tool requires the tab argument; no current tab."""
    assert inspect.signature(getattr(A, fn)).parameters["tab"].default is inspect.Parameter.empty


def test_caveman_level_defaults_to_ultra():
    """DESIGN set_caveman_mode(tab, level="ultra")."""
    assert inspect.signature(A.set_caveman_mode).parameters["level"].default == "ultra"


# ---- set_caveman_mode -------------------------------------------------------------------

async def test_caveman_default_sends_ultra_once(tmux_env, keylog, audit_lines):
    """DESIGN set_caveman_mode: default sends exactly `/caveman:caveman ultra`, one Enter, nothing else."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    other = tmux_env.claude("other", "--keylog", str(keylog) + ".other")
    r = await A.set_caveman_mode(t.index, draft=False)
    assert r["sent"] == "/caveman:caveman ultra"
    tmux_env.wait_for(t, "● got: /caveman:caveman ultra")
    assert typed(keylog) == "/caveman:caveman ultra"
    assert names(keylog).count("Enter") == 1 and names(keylog)[-1] == "Enter"
    assert len(got_lines(tmux_env, t)) == 1
    assert read_keylog(str(keylog) + ".other") == [] and "got:" not in tmux_env.text(other)
    (line,) = audit_lines()
    assert line["tool"] == "set_caveman_mode" and line["tab"] == t.index
    assert "ultra" in json.dumps(line["args"]) and "refused" not in str(line["result"])


@pytest.mark.parametrize("level", LEVELS)
async def test_caveman_every_valid_level(tmux_env, keylog, level):
    """DESIGN set_caveman_mode: each of lite, full, ultra, wenyan-lite, wenyan-full, wenyan-ultra, off works."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await A.set_caveman_mode(t.index, level, draft=False)
    tmux_env.wait_for(t, f"● got: /caveman:caveman {level}")
    assert typed(keylog) == f"/caveman:caveman {level}"
    assert names(keylog).count("Enter") == 1 and len(got_lines(tmux_env, t)) == 1


@pytest.mark.parametrize("level", ["ULTRA", "Ultra", "max", "", " ", "ultra ", "ultra; rm", "ultra\nhello",
                                   "ultra\r", "ultra\x1b", "wenyan", "off off", None, 5, True, ["ultra"]],
                         ids=repr)
async def test_caveman_invalid_level_refused(tmux_env, keylog, audit_lines, level):
    """DESIGN set_caveman_mode: only the seven levels; anything else is refused, no key, one audit line."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.set_caveman_mode(t.index, level)
    assert read_keylog(keylog) == []
    (line,) = audit_lines()
    assert line["tool"] == "set_caveman_mode" and line["tab"] == t.index
    assert isinstance(line["result"], dict) and "refused" in line["result"]


# ---- set_manager_mode -------------------------------------------------------------------

async def test_manager_mode_sends_one_line_one_enter(tmux_env, keylog, mm_home, audit_lines):
    """DESIGN set_manager_mode: sends exactly `/manager-mode <text>`, one line, one Enter."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    other = tmux_env.claude("other", "--keylog", str(keylog) + ".other")
    r = await A.set_manager_mode(t.index, "run the plan, report once", draft=False)
    assert r["sent"] == "/manager-mode run the plan, report once"
    tmux_env.wait_for(t, "● got: /manager-mode run the plan, report once")
    assert typed(keylog) == "/manager-mode run the plan, report once"
    assert names(keylog).count("Enter") == 1 and names(keylog)[-1] == "Enter"
    assert len(got_lines(tmux_env, t)) == 1
    assert read_keylog(str(keylog) + ".other") == [] and "got:" not in tmux_env.text(other)
    (line,) = audit_lines()
    assert line["tool"] == "set_manager_mode" and line["tab"] == t.index
    assert "run the plan" in json.dumps(line["args"]) and "refused" not in str(line["result"])


@pytest.mark.parametrize("text", ["/tmp/x/plan.md", "docs/specs/S-012.md please", "a" * 500])
async def test_manager_mode_path_and_long_text_ok(tmux_env, keylog, mm_home, text):
    """DESIGN set_manager_mode: a spec path works; 500 chars of argument is the limit and is allowed."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await A.set_manager_mode(t.index, text, draft=False)
    assert typed(keylog) == f"/manager-mode {text}"
    assert names(keylog).count("Enter") == 1


@pytest.mark.parametrize("text", ["", " ", "   ", "\t", "a\nb", "a\rb", "\nplan.md", "a\x1bb", "a\x00b", "a\x7fb",
                                  "a\tb", "a" * 501, None, 5, ["x"]], ids=lambda v: repr(v)[:20])
async def test_manager_mode_bad_text_refused(tmux_env, keylog, mm_home, audit_lines, text):
    """DESIGN set_manager_mode: text required, one line, no control chars, <= 500 chars; refusal sends no key."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.set_manager_mode(t.index, text)
    assert read_keylog(keylog) == []
    (line,) = audit_lines()
    assert line["tool"] == "set_manager_mode" and line["tab"] == t.index
    assert isinstance(line["result"], dict) and "refused" in line["result"]


async def test_manager_mode_requires_skill_installed(tmux_env, keylog, claude_home, audit_lines):
    """DESIGN set_manager_mode: manager-mode must be installed (_skill_installed); absent => clear refusal."""
    assert not (claude_home / "skills" / "manager-mode").exists()
    t = tmux_env.claude("c", "--keylog", str(keylog))
    with pytest.raises(ClarvisError, match="manager-mode"):
        await A.set_manager_mode(t.index, "plan.md")
    assert read_keylog(keylog) == []
    (line,) = audit_lines()
    assert line["tool"] == "set_manager_mode" and "refused" in line["result"]


async def test_manager_mode_installed_as_command_file(tmux_env, keylog, claude_home):
    """DESIGN set_manager_mode: _skill_installed also accepts commands/manager-mode.md."""
    (claude_home / "commands").mkdir()
    (claude_home / "commands" / "manager-mode.md").write_text("x")
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await A.set_manager_mode(t.index, "plan.md")
    assert typed(keylog) == "/manager-mode plan.md"


async def test_manager_mode_on_bypass_tab_no_warning_no_refusal(tmux_env, keylog, mm_home, audit_lines):
    """DESIGN set_manager_mode: no refusal or warning on bypass tabs (user ruling 2026-11-24); same for caveman."""
    t = tmux_env.claude("byp", "--mode", "bypass", "--keylog", str(keylog))
    assert "bypass permissions on" in tmux_env.text(t)
    r = await A.set_manager_mode(t.index, "plan.md", draft=False)
    r2 = await A.set_caveman_mode(t.index, "full", draft=False)
    assert r["sent"] == "/manager-mode plan.md" and r2["sent"] == "/caveman:caveman full"
    for res in (r, r2):
        assert "warn" not in json.dumps(res).lower() and "bypass" not in json.dumps(res).lower()
    assert typed(keylog) == "/manager-mode plan.md/caveman:caveman full"
    assert names(keylog).count("Enter") == 2
    lines = audit_lines()
    assert [l["tool"] for l in lines] == ["set_manager_mode", "set_caveman_mode"]
    assert all("refused" not in str(l["result"]) and "warn" not in json.dumps(l).lower() for l in lines)


# ---- both: shared send_slash-path refusals, audit, isolation -----------------------------

CALLS = {
    "set_manager_mode": lambda tab: A.set_manager_mode(tab, "plan.md", draft=False),
    "set_caveman_mode": lambda tab: A.set_caveman_mode(tab, "ultra", draft=False),
}
KINDS = ["unknown-tab", "non-claude", "unrecognised", "parked-draft"]


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("tool", list(CALLS))
async def test_refusals_send_nothing_and_audit_once(tmux_env, tmp_path, mm_home, audit_lines, tool, kind):
    """DESIGN Act 'all refuse non-Claude panes, unrecognised box layout' + send_slash draft guard + audit."""
    log = tmp_path / "k.jsonl"
    want_tab = None
    if kind == "unknown-tab":
        tab = "ghost"
    elif kind == "non-claude":
        t = tmux_env.impostor("imp", "--keylog", str(log)); tab = want_tab = t.index
    elif kind == "unrecognised":
        t = tmux_env.claude("old", "--unrecognised", "--keylog", str(log)); tab = want_tab = t.index
    else:
        t = tmux_env.claude("c", "--draft", "parked", "--keylog", str(log)); tab = want_tab = t.index
    bystander = tmux_env.claude("by", "--keylog", str(tmp_path / "by.jsonl"))
    with pytest.raises(ClarvisError):
        await CALLS[tool](tab)
    assert read_keylog(log) == [] and read_keylog(tmp_path / "by.jsonl") == []
    if kind == "parked-draft":
        assert "parked" in tmux_env.text(t) and "● got:" not in tmux_env.text(t)
    (line,) = audit_lines()
    assert line["tool"] == tool and line["tab"] == want_tab
    assert isinstance(line["result"], dict) and "refused" in line["result"]
    assert "got:" not in tmux_env.text(bystander)


async def test_non_claude_shell_refused(tmux_env, mm_home):
    """DESIGN Act: a plain shell pane gets neither command."""
    s = tmux_env.shell("s")
    for call in CALLS.values():
        with pytest.raises(ClarvisError):
            await call(s.index)
    assert "/manager-mode" not in tmux_env.text(s) and "/caveman" not in tmux_env.text(s)


@pytest.mark.parametrize("tool", list(CALLS))
async def test_missing_tab_refused(tmux_env, mm_home, tool):
    """DESIGN Tools: no 'current tab'; None as tab is refused."""
    with pytest.raises(ClarvisError):
        await CALLS[tool](None)


@pytest.mark.parametrize("tool", list(CALLS))
async def test_only_the_named_tab_is_touched(tmux_env, tmp_path, mm_home, tool):
    """DESIGN Rules 'Never send to a tab not named in the call. No broadcast.'"""
    a = tmux_env.claude("a", "--keylog", str(tmp_path / "a.jsonl"))
    b = tmux_env.claude("b", "--keylog", str(tmp_path / "b.jsonl"))
    await CALLS[tool](b.index)
    assert read_keylog(tmp_path / "a.jsonl") == [] and "got:" not in tmux_env.text(a)
    assert read_keylog(tmp_path / "b.jsonl")


@pytest.mark.parametrize("tool", list(CALLS))
async def test_resolves_tab_by_name(tmux_env, keylog, mm_home, audit_lines, tool):
    """DESIGN Tools 'A tab is a window index or name'; the audit line holds the resolved index."""
    t = tmux_env.claude("named", "--keylog", str(keylog))
    await CALLS[tool]("named")
    assert audit_lines()[0]["tab"] == t.index and names(keylog).count("Enter") == 1


# ---- over the wire --------------------------------------------------------------------

async def test_mode_tools_through_wire(live, tmux_env, mm_home, keylog):
    """DESIGN set_manager_mode / set_caveman_mode via MCP with a token: the call reaches the named tab only."""
    url, token = live
    c = tmux_env.claude("cl", "--keylog", str(keylog))
    other = tmux_env.claude("other")
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            cav = await s.call_tool("set_caveman_mode", {"tab": "cl", "draft": False})
            cav2 = await s.call_tool("set_caveman_mode", {"tab": "cl", "level": "wenyan-lite", "draft": False})
            mm = await s.call_tool("set_manager_mode", {"tab": "cl", "text": "/tmp/x/plan.md", "draft": False})
    assert not cav.isError and not cav2.isError and not mm.isError
    assert parse(cav)["sent"] == "/caveman:caveman ultra"
    assert parse(cav2)["sent"] == "/caveman:caveman wenyan-lite"
    assert parse(mm)["sent"] == "/manager-mode /tmp/x/plan.md"
    assert typed(keylog) == "/caveman:caveman ultra/caveman:caveman wenyan-lite/manager-mode /tmp/x/plan.md"
    assert names(keylog).count("Enter") == 3
    assert "got:" not in tmux_env.text(other)


async def test_mode_tool_errors_through_wire(live, tmux_env, mm_home, keylog):
    """DESIGN Rules fail closed: refusals reach the client as MCP tool errors; nothing is typed."""
    url, token = live
    tmux_env.claude("cl", "--keylog", str(keylog))
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            bad_level = await s.call_tool("set_caveman_mode", {"tab": "cl", "level": "max"})
            bad_text = await s.call_tool("set_manager_mode", {"tab": "cl", "text": "a\nb"})
            no_tab = await s.call_tool("set_manager_mode", {"tab": "ghost", "text": "x"})
    assert bad_level.isError and bad_text.isError and no_tab.isError
    for res in (bad_level, bad_text, no_tab):  # an error from the tool, not "unknown tool"
        assert "unknown tool" not in "".join(c.text for c in res.content).lower()
    assert read_keylog(keylog) == []


async def test_manager_mode_not_installed_through_wire(live, tmux_env, claude_home, keylog):
    """DESIGN set_manager_mode via MCP: skill absent => tool error naming manager-mode."""
    url, token = live
    tmux_env.claude("cl", "--keylog", str(keylog))
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool("set_manager_mode", {"tab": "cl", "text": "plan.md"})
    assert res.isError and "manager-mode" in "".join(c.text for c in res.content)
    assert read_keylog(keylog) == []


async def test_mode_tools_need_token(live):
    """DESIGN Shape 'Every tool requires a valid token'."""
    import httpx
    from test_server import HEAD, rpc
    url, _ = live
    async with httpx.AsyncClient() as c:
        for name, args in (("set_caveman_mode", {"tab": 1}), ("set_manager_mode", {"tab": 1, "text": "x"})):
            r = await c.post(url, json=rpc("tools/call", {"name": name, "arguments": args}), headers=HEAD)
            assert r.status_code == 401
