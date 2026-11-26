"""FastMCP wiring: tool definitions only. Every tool is a thin wrapper; ClarvisError becomes an MCP tool error."""
import functools
import inspect

from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from clarvis_mcp import artifacts, audit, config, handoff, plans, tools_act, tools_open, tools_read, transcript

_TOOLS = [
    tools_read.roster, tools_read.read_tab, tools_read.tab_status, tools_read.read_draft,
    tools_read.pending_permission, plans.read_plan, transcript.read_transcript,
    tools_act.send_prompt, tools_act.write_draft, tools_act.send_slash, tools_act.interrupt, tools_act.clear_draft,
    tools_act.replace_draft, tools_act.append_draft, tools_act.submit_draft,
    tools_act.answer_permission, tools_act.choose_option, tools_act.set_mode,
    tools_act.set_manager_mode, tools_act.set_caveman_mode, tools_act.menu_next, tools_act.menu_submit,
    tools_act.confirm_action,
    tools_open.list_projects, tools_open.open_session, tools_open.open_window, tools_open.run_plan,
    artifacts.list_artifacts, artifacts.read_artifact, artifacts.register_artifact,
    handoff.compact_chat, handoff.list_handoffs, handoff.load_handoff,
]


def _session_id(mcp) -> str | None:
    try:
        return mcp.get_context().request_context.request.headers.get("mcp-session-id")
    except Exception:  # no request context (direct call): audit falls back to "local"
        return None


def _wrap(fn, mcp):
    # FastMCP turns any exception raised by a tool into an isError result carrying its text.
    @functools.wraps(fn)
    async def tool(*a, **k):
        sid = _session_id(mcp)
        if fn is handoff.compact_chat:
            k["source"] = sid  # the chat's own calls only; never a caller-supplied value
        token = audit.current_source.set(sid)
        try:
            r = fn(*a, **k)
            return await r if inspect.isawaitable(r) else r
        finally:
            audit.current_source.reset(token)
    return tool


def build_app(provider=None, host_allow=None) -> FastMCP:
    if provider is None:
        from clarvis_mcp.oauth import provider
    cfg = config.load()
    base = (cfg.public_url or f"http://127.0.0.1:{cfg.port}").rstrip("/")
    hostname = base.split("://", 1)[-1]
    allowed = host_allow if host_allow is not None else [hostname, "127.0.0.1:*", "localhost:*"]
    mcp = FastMCP(
        "clarvis-mcp", auth_server_provider=provider,
        auth=AuthSettings(issuer_url=base, resource_server_url=base + "/mcp", validate_token_resource=False,
                          client_registration_options=ClientRegistrationOptions(enabled=True)),
        host=cfg.host, port=cfg.port, streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(
            allowed_hosts=allowed,
            allowed_origins=["https://claude.ai", "https://*.claude.ai", "http://127.0.0.1:*"]))
    from clarvis_mcp.oauth import consent
    mcp.custom_route("/consent", methods=["GET", "POST"])(consent)
    for fn in _TOOLS:
        mcp.tool()(_wrap(fn, mcp))
    return mcp


def main():
    build_app().run(transport="streamable-http")


if __name__ == "__main__":
    main()
