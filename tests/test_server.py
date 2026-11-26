"""DESIGN Shape/Files server.py: FastMCP wiring, streamable HTTP, every tool behind OAuth.

Interfaces assumed (clarvis_mcp/server.py): build_app(provider=None, host_allow=None) -> FastMCP instance
(`.streamable_http_app()` gives the ASGI app). provider=None means clarvis_mcp.oauth.provider;
host_allow = list of allowed Host patterns for DNS-rebinding protection (None = production default).
Tools are thin: names and argument names exactly as in DESIGN Tools (tab, lines, text, command,
decision, n, target, project, name, mode, model, effort, dir, plan_path, prompt, id, url, title,
source_path, description). Tool errors (ClarvisError) surface as MCP tool errors (isError) carrying the text.
Token is issued with clarvis_mcp.oauth.Provider._issue (oauth.json in the temp CLARVIS_STATE_DIR).
"""
import asyncio
import json
import socket

import httpx
import pytest
import uvicorn
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

import clarvis_mcp.oauth
from conftest import read_keylog
from clarvis_mcp import server

TOOLS = {
    "roster", "read_tab", "tab_status", "read_draft", "pending_permission", "read_plan",
    "send_prompt", "send_slash", "interrupt", "clear_draft", "answer_permission", "choose_option",
    "set_mode", "write_draft", "list_projects", "open_session", "open_window", "run_plan", "list_artifacts",
    "read_artifact", "register_artifact", "set_manager_mode", "set_caveman_mode",
    "compact_chat", "list_handoffs", "load_handoff",
    "menu_next", "menu_submit",
    "read_transcript",
    "replace_draft", "append_draft", "submit_draft",
    "confirm_action",
}


@pytest.fixture
def provider():
    # oauth.json lands in the temp CLARVIS_STATE_DIR set by the autouse clarvis_dirs fixture.
    return clarvis_mcp.oauth.Provider()


@pytest.fixture
async def live(provider, tmp_path, monkeypatch):
    """In-process server on a random port; yields (base_url, good_token)."""
    monkeypatch.setenv("CLARVIS_ARTIFACTS_FILE", str(tmp_path / "artifacts.json"))
    monkeypatch.setenv("CLARVIS_PROJECTS_FILE", str(tmp_path / "projects.toml"))
    monkeypatch.setenv("CLARVIS_AUDIT_PATH", str(tmp_path / "audit.jsonl"))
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


def rpc(method, params=None, id=1):
    return {"jsonrpc": "2.0", "id": id, "method": method, "params": params or {}}


HEAD = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}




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
    return vals[0] if len(vals) == 1 and isinstance(vals[0], list) else vals if len(vals) != 1 else vals[0]


@pytest.mark.parametrize("auth", [None, "Bearer nope", "Bearer", "Basic abc"])
@pytest.mark.parametrize("method,params", [("tools/list", {}), ("tools/call", {"name": "roster", "arguments": {}})])
async def test_no_or_bad_token_is_401(live, auth, method, params):
    """DESIGN Shape 'Every tool requires a valid token': tools/list and tools/call are 401 without one."""
    url, _ = live
    h = dict(HEAD)
    if auth is not None:
        h["Authorization"] = auth
    async with httpx.AsyncClient() as c:
        r = await c.post(url, json=rpc(method, params), headers=h)
    assert r.status_code == 401


async def test_expired_token_is_401(live, provider):
    """DESIGN OAuth: an expired access token is rejected."""
    url, token = live
    provider.access[token]["expires_at"] = 1
    async with httpx.AsyncClient() as c:
        r = await c.post(url, json=rpc("tools/list"), headers={**HEAD, "Authorization": f"Bearer {token}"})
    assert r.status_code == 401


async def test_tool_set_is_exact(live):
    """DESIGN Tools: with a good token tools/list is exactly the DESIGN tool set (33 tools)."""
    url, token = live
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            names = [t.name for t in (await s.list_tools()).tools]
    assert len(names) == len(set(names)) and set(names) == TOOLS


async def test_roster_round_trip(live, tmux_env):
    """DESIGN roster(): a real tmux roster comes back through the MCP client."""
    url, token = live
    c = tmux_env.claude("cl")
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool("roster", {})
    assert not res.isError
    rows = {row["index"]: row for row in parse(res)}
    assert rows[c.index]["is_claude"] is True and rows[c.index]["name"] == "cl"
    assert rows[0]["is_claude"] is False


async def test_tool_error_surfaces_with_clarvis_text(live, tmux_env):
    """DESIGN Rules fail closed: a ClarvisError reaches the client as an MCP tool error with its reason."""
    url, token = live
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool("read_tab", {"tab": "ghost"})
    assert res.isError
    assert "no tab 'ghost'" in "".join(c.text for c in res.content)


async def test_acting_tool_through_wire(live, tmux_env, keylog):
    """DESIGN send_prompt via MCP: the argument reaches the named tab only."""
    url, token = live
    c = tmux_env.claude("cl", "--keylog", str(keylog))
    other = tmux_env.claude("other")
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool("send_prompt", {"tab": "cl", "text": "hi there"})
    assert not res.isError
    tmux_env.wait_for(c, "● got: hi there")
    assert "hi there" not in tmux_env.text(other)


async def test_write_draft_through_wire(live, tmux_env, keylog):
    """DESIGN write_draft via MCP with a token: the text lands in the named tab's box and is not submitted."""
    url, token = live
    c = tmux_env.claude("cl", "--keylog", str(keylog))
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool("write_draft", {"tab": "cl", "text": "queued thought"})
            bad = await s.call_tool("write_draft", {"tab": "cl", "text": "a\nb"})
    assert not res.isError and parse(res) == {"written": "queued thought"}
    assert "queued thought" in tmux_env.text(c) and "● got:" not in tmux_env.text(c)
    assert "Enter" not in [k["key"] for k in read_keylog(keylog)]
    assert bad.isError


async def test_artifacts_through_wire(live, tmp_path, monkeypatch):
    """DESIGN Artifacts: list_artifacts works through MCP; a fresh registry is empty (no built-in entries)."""
    url, token = live
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool("list_artifacts", {})
    assert not res.isError and not parse(res)


async def test_list_projects_through_wire(live, tmp_path):
    """DESIGN list_projects via MCP: aliases from CLARVIS_PROJECTS_FILE."""
    d = tmp_path / "pd"
    d.mkdir()
    (tmp_path / "projects.toml").write_text(f'[projects.zed]\npath = "{d}"\n')
    url, token = live
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            res = await s.call_tool("list_projects", {})
    assert not res.isError and "zed" in json.dumps(parse(res))


def test_build_app_returns_fastmcp(provider):
    """DESIGN server.py: build_app(provider, host_allow) returns the FastMCP instance."""
    from mcp.server.fastmcp import FastMCP
    assert isinstance(server.build_app(provider=provider, host_allow=["127.0.0.1:*"]), FastMCP)


def test_import_has_no_side_effect_server():
    """DESIGN server.py: importing does not start a server (tests import it); build_app is a function."""
    assert callable(server.build_app)
