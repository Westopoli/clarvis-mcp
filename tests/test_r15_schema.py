"""Round 15: every tool publishes a typed JSON schema, so the connector sends JSON ints/bools/arrays, not strings.

Bug: the functions in server._TOOLS had no annotations; FastMCP published every unannotated parameter as
JSON type 'string' (read_transcript offset/limit/include_tools/include_cleared, choose_option n, menu_submit
confirm, compact_chat lists ...). The connector then sent strings and the tools' own runtime validators
('offset must be an integer', ...) refused them.

Interfaces assumed (clarvis_mcp/*.py annotations only; tool behaviour unchanged, runtime validators stay strict):
  * every parameter of every function in server._TOOLS carries an annotation (return annotations are not tested);
  * published type per parameter is the one in EXPECTED below: tab = int | str (anyOf integer|string),
    offset/limit/lines/n integers, include_tools/include_cleared/confirm/draft booleans, compact_chat's four lists
    array-of-string, optional strings string or anyOf string|null, optional n integer or anyOf integer|null;
  * server.build_app(provider=..., host_allow=...).list_tools() is the published schema (an async method of FastMCP);
  * FastMCP validates arguments with pydantic in LAX mode before the function runs (how it behaves in mcp 1.30,
    pinned < 2 in pyproject): a wrong-typed argument ('abc' for an int, 'maybe' for a bool, 'not a list' for a
    list[str], 2.5 for an int) gives an isError result whose text contains 'validation error' and the function
    never runs (no audit line, no file written). Numeric strings ('4' for an int) and the bool words
    ('false', 'true', ...) are COERCED, not rejected; so is a JSON-array string for a list parameter. That is the
    decision recorded here: the connector may send either form, but a string 'false' must never act as true.
    The tools' own validators stay strict for direct Python calls (test_direct_calls_stay_strict).
"""
import contextlib
import inspect
import json
import os
import typing
from pathlib import Path

import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from conftest import read_keylog
from test_r12_transcript import SID, Env, asst, chat, tool_use
from test_server import live, parse, provider  # noqa: F401  (fixtures reused for the wire tests)
from clarvis_mcp import handoff, server, transcript
from clarvis_mcp import tools_act as A
from clarvis_mcp.errors import ClarvisError

# ---------------------------------------------------------------- the expected schema, one entry per tool and parameter

TAB = (frozenset({"integer", "string"}),)  # a window index or a name
INT = (frozenset({"integer"}),)
OINT = (frozenset({"integer"}), frozenset({"integer", "null"}))
BOOL = (frozenset({"boolean"}),)
STR = (frozenset({"string"}),)
OSTR = (frozenset({"string"}), frozenset({"string", "null"}))
LIST = (frozenset({"array<string>"}),)

EXPECTED = {
    "roster": {},
    "read_tab": {"tab": TAB, "lines": INT},
    "tab_status": {"tab": TAB},
    "read_draft": {"tab": TAB},
    "pending_permission": {"tab": TAB},
    "read_plan": {"tab": TAB},
    "read_transcript": {"tab": TAB, "offset": INT, "limit": INT, "include_tools": BOOL, "search": OSTR,
                        "include_cleared": BOOL},
    "send_prompt": {"tab": TAB, "text": STR},
    "write_draft": {"tab": TAB, "text": STR},
    "send_slash": {"tab": TAB, "command": STR, "draft": BOOL},
    "interrupt": {"tab": TAB},
    "clear_draft": {"tab": TAB},
    "replace_draft": {"tab": TAB, "text": STR},
    "append_draft": {"tab": TAB, "text": STR},
    "submit_draft": {"tab": TAB, "expected_text": STR},
    "answer_permission": {"tab": TAB, "decision": STR},
    "choose_option": {"tab": TAB, "n": OINT, "label": OSTR, "text": OSTR},
    "set_mode": {"tab": TAB, "target": STR},
    "set_manager_mode": {"tab": TAB, "text": STR, "draft": BOOL},
    "set_caveman_mode": {"tab": TAB, "level": STR, "draft": BOOL},
    "menu_next": {"tab": TAB, "direction": STR},
    "menu_submit": {"tab": TAB, "confirm": BOOL},
    "list_projects": {},
    "open_session": {"project": STR, "name": STR, "mode": OSTR, "model": OSTR, "effort": OSTR},
    "open_window": {"dir": STR, "name": STR},
    "run_plan": {"project": STR, "plan_path": STR, "mode": OSTR, "model": OSTR, "effort": OSTR, "prompt": OSTR},
    "list_artifacts": {},
    "read_artifact": {"id": STR},
    "register_artifact": {"url": STR, "title": STR, "source_path": OSTR, "description": STR},
    "compact_chat": {"goal": STR, "decisions": LIST, "open_items": LIST, "tab_notes": LIST, "bugs": LIST,
                     "recap": STR, "source": OSTR},
    "list_handoffs": {},
    "load_handoff": {"name": STR, "offset": INT, "limit": INT},
    "confirm_action": {"code": STR},
}
TOOL_NAMES = [fn.__name__ for fn in server._TOOLS]


def kinds(prop: dict) -> frozenset:
    """The JSON types a published property accepts, e.g. {'integer','string'}; arrays as 'array<item type>'."""
    out = set()
    for branch in prop.get("anyOf") or [prop]:
        t = branch.get("type")
        if t == "array":
            t = f"array<{(branch.get('items') or {}).get('type')}>"
        out.add(t)
    return frozenset(out)


def show(k) -> str:
    return "|".join(sorted(map(str, k)))


# ---------------------------------------------------------------- fixtures

BAN = ("must be an integer", "must be a bool", "must be a real", "is not of type", "validation error",
       "must be true or false", "must be a list", "must be a string", "input should be")


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path, monkeypatch):
    """Nothing here may write to the real ~/.local/state/clarvis-mcp or read the real passphrase file."""
    monkeypatch.setenv("CLARVIS_SUMMARIES_DIR", str(tmp_path / "summaries"))
    monkeypatch.setenv("CLARVIS_PASSPHRASE_FILE", str(tmp_path / "no-passphrase"))
    monkeypatch.setenv("CLARVIS_AUDIT_PATH", str(tmp_path / "audit.jsonl"))


@pytest.fixture
def env(tmux_env, claude_home):
    return Env(tmux_env, claude_home)


TOOLMARK = "TOOLMARK-ls-la"


@pytest.fixture
def fx(env):
    """A registered Claude tab 'tr' whose session has 7 plain messages and one tool_use entry between 6 and 7."""
    tab = env.tab("tr", SID)
    env.put(SID, chat(6) + [tool_use("Bash", {"command": TOOLMARK}, 6), asst("after", 7)])
    return tab


@contextlib.asynccontextmanager
async def mcp(live):
    url, token = live
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            yield s


def etext(res) -> str:
    return "".join(getattr(c, "text", "") for c in res.content)


def audit_bytes() -> bytes:
    p = Path(os.environ["CLARVIS_AUDIT_PATH"])
    return p.read_bytes() if p.exists() else b""


def rejected_by_schema_layer(res) -> bool:
    t = etext(res).lower()
    return bool(res.isError) and ("validation error" in t or "is not of type" in t)


# ---------------------------------------------------------------- (1) every parameter is annotated

def test_every_tool_parameter_is_annotated():
    """Bug: unannotated parameters publish as JSON 'string'. Every parameter of every registered tool has an annotation."""
    missing = [f"{fn.__name__}.{p.name}" for fn in server._TOOLS for p in inspect.signature(fn).parameters.values()
               if p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD) and p.annotation is inspect.Parameter.empty]
    assert not missing, f"unannotated tool parameters: {', '.join(missing)}"


def test_annotations_resolve():
    """The annotations are real types that typing can resolve (no dangling string annotations)."""
    broken = []
    for fn in server._TOOLS:
        try:
            typing.get_type_hints(fn)
        except Exception as e:  # noqa: BLE001
            broken.append(f"{fn.__name__}: {e}")
    assert not broken, broken


# ---------------------------------------------------------------- (2) the published schema

async def test_published_schema_types_match_the_table(provider):
    """Every tool's every property is published with the type the table says; the table covers every tool and parameter."""
    tools = {t.name: t for t in await server.build_app(provider=provider, host_allow=["127.0.0.1:*"]).list_tools()}
    assert set(tools) == set(EXPECTED), (f"tools without a table entry: {sorted(set(tools) - set(EXPECTED))}; "
                                         f"table entries without a tool: {sorted(set(EXPECTED) - set(tools))}")
    problems = []
    for name, want in EXPECTED.items():
        props = tools[name].inputSchema.get("properties", {})
        if set(props) != set(want):
            problems.append(f"{name}: parameters {sorted(props)} != table {sorted(want)}")
            continue
        for p, ok in want.items():
            got = kinds(props[p])
            if got not in ok:
                problems.append(f"{name}.{p}: published {show(got)}, want one of {[show(k) for k in ok]}")
    assert not problems, "\n".join(problems)


async def test_no_property_is_a_string_where_the_function_needs_int_bool_or_list(provider):
    """The reported failure in one line: offset/limit/n/lines/include_*/confirm/draft/list parameters are never 'string'."""
    tools = {t.name: t for t in await server.build_app(provider=provider, host_allow=["127.0.0.1:*"]).list_tools()}
    bad = []
    for name, want in EXPECTED.items():
        for p, ok in want.items():
            if all("string" not in k for k in ok):  # the table says int / bool / list
                got = kinds(tools[name].inputSchema["properties"][p])
                if "string" in got:
                    bad.append(f"{name}.{p} published as {show(got)}")
    assert not bad, "\n".join(bad)


# ---------------------------------------------------------------- (3) conformance over the wire

INT_SAMPLE = {"offset": 0, "limit": 20, "n": 2, "lines": 10}
BOOL_SAMPLE = {"include_tools": True, "include_cleared": False, "confirm": False, "draft": True}
STR_SAMPLE = {
    "text": "hello", "command": "/help", "level": "ultra", "decision": "allow", "expected_text": "x",
    "label": "Green", "direction": "next", "target": "plan", "project": "no-such-project", "mode": "plan",
    "model": "sonnet", "effort": "high", "plan_path": "/no/such/plan.md", "prompt": "go", "id": "nope",
    "url": "https://example.com/a", "title": "t", "source_path": "/no/such/file.txt", "description": "d",
    "goal": "g", "recap": "r", "source": "src", "search": "msg",
}


def build_args(tool, schema, tab_kind, tab_values, tag, dir_, required_only):
    """Arguments made only from the tool's own published schema, JSON-typed: ints as ints, bools as bools, arrays as lists."""
    out = {}
    props = schema.get("properties", {})
    for name, prop in props.items():
        if required_only and name not in schema.get("required", []):
            continue
        branches = [b for b in (prop.get("anyOf") or [prop]) if b.get("type") != "null"]
        pick = next((b for b in branches if b.get("type") == ("integer" if tab_kind == "int" else "string")), branches[0]) \
            if name == "tab" else branches[0]
        t = pick.get("type")
        if name == "tab":
            out[name] = tab_values[tab_kind] if t in ("integer", "string") else "tgt"
        elif t == "integer":
            out[name] = INT_SAMPLE.get(name, 1)
        elif t == "boolean":
            out[name] = BOOL_SAMPLE.get(name, False)
        elif t == "array":
            out[name] = ["x"]
        elif t == "string":
            out[name] = {"name": f"n{tag}", "dir": str(dir_)}.get(name) or STR_SAMPLE.get(name, "x")
            if tool == "load_handoff" and name == "name":
                out[name] = "latest"
        else:
            raise AssertionError(f"{tool}.{name}: cannot build a value for schema {prop}")
    return out



@pytest.mark.parametrize("tool", TOOL_NAMES)
async def test_every_tool_accepts_arguments_built_from_its_own_schema(tool, live, env, fx, tmux_env, tmp_path):
    """DESIGN Shape: whatever a tool publishes, a client that follows it gets no TYPE error: the call may refuse for
    state reasons (no menu, no such project ...) but never with a type or validation message."""
    plain = tmux_env.claude("tgt")
    env.register(env.pane_pid(plain), SID)
    tab_values = {"int": plain.index, "str": "tgt"}
    async with mcp(live) as s:
        schema = next(t for t in (await s.list_tools()).tools if t.name == tool).inputSchema
        failures = []
        for tag, (tab_kind, required_only) in enumerate((("int", False), ("str", True))):
            args = build_args(tool, schema, tab_kind, tab_values, f"{tool[:6]}{tag}", tmp_path, required_only)
            res = await s.call_tool(tool, args)
            text = etext(res)
            hit = [b for b in BAN if b in text.lower()]
            if hit:
                failures.append(f"{json.dumps(args)} -> {hit}: {text[:300]}")
    assert not failures, "\n".join(failures)


# ---------------------------------------------------------------- (4) wrong types are rejected by the schema layer

WRONG = [
    ("read_transcript", {"offset": "abc"}), ("read_transcript", {"limit": "abc"}),
    ("read_transcript", {"offset": 2.5}), ("read_transcript", {"offset": [1]}),
    ("read_transcript", {"include_tools": "maybe"}), ("read_transcript", {"include_tools": [True]}),
    ("read_transcript", {"include_cleared": "maybe"}), ("read_transcript", {"search": 5}),
    ("read_transcript", {"tab": [1]}), ("read_tab", {"tab": {"a": 1}}),
    ("read_tab", {"lines": "abc"}), ("load_handoff", {"offset": "abc"}),
    ("choose_option", {"n": "x"}), ("choose_option", {"n": 2.5}), ("choose_option", {"n": [1]}),
    ("choose_option", {"label": 5}),
    ("menu_submit", {"confirm": "maybe"}), ("menu_submit", {"confirm": [True]}), ("menu_next", {"direction": 5}),
    ("send_slash", {"command": "/help", "draft": "maybe"}), ("set_caveman_mode", {"draft": "perhaps"}),
    ("compact_chat", {"decisions": "not a list"}), ("compact_chat", {"decisions": [1, 2]}),
    ("compact_chat", {"decisions": {"a": "b"}}), ("compact_chat", {"bugs": "oops"}),
    ("compact_chat", {"open_items": [["nested"]]}),
]
GOOD_COMPACT = {"goal": "g", "decisions": ["d"], "open_items": ["o"], "tab_notes": ["t"], "bugs": ["b"], "recap": "r"}


@pytest.mark.parametrize("tool,bad", WRONG, ids=[f"{t}-{json.dumps(b)}" for t, b in WRONG])
async def test_wrong_type_is_rejected_by_the_schema_layer(tool, bad, live, fx, tmp_path):
    """A wrong-typed argument is an isError 'validation error' from the schema layer; the function never runs
    (no audit line written, no handoff file saved)."""
    base = dict(GOOD_COMPACT) if tool == "compact_chat" else {"tab": "tr"}
    before = audit_bytes()
    async with mcp(live) as s:
        res = await s.call_tool(tool, {**base, **bad})
    assert rejected_by_schema_layer(res), f"{tool} {bad} -> isError={res.isError}: {etext(res)[:300]}"
    assert audit_bytes() == before, "the tool body ran (it wrote an audit line)"
    assert not (tmp_path / "summaries").exists() or not list((tmp_path / "summaries").iterdir())


async def test_numeric_strings_and_json_array_strings_are_coerced(live, fx, tmux_env, keylog):
    """Decision (FastMCP lax pydantic): '20' for an int parameter is accepted as 20; so is a JSON-array string
    for a list[str] parameter. Strings that do not parse are rejected (previous test)."""
    perm = tmux_env.claude("perm", "--permission", "--keylog", str(keylog))
    async with mcp(live) as s:
        page = await s.call_tool("read_transcript", {"tab": "tr", "offset": "1", "limit": "3"})
        lines = await s.call_tool("read_tab", {"tab": "tr", "lines": "4"})
        chosen = await s.call_tool("choose_option", {"tab": "perm", "n": "2"})
        saved = await s.call_tool("compact_chat", {**GOOD_COMPACT, "decisions": '["from a json string"]'})
    assert not page.isError, etext(page)
    p = parse(page)
    assert [m["n"] for m in p["messages"]] == [1, 2, 3] and p["offset"] == 1
    assert not lines.isError
    assert not chosen.isError, etext(chosen)
    tmux_env.wait_for(perm, "permission: always")
    assert "2" in [k.get("text") for k in read_keylog(keylog)]
    assert not saved.isError, etext(saved)
    md = Path(parse(saved)["path"]).read_text()
    assert "from a json string" in md


async def test_tab_accepts_an_index_or_a_name(live, fx):
    """tab is int | str: the window index as a JSON int, as a numeric string, or the name; same tab each time."""
    async with mcp(live) as s:
        outs = [await s.call_tool("tab_status", {"tab": t}) for t in (fx.index, str(fx.index), "tr")]
    assert not any(o.isError for o in outs), [etext(o) for o in outs]
    assert parse(outs[0]) == parse(outs[1]) == parse(outs[2])


# ---------------------------------------------------------------- (5) regression for the reported failure

async def test_read_transcript_with_json_ints_over_mcp(live, fx):
    """The reported call: read_transcript(tab, offset=0, limit=20) and offset=-5, as JSON ints, return pages."""
    async with mcp(live) as s:
        tool = next(t for t in (await s.list_tools()).tools if t.name == "read_transcript")
        types = {k: kinds(v) for k, v in tool.inputSchema["properties"].items()}
        first = await s.call_tool("read_transcript", {"tab": "tr", "offset": 0, "limit": 20})
        tail = await s.call_tool("read_transcript", {"tab": "tr", "offset": -5})
        by_index = await s.call_tool("read_transcript", {"tab": fx.index, "offset": 0, "limit": 20})
    assert types["offset"] == types["limit"] == frozenset({"integer"}), types  # what the connector reads
    assert not first.isError, etext(first)
    assert not tail.isError, etext(tail)
    assert not by_index.isError, etext(by_index)
    a, b = parse(first), parse(tail)
    assert a["total"] == 7 and [m["n"] for m in a["messages"]] == list(range(7))
    assert [m["n"] for m in b["messages"]] == [2, 3, 4, 5, 6] and b["offset"] == 2
    assert parse(by_index)["messages"] == a["messages"]


async def test_include_tools_json_booleans_over_mcp(live, fx):
    """include_tools true shows the tool entry, false hides it, as JSON booleans."""
    async with mcp(live) as s:
        on = await s.call_tool("read_transcript", {"tab": "tr", "include_tools": True, "limit": 20})
        off = await s.call_tool("read_transcript", {"tab": "tr", "include_tools": False, "limit": 20})
    assert not on.isError and not off.isError
    assert TOOLMARK in parse(on)["text"] and parse(on)["total"] == 8
    assert TOOLMARK not in parse(off)["text"] and parse(off)["total"] == 7


async def test_string_false_is_never_treated_as_true(live, fx):
    """Pinned: include_tools='false' is either rejected or behaves as false. Before the fix the string was truthy."""
    async with mcp(live) as s:
        res = await s.call_tool("read_transcript", {"tab": "tr", "include_tools": "false", "limit": 20})
    if res.isError:
        assert rejected_by_schema_layer(res), etext(res)
    else:
        assert TOOLMARK not in parse(res)["text"] and parse(res)["total"] == 7


async def test_choose_option_n_over_mcp_on_a_permission_prompt(live, tmux_env, keylog):
    """choose_option(tab, n=2) as a JSON int on a permission prompt pane presses 2."""
    perm = tmux_env.claude("perm", "--permission", "--keylog", str(keylog))
    async with mcp(live) as s:
        tool = next(t for t in (await s.list_tools()).tools if t.name == "choose_option")
        res = await s.call_tool("choose_option", {"tab": "perm", "n": 2})
    assert "string" not in kinds(tool.inputSchema["properties"]["n"])
    assert not res.isError, etext(res)
    assert parse(res) == {"option": 2}
    tmux_env.wait_for(perm, "permission: always")
    assert "2" in [k.get("text") for k in read_keylog(keylog)]


async def test_menu_submit_confirm_false_over_mcp_does_not_submit(live, tmux_env):
    """menu_submit(tab, confirm=false) as a JSON bool returns the review text and submits nothing; so does the
    string 'false' (coerced to false, or rejected, never true)."""
    t = tmux_env.claude("m", "--menu", "--menu-tab", "1")
    async with mcp(live) as s:
        await s.call_tool("choose_option", {"tab": "m", "n": 1})
        res = await s.call_tool("menu_submit", {"tab": "m", "confirm": False})
        again = await s.call_tool("menu_submit", {"tab": "m", "confirm": "false"})
    assert not res.isError, etext(res)
    assert "Review your answers" in json.dumps(parse(res))
    assert "got-menu" not in tmux_env.text(t)
    assert rejected_by_schema_layer(again) or not again.isError, etext(again)
    assert "got-menu" not in tmux_env.text(t), "the string 'false' submitted the menu"


async def test_menu_submit_confirm_true_over_mcp_submits(live, tmux_env):
    """The other half: confirm=true as a JSON bool submits."""
    t = tmux_env.claude("m", "--menu", "--menu-tab", "1")
    async with mcp(live) as s:
        await s.call_tool("choose_option", {"tab": "m", "n": 1})
        res = await s.call_tool("menu_submit", {"tab": "m", "confirm": True})
    assert not res.isError, etext(res)
    tmux_env.wait_for(t, "got-menu")


async def test_compact_chat_lists_over_mcp(live):
    """compact_chat with real JSON arrays saves a file with every item."""
    async with mcp(live) as s:
        res = await s.call_tool("compact_chat", {**GOOD_COMPACT, "decisions": ["alpha", "beta"]})
    assert not res.isError, etext(res)
    md = Path(parse(res)["path"]).read_text()
    assert "alpha" in md and "beta" in md


# ---------------------------------------------------------------- (6) direct Python calls stay strict

async def test_direct_calls_stay_strict(tmux_env, claude_home, keylog):
    """The tools' own validators are unchanged: no coercion inside the functions, so a direct call with a
    string where an int/bool/list belongs still raises ClarvisError (the schema layer, not the tool, coerces)."""
    perm = tmux_env.claude("perm", "--permission", "--keylog", str(keylog))
    plain = tmux_env.claude("plain")
    with pytest.raises(ClarvisError, match="integer"):
        await transcript.read_transcript(0, offset="0")
    with pytest.raises(ClarvisError, match="integer"):
        await transcript.read_transcript(0, limit=True)
    with pytest.raises(ClarvisError, match="1, 2 or 3"):
        await A.choose_option(perm.index, n="2")
    assert read_keylog(keylog) == []
    with pytest.raises(ClarvisError, match="true or false"):
        await A.menu_submit(plain.index, confirm="false")
    with pytest.raises(ClarvisError, match="list of strings"):
        await handoff.compact_chat("g", "not a list", [], [], [], "r")
    with pytest.raises(ClarvisError, match="integer"):
        handoff.load_handoff(offset="0")
