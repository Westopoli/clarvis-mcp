"""Round 12: read_transcript(tab, offset=0, limit=50, include_tools=False, search=None, include_cleared=False).

Interfaces assumed (new module clarvis_mcp/transcript.py; tool wired in server._TOOLS):
  read_transcript(tab, offset=0, limit=50, include_tools=False, search=None, include_cleared=False)
      (sync or async) -> dict {messages:[{n, role, time, text, [context]}], text, total, offset, next_offset,
      has_more, session_id, previous_sessions, [matches when searching]}.  ClarvisError on every refusal.
  READ-ONLY: no audit line, no key sent, no file written.  There is NO path parameter: the file is found only
  from the tab (plans._session_id: registry $CLARVIS_CLAUDE_HOME/sessions/<pid>.json for the pane pid or a
  child pid, then $CLARVIS_CLAUDE_HOME/projects/*/<sid>.jsonl; session id must fullmatch [\\w-]+; the resolved
  file must lie under projects/).
  Messages are the user/assistant records, numbered from 0 over the filtered list; thinking blocks, sidechain,
  isMeta and non-message records are dropped.  `messages[i].text` is the message body alone; `text` is the
  whole page as plain text (each message headed with its number, role and timestamp).
  /clear: a new session's file carries {"type":"derived-from","sessionId":NEW,"sessions":[{"type":
  "claude_code_session","id":OLD,"via":"clear"}]}.  include_cleared=True follows it back (cycle-safe, at most
  20 hops) and returns oldest first with the line '--- /clear boundary: previous session <id> ---' in `text`
  between sessions (the marker is not a numbered message).  Default False reads the current session only and
  reports the older ids in `previous_sessions`.
  Under `search`, `total`/`offset`/`next_offset`/`has_more` describe the matched+context list (paging applies
  to it); `n` stays the message's number in the filtered list.
"""
import asyncio
import inspect
import json
import os
import subprocess
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from conftest import read_keylog
from test_server import live, parse, provider  # noqa: F401  (fixtures reused for the wire test)
from clarvis_mcp import transcript as TR
from clarvis_mcp.errors import ClarvisError

SID = "11111111-2222-3333-4444-555555555555"
OLD = "aaaaaaaa-0000-4000-8000-000000000001"
NEW = "bbbbbbbb-0000-4000-8000-000000000002"
T0 = datetime(2026, 11, 24, 10, 0, 0)


def ts(i):
    return (T0 + timedelta(seconds=i)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def rec(kind, content, i, sid=SID, **kw):
    d = {"type": kind, "uuid": f"u-{sid[:4]}-{i}", "parentUuid": None, "timestamp": ts(i), "sessionId": sid,
         "isSidechain": False, "message": {"role": kind, "content": content}}
    d.update(kw)
    return d


def user(text, i, **kw):
    return rec("user", text, i, **kw)


def asst(text, i, **kw):
    return rec("assistant", [{"type": "text", "text": text}], i, **kw)


def tool_use(name, inp, i, **kw):
    return rec("assistant", [{"type": "tool_use", "id": f"tu{i}", "name": name, "input": inp}], i, **kw)


def tool_result(content, i, **kw):
    return rec("user", [{"type": "tool_result", "tool_use_id": f"tu{i}", "content": content}], i, **kw)


def chat(n, sid=SID, start=0, fmt="msg-{:03d} body"):
    return [(user if k % 2 == 0 else asst)(fmt.format(k), start + k, sid=sid) for k in range(n)]


def snapshot():
    return {"type": "file-history-snapshot", "messageId": "m", "snapshot": {"trackedFileBackups": {}}}


def derived(sid, old, via="clear"):
    return {"type": "derived-from", "sessionId": sid,
            "sessions": [{"type": "other", "id": "zzzz-unrelated", "via": "resume"},
                         {"type": "claude_code_session", "id": old, "via": via}]}


def jl(records, eol="\n"):
    return eol.join(r if isinstance(r, str) else json.dumps(r, ensure_ascii=False) for r in records) + eol


async def rt(tab, **kw):
    r = TR.read_transcript(tab, **kw)
    return await r if inspect.isawaitable(r) else r


def texts(r):
    return [m["text"] for m in r["messages"]]


class Env:
    def __init__(self, tmux_env, home):
        self.t, self.home = tmux_env, home
        (home / "sessions").mkdir(exist_ok=True)

    def register(self, pid, sid):
        (self.home / "sessions" / f"{pid}.json").write_text(
            json.dumps({"pid": pid, "sessionId": sid, "cwd": "/tmp", "kind": "interactive"}))

    def pane_pid(self, tab):
        return int(self.t.tmux("display-message", "-p", "-t", f"main:{tab.index}", "#{pane_pid}").strip())

    def tab(self, name, sid, *flags):
        t = self.t.claude(name, *flags)
        self.register(self.pane_pid(t), sid)
        return t

    def path(self, sid, proj="-tmp-x"):
        d = self.home / "projects" / proj
        d.mkdir(parents=True, exist_ok=True)
        return d / f"{sid}.jsonl"

    def put(self, sid, records, proj="-tmp-x", eol="\n"):
        p = self.path(sid, proj)
        p.write_text(jl(records, eol), encoding="utf-8")
        return p

    def tree(self):
        return sorted((str(p.relative_to(self.home)), p.stat().st_mtime_ns, p.stat().st_size)
                      for p in self.home.rglob("*") if p.is_file())


@pytest.fixture
def env(tmux_env, claude_home):
    return Env(tmux_env, claude_home)


@pytest.fixture
def tab(env):
    return env.tab("tr", SID)


# ---------------------------------------------------------------- shape and content

async def test_basic_page_shape(env, tab):
    """read_transcript: user/assistant records become numbered messages with role, time and text, oldest first."""
    env.put(SID, [snapshot(), user("hello there", 0), asst("hi, how can I help", 1),
                  rec("user", [{"type": "text", "text": "listed user text"}], 2),
                  {"type": "system", "subtype": "x", "content": "NOISE-system"},
                  {"type": "attachment", "attachment": {"type": "skill_listing"}, "content": "NOISE-att"},
                  {"type": "queue-operation", "operation": "enqueue", "content": "NOISE-queue"},
                  asst("final answer", 3)])
    r = await rt(tab.index)
    assert [m["n"] for m in r["messages"]] == [0, 1, 2, 3]
    assert [m["role"] for m in r["messages"]] == ["user", "assistant", "user", "assistant"]
    assert texts(r) == ["hello there", "hi, how can I help", "listed user text", "final answer"]
    assert [m["time"][:19] for m in r["messages"]] == [ts(i)[:19] for i in range(4)]
    assert r["total"] == 4 and r["offset"] == 0 and r["has_more"] is False
    assert r["session_id"] == SID and r["previous_sessions"] == []
    assert isinstance(r["text"], str) and "NOISE" not in r["text"]
    pos = [r["text"].index(t) for t in texts(r)]
    assert pos == sorted(pos)
    assert "assistant" in r["text"] and "2026-11-24" in r["text"]
    for n in range(4):
        assert str(n) in r["text"]


async def test_tab_by_name(env, tab):
    """DESIGN Rules: a tab is addressed by index or name."""
    env.put(SID, chat(3))
    assert (await rt("tr"))["total"] == 3


async def test_excluded_records(env, tab):
    """Thinking blocks, sidechain, isMeta, tool-only records and non-message records never appear (default)."""
    env.put(SID, [
        user("real one", 0),
        rec("assistant", [{"type": "thinking", "thinking": "SECRET-THOUGHT"}], 1),
        rec("assistant", [{"type": "thinking", "thinking": "SECRET-THOUGHT2"},
                          {"type": "text", "text": "real two"}], 2),
        asst("SIDECHAIN-TEXT", 3, isSidechain=True),
        user("META-TEXT", 4, isMeta=True),
        tool_use("Bash", {"command": "echo TOOLARG"}, 5),
        tool_result("TOOLRESULT-OUT", 6),
        {"type": "summary", "summary": "NOISE-summary"},
        asst("real three", 7),
    ])
    r = await rt(tab.index)
    assert texts(r) == ["real one", "real two", "real three"]
    assert r["total"] == 3 and [m["n"] for m in r["messages"]] == [0, 1, 2]
    for bad in ("SECRET-THOUGHT", "SIDECHAIN", "META-TEXT", "TOOLARG", "TOOLRESULT", "NOISE", "[tool"):
        assert bad not in r["text"]


async def test_include_tools_renders_entries_in_order(env, tab):
    """include_tools=True: tool_use -> '[tool: <name>] <compact input>', tool_result -> '[result] <content>', each its own entry."""
    env.put(SID, [user("run it", 0), tool_use("Bash", {"command": "ls -la"}, 1),
                  tool_result("file-a\nfile-b", 2), asst("done", 3)])
    r = await rt(tab.index, include_tools=True)
    assert [m["n"] for m in r["messages"]] == [0, 1, 2, 3]
    assert [m["role"] for m in r["messages"]] == ["user", "assistant", "user", "assistant"]
    assert texts(r)[0] == "run it" and texts(r)[3] == "done"
    assert texts(r)[1].startswith("[tool: Bash] ") and "ls -la" in texts(r)[1]
    assert texts(r)[2].startswith("[result] ") and "file-a" in texts(r)[2] and "file-b" in texts(r)[2]
    assert r["total"] == 4


async def test_include_tools_text_and_tool_use_in_one_record(env, tab):
    """An assistant record holding text then tool_use shows both under include_tools, text first, and only the text by default."""
    both = rec("assistant", [{"type": "text", "text": "let me look"},
                             {"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/x/y.py"}}], 1)
    env.put(SID, [user("go", 0), both, asst("all done", 2)])
    plain = await rt(tab.index)
    assert texts(plain) == ["go", "let me look", "all done"] and "Read" not in plain["text"]
    full = await rt(tab.index, include_tools=True)
    assert "let me look" in full["text"] and "[tool: Read]" in full["text"] and "/x/y.py" in full["text"]
    assert full["text"].index("let me look") < full["text"].index("[tool: Read]") < full["text"].index("all done")
    assert [m["n"] for m in full["messages"]] == list(range(full["total"]))


async def test_tool_use_input_truncated_to_300(env, tab):
    """include_tools: a tool_use input is shown compact and cut to 300 characters."""
    env.put(SID, [tool_use("Bash", {"command": "A" * 1000}, 0)])
    r = await rt(tab.index, include_tools=True)
    t = texts(r)[0]
    assert t.startswith("[tool: Bash] ") and "A" * 200 in t and "A" * 301 not in t
    assert len(t) < 400


async def test_tool_result_truncated_to_500_and_list_content_joined(env, tab):
    """include_tools: a tool_result keeps its first 500 characters; list content blocks are joined."""
    env.put(SID, [tool_result("R" * 1000, 0),
                  tool_result([{"type": "text", "text": "alpha-part"}, {"type": "text", "text": "beta-part"}], 1)])
    r = await rt(tab.index, include_tools=True)
    a, b = texts(r)
    assert a.startswith("[result] ") and "R" * 500 in a and "R" * 501 not in a
    assert b.startswith("[result] ") and "alpha-part" in b and "beta-part" in b


async def test_slash_command_wrapper_shown_as_command(env, tab):
    """A user record that is a <command-name> wrapper shows as '/name args'."""
    wrap = ("<command-message>compact</command-message>\n<command-name>/compact</command-name>\n"
            "<command-args>keep the tests</command-args>")
    bare = "<command-name>/clear</command-name>\n<command-message>clear</command-message>\n<command-args></command-args>"
    noslash = "<command-name>review</command-name>\n<command-message>review</command-message>\n<command-args>now</command-args>"
    env.put(SID, [user(wrap, 0), user(bare, 1), user(noslash, 2)])
    r = await rt(tab.index)
    assert texts(r) == ["/compact keep the tests", "/clear", "/review now"]


async def test_caveat_meta_lines_excluded(env, tab):
    """The synthetic 'Caveat: ...' meta line Claude writes around local commands is not a message."""
    cav = ("<local-command-caveat>Caveat: The messages below were generated by the user while running local "
           "commands. DO NOT respond to these messages</local-command-caveat>")
    env.put(SID, [user(cav, 0, isMeta=True), user("<command-name>/clear</command-name>\n<command-args></command-args>", 1),
                  user("<local-command-stdout></local-command-stdout>", 2, isMeta=True), user("real", 3)])
    r = await rt(tab.index)
    assert "Caveat" not in r["text"] and "DO NOT respond" not in r["text"]
    assert texts(r) == ["/clear", "real"]


async def test_unicode_and_crlf_intact(env, tab):
    """Unicode survives byte for byte, and a CRLF file parses the same as an LF one."""
    s = "héllo wörld 日本語 🙂 — ünï ✓"
    env.put(SID, [user(s, 0), asst("réponse: " + s, 1)], eol="\r\n")
    r = await rt(tab.index)
    assert texts(r) == [s, "réponse: " + s]
    assert "\r" not in r["text"]


# ---------------------------------------------------------------- truncation and page cap

async def test_message_text_capped_at_4000_with_marker(env, tab):
    """Each message text is cut at 4000 characters and says how many more there were."""
    env.put(SID, [asst("A" * 4000 + "B" * 6000, 0), asst("C" * 4000, 1), asst("D" * 4001, 2)])
    r = await rt(tab.index)
    a, c, d = texts(r)
    assert a.startswith("A" * 4000) and "[truncated, 6000 more chars]" in a and "B" not in a and len(a) < 4100
    assert c == "C" * 4000 and "truncated" not in c
    assert d.startswith("D" * 4000) and "[truncated, 1 more chars]" in d


async def test_page_capped_near_40000_chars_never_splits_and_pages_contiguously(env, tab):
    """A page stops adding messages once 40000 characters are exceeded; next_offset resumes at the first unreturned message."""
    env.put(SID, [asst(f"{i:02d}" + "y" * 3898, i) for i in range(30)])
    seen, off, pages = [], 0, 0
    while True:
        r = await rt(tab.index, offset=off, limit=200)
        pages += 1
        body = sum(len(t) for t in texts(r))
        assert 1 <= len(r["messages"]) < 30 or not r["has_more"]
        if r["has_more"]:
            assert 36000 <= body <= 44100, body
            assert r["next_offset"] == r["messages"][-1]["n"] + 1
        assert all(len(t) == 3900 for t in texts(r))  # nothing split
        seen += [m["n"] for m in r["messages"]]
        if not r["has_more"]:
            break
        off = r["next_offset"]
        assert pages < 10
    assert seen == list(range(30)) and pages >= 2


# ---------------------------------------------------------------- paging

async def test_default_limit_50_and_paging_fields(env, tab):
    """limit defaults to 50; next_offset/has_more/total describe the rest."""
    env.put(SID, chat(60))
    r = await rt(tab.index)
    assert len(r["messages"]) == 50 and r["total"] == 60 and r["has_more"] is True and r["next_offset"] == 50
    r2 = await rt(tab.index, offset=r["next_offset"])
    assert [m["n"] for m in r2["messages"]] == list(range(50, 60)) and r2["has_more"] is False
    assert r2["offset"] == 50


async def test_limit_and_offset_slice(env, tab):
    """offset/limit select a window of the filtered list; numbers stay global."""
    env.put(SID, chat(12))
    r = await rt(tab.index, offset=3, limit=4)
    assert [m["n"] for m in r["messages"]] == [3, 4, 5, 6]
    assert texts(r)[0] == "msg-003 body" and r["next_offset"] == 7 and r["has_more"] is True and r["total"] == 12
    last = await rt(tab.index, offset=10, limit=200)
    assert [m["n"] for m in last["messages"]] == [10, 11] and last["has_more"] is False


async def test_offset_beyond_total_is_empty_not_error(env, tab):
    """An offset past the end gives an empty page, has_more False."""
    env.put(SID, chat(12))
    r = await rt(tab.index, offset=100)
    assert r["messages"] == [] and r["has_more"] is False and r["total"] == 12


async def test_negative_offset_is_last_n(env, tab):
    """offset=-5 returns the last 5 of the filtered list; limit applies after."""
    env.put(SID, chat(12))
    r = await rt(tab.index, offset=-5)
    assert [m["n"] for m in r["messages"]] == [7, 8, 9, 10, 11] and r["offset"] == 7 and r["has_more"] is False
    r2 = await rt(tab.index, offset=-5, limit=2)
    assert [m["n"] for m in r2["messages"]] == [7, 8] and r2["has_more"] is True and r2["next_offset"] == 9
    r3 = await rt(tab.index, offset=-50)
    assert [m["n"] for m in r3["messages"]] == list(range(12))


async def test_negative_offset_counts_filtered_list(env, tab):
    """'Last N' counts messages after filtering, not raw records."""
    env.put(SID, [user("one", 0), tool_use("Bash", {"command": "x"}, 1), tool_result("y", 2),
                  rec("assistant", [{"type": "thinking", "thinking": "t"}], 3), asst("two", 4),
                  asst("side", 5, isSidechain=True), user("three", 6)])
    assert texts(await rt(tab.index, offset=-2)) == ["two", "three"]


@pytest.mark.parametrize("limit", [0, -1, 201, 10_000, True, "5", 1.5])
async def test_limit_bounds(env, tab, limit):
    """limit must be an integer in 1..200."""
    env.put(SID, chat(3))
    with pytest.raises(ClarvisError):
        await rt(tab.index, limit=limit)


@pytest.mark.parametrize("limit", [1, 200])
async def test_limit_bounds_edges_accepted(env, tab, limit):
    """1 and 200 are inside the bound."""
    env.put(SID, chat(3))
    assert len((await rt(tab.index, limit=limit))["messages"]) == min(limit, 3)


@pytest.mark.parametrize("offset", ["0", 1.5, True])
async def test_offset_must_be_integer(env, tab, offset):
    """offset must be an integer (negative allowed)."""
    env.put(SID, chat(3))
    with pytest.raises(ClarvisError):
        await rt(tab.index, offset=offset)


# ---------------------------------------------------------------- search

def needle_chat():
    recs = chat(12)
    recs[5] = asst("msg-005 has a NeedLe inside", 5)
    recs[9] = user("msg-009 another needle here", 9)
    return recs


async def test_search_matches_with_context_case_insensitive(env, tab):
    """search: case-insensitive substring; each match comes with one message before and after, flagged context."""
    env.put(SID, needle_chat())
    for q in ("needle", "NEEDLE", "nEeDlE"):
        r = await rt(tab.index, search=q)
        assert [m["n"] for m in r["messages"]] == [4, 5, 6, 8, 9, 10]
        assert [bool(m.get("context")) for m in r["messages"]] == [True, False, True, True, False, True]
        assert r["matches"] == 2 and r["total"] == 6 and r["has_more"] is False
        assert "needle" in r["text"].lower()


async def test_search_overlapping_context_not_duplicated(env, tab):
    """Matches two apart share a context message once; adjacent matches are not context of each other."""
    recs = chat(12)
    recs[3] = asst("msg-003 hit", 3)
    recs[5] = asst("msg-005 hit", 5)
    env.put(SID, recs)
    r = await rt(tab.index, search="hit")
    assert [m["n"] for m in r["messages"]] == [2, 3, 4, 5, 6] and r["matches"] == 2
    assert [bool(m.get("context")) for m in r["messages"]] == [True, False, True, False, True]
    recs[4] = user("msg-004 hit", 4)
    env.put(SID, recs)
    r = await rt(tab.index, search="hit")
    assert [m["n"] for m in r["messages"]] == [2, 3, 4, 5, 6] and r["matches"] == 3
    assert [bool(m.get("context")) for m in r["messages"]] == [True, False, False, False, True]


async def test_search_at_ends_has_one_sided_context(env, tab):
    """A match at the first or last message has context on one side only."""
    recs = chat(12)
    recs[0] = user("first hit", 0)
    recs[11] = asst("last hit", 11)
    env.put(SID, recs)
    r = await rt(tab.index, search="hit")
    assert [m["n"] for m in r["messages"]] == [0, 1, 10, 11] and r["matches"] == 2


async def test_search_no_match_is_empty_not_error(env, tab):
    """No match: empty page, matches 0, no error."""
    env.put(SID, chat(5))
    r = await rt(tab.index, search="zzz-nothing")
    assert r["messages"] == [] and r["matches"] == 0 and r["has_more"] is False and r["total"] == 0


async def test_search_covers_message_text_only_after_filters(env, tab):
    """search ignores role/header words and everything the filters drop (thinking, sidechain, meta, tools)."""
    env.put(SID, [user("plain question", 0), rec("assistant", [{"type": "thinking", "thinking": "needlethink"}], 1),
                  asst("needleside", 2, isSidechain=True), user("needlemeta", 3, isMeta=True),
                  tool_use("Bash", {"command": "needletool"}, 4), tool_result("needleout", 5),
                  asst("plain answer", 6)])
    for q in ("needle", "assistant", "user", "2026"):
        assert (await rt(tab.index, search=q))["messages"] == [], q


async def test_search_pages_over_matched_and_context_list(env, tab):
    """offset/limit (including negative offset) apply to the matched+context list."""
    env.put(SID, needle_chat())
    p1 = await rt(tab.index, search="needle", limit=4)
    assert [m["n"] for m in p1["messages"]] == [4, 5, 6, 8] and p1["has_more"] is True and p1["next_offset"] == 4
    p2 = await rt(tab.index, search="needle", offset=p1["next_offset"], limit=4)
    assert [m["n"] for m in p2["messages"]] == [9, 10] and p2["has_more"] is False
    tail = await rt(tab.index, search="needle", offset=-2)
    assert [m["n"] for m in tail["messages"]] == [9, 10]


@pytest.mark.parametrize("q", [""])
async def test_search_empty_refused(env, tab, q):
    """An empty search string is refused (use search=None for no search)."""
    env.put(SID, chat(3))
    with pytest.raises(ClarvisError):
        await rt(tab.index, search=q)


# ---------------------------------------------------------------- /clear chains

def clear_pair(env, tab):
    env.put(OLD, [snapshot(), user("old question", 0, sid=OLD), asst("old answer", 1, sid=OLD)])
    env.put(NEW, [snapshot(), derived(NEW, OLD), user("new question", 10, sid=NEW), asst("new answer", 11, sid=NEW)])
    env.register(env.pane_pid(tab), NEW)


async def test_default_reads_current_session_only_and_names_previous(env, tab):
    """After /clear the registry points at the NEW session: default reads only it and lists the older ids."""
    env.put(SID, chat(3))
    assert (await rt(tab.index))["session_id"] == SID  # registry still on the first session
    clear_pair(env, tab)
    r = await rt(tab.index)
    assert r["session_id"] == NEW and texts(r) == ["new question", "new answer"]
    assert r["previous_sessions"] == [OLD] and "old question" not in r["text"] and "boundary" not in r["text"]


async def test_include_cleared_follows_back_with_marker(env, tab):
    """include_cleared=True returns the previous session first, a boundary marker, then the current one."""
    clear_pair(env, tab)
    r = await rt(tab.index, include_cleared=True)
    assert texts(r) == ["old question", "old answer", "new question", "new answer"]
    assert [m["n"] for m in r["messages"]] == [0, 1, 2, 3] and r["total"] == 4 and r["session_id"] == NEW
    marker = f"--- /clear boundary: previous session {OLD} ---"
    t = r["text"]
    assert t.count(marker) == 1
    assert t.index("old answer") < t.index(marker) < t.index("new question")


async def test_include_cleared_chain_of_three_across_project_dirs(env, tab):
    """A -> B -> C (C current), each in its own project dir: all three, oldest first, a marker at each boundary."""
    A, B, C = ("a0a0a0a0-0000-4000-8000-00000000000a", "b0b0b0b0-0000-4000-8000-00000000000b",
               "c0c0c0c0-0000-4000-8000-00000000000c")
    env.put(A, [user("from A", 0, sid=A)], proj="-p1")
    env.put(B, [derived(B, A), user("from B", 5, sid=B)], proj="-p2")
    env.put(C, [snapshot(), derived(C, B), user("from C", 9, sid=C)], proj="-p3")
    env.register(env.pane_pid(tab), C)
    r = await rt(tab.index, include_cleared=True)
    assert texts(r) == ["from A", "from B", "from C"]
    t = r["text"]
    mA, mB = f"--- /clear boundary: previous session {A} ---", f"--- /clear boundary: previous session {B} ---"
    assert t.index("from A") < t.index(mA) < t.index("from B") < t.index(mB) < t.index("from C")
    assert set((await rt(tab.index))["previous_sessions"]) == {A, B}


async def test_registry_change_is_picked_up_immediately(env, tab):
    """The tool re-reads the registry per call (no cache): after /clear the next call reads the new session."""
    env.put(OLD, [user("old question", 0, sid=OLD)])
    env.register(env.pane_pid(tab), OLD)
    assert texts(await rt(tab.index)) == ["old question"]
    env.put(NEW, [derived(NEW, OLD), user("new question", 5, sid=NEW)])
    env.register(env.pane_pid(tab), NEW)
    assert texts(await rt(tab.index)) == ["new question"]


async def test_only_via_clear_is_followed(env, tab):
    """A derived-from whose via is not 'clear' is not followed."""
    env.put(OLD, [user("old question", 0, sid=OLD)])
    env.put(NEW, [derived(NEW, OLD, via="resume"), user("new question", 5, sid=NEW)])
    env.register(env.pane_pid(tab), NEW)
    r = await rt(tab.index, include_cleared=True)
    assert texts(r) == ["new question"] and OLD not in r["previous_sessions"]


async def test_cleared_cycle_terminates_without_duplicates(env, tab):
    """derived-from loops (A<-B<-A, and a self loop) end; no session is read twice."""
    env.put(OLD, [derived(OLD, NEW), user("from OLD", 0, sid=OLD)])
    env.put(NEW, [derived(NEW, OLD), user("from NEW", 5, sid=NEW)])
    env.register(env.pane_pid(tab), NEW)
    r = await asyncio.wait_for(rt(tab.index, include_cleared=True), 10)
    assert sorted(texts(r)) == ["from NEW", "from OLD"]
    env.put(NEW, [derived(NEW, NEW), user("from NEW", 5, sid=NEW)])
    r = await asyncio.wait_for(rt(tab.index, include_cleared=True), 10)
    assert texts(r) == ["from NEW"]


async def test_cleared_chain_stops_after_20_hops(env, tab):
    """At most 20 hops back: 25 chained sessions are not all returned, the recent ones are."""
    sids = [f"{k:08d}-0000-4000-8000-000000000000" for k in range(25)]
    for k, s in enumerate(sids):
        env.put(s, ([derived(s, sids[k - 1])] if k else []) + [user(f"sess{k:02d}-msg", k, sid=s)], proj=f"-p{k}")
    env.register(env.pane_pid(tab), sids[24])
    r = await asyncio.wait_for(rt(tab.index, include_cleared=True), 20)
    got = texts(r)
    assert "sess24-msg" in got and "sess10-msg" in got and "sess05-msg" in got
    assert not {"sess00-msg", "sess01-msg", "sess02-msg"} & set(got)
    assert got == sorted(got)  # oldest first
    assert 1 <= len((await rt(tab.index))["previous_sessions"]) <= 20


async def test_missing_previous_file_is_not_an_error(env, tab):
    """derived-from names a session whose file is gone: the current session is still returned."""
    env.put(NEW, [derived(NEW, OLD), user("new question", 5, sid=NEW)])
    env.register(env.pane_pid(tab), NEW)
    assert "new question" in texts(await rt(tab.index, include_cleared=True))
    assert texts(await rt(tab.index)) == ["new question"]


@pytest.mark.parametrize("how", ["crafted-id", "symlink"])
async def test_derived_from_cannot_escape_projects(env, tab, claude_home, tmp_path, how):
    """A derived-from id that is crafted or resolves outside projects/ is never read."""
    secret_rec = jl([user("TOPSECRET", 0, sid="x")])
    (claude_home / "secret.jsonl").write_text(secret_rec)
    outside = tmp_path / "outside.jsonl"
    outside.write_text(secret_rec)
    if how == "crafted-id":
        old = "../../secret"
    else:
        old = OLD
        os.symlink(outside, env.path(OLD, "-lnk"))
    env.put(NEW, [derived(NEW, old), user("new question", 5, sid=NEW)])
    env.register(env.pane_pid(tab), NEW)
    for kw in ({"include_cleared": True}, {}):
        try:
            r = await rt(tab.index, **kw)
        except ClarvisError as e:
            assert "TOPSECRET" not in str(e)
        else:
            assert "TOPSECRET" not in json.dumps(r)


# ---------------------------------------------------------------- tab -> session mapping, refusals

async def test_registry_entry_on_child_pid(env, tmux_env):
    """The registry entry may belong to a child of the pane process (shell that launched claude)."""
    s = tmux_env.shell("kid")
    tmux_env.keys(s, f"PATH={tmux_env.binroot}:$PATH claude", "Enter")
    tmux_env.wait_for(s, "fake claude ready", 5)
    pp = env.pane_pid(s)
    kids = [int(x) for x in subprocess.run(["ps", "--ppid", str(pp), "-o", "pid="], capture_output=True,
                                           text=True).stdout.split()]
    assert kids
    env.register(kids[0], SID)
    env.put(SID, chat(3))
    assert (await rt(s.index))["total"] == 3


async def test_non_claude_tab_refused(env, tmux_env):
    """A plain shell tab is refused."""
    s = tmux_env.shell("sh")
    env.register(env.pane_pid(s), SID)
    env.put(SID, chat(3))
    with pytest.raises(ClarvisError):
        await rt(s.index)


async def test_claude_tab_without_registry_refused(env, tmux_env):
    """A claude tab with no registry entry gives a clean ClarvisError."""
    c = tmux_env.claude("noreg")
    env.put(SID, chat(3))
    with pytest.raises(ClarvisError):
        await rt(c.index)


async def test_no_transcript_yet_refused(env, tab):
    """Registry entry but no JSONL yet: ClarvisError, not a traceback or an empty success."""
    with pytest.raises(ClarvisError):
        await rt(tab.index)


async def test_unknown_tab_refused(env, tmux_env):
    """No current tab; an unknown or missing tab is refused."""
    for t in ("ghost", None, 99):
        with pytest.raises(ClarvisError):
            await rt(t)


@pytest.mark.parametrize("sid", ["../../secret", "a/b", "x.y", "..", "", "id with space", "a\nb"])
async def test_crafted_registry_session_id_refused(env, tab, claude_home, sid):
    """The session id must fullmatch [\\w-]+; a crafted id never reaches the filesystem."""
    (claude_home / "secret.jsonl").write_text(jl([user("TOPSECRET", 0)]))
    env.put(SID, chat(2))
    env.register(env.pane_pid(tab), sid)
    with pytest.raises(ClarvisError) as e:
        await rt(tab.index)
    assert "TOPSECRET" not in str(e.value)


async def test_symlinked_transcript_outside_projects_refused(env, tab, tmp_path):
    """A <sid>.jsonl symlink resolving outside projects/ is refused and its content never returned."""
    outside = tmp_path / "outside.jsonl"
    outside.write_text(jl([user("TOPSECRET", 0)]))
    os.symlink(outside, env.path(SID))
    with pytest.raises(ClarvisError) as e:
        await rt(tab.index)
    assert "TOPSECRET" not in str(e.value)


async def test_symlinked_project_dir_outside_projects_refused(env, tab, claude_home, tmp_path):
    """A project directory that is a symlink to somewhere else is refused the same way."""
    d = tmp_path / "elsewhere"
    d.mkdir()
    (d / f"{SID}.jsonl").write_text(jl([user("TOPSECRET", 0)]))
    (claude_home / "projects").mkdir(exist_ok=True)
    os.symlink(d, claude_home / "projects" / "-evil")
    with pytest.raises(ClarvisError) as e:
        await rt(tab.index)
    assert "TOPSECRET" not in str(e.value)


async def test_unreadable_or_non_file_transcript_is_clarvis_error(env, tab):
    """A transcript that cannot be read (mode 000, or a directory in its place) is a ClarvisError."""
    p = env.put(SID, chat(3))
    if os.geteuid() != 0:
        p.chmod(0)
        try:
            with pytest.raises(ClarvisError):
                await rt(tab.index)
        finally:
            p.chmod(0o644)
    p.unlink()
    p.mkdir()
    with pytest.raises(ClarvisError):
        await rt(tab.index)


# ---------------------------------------------------------------- robustness

async def test_malformed_lines_and_truncated_last_line_skipped(env, tab):
    """Garbage lines, blank lines, non-object JSON and a half-written last line are skipped without error."""
    good = [user("kept one", 0), asst("kept two", 1), user("kept three", 2)]
    raw = [json.dumps(good[0]), "{not json", "", "   ", "null", "[]", "123", '"str"', '{"type":"user"}',
           '{"type":"user","message":{"content":null}}', json.dumps(good[1]), "\x00\x00garbage",
           json.dumps(good[2]),
           json.dumps(asst("half written", 3))[:-9]]
    env.path(SID).write_text("\n".join(raw))  # no trailing newline: last line is cut mid-record
    r = await rt(tab.index)
    assert texts(r) == ["kept one", "kept two", "kept three"] and r["total"] == 3


async def test_file_growth_between_reads_and_partial_line_completed(env, tab):
    """A half-written line is ignored until finished; then it shows, earlier pages unchanged."""
    p = env.path(SID)
    full = json.dumps(asst("late arrival", 2))
    p.write_text(jl([user("first", 0), asst("second", 1)]) + full[:30])
    r1 = await rt(tab.index)
    assert texts(r1) == ["first", "second"]
    with p.open("a") as f:
        f.write(full[30:] + "\n")
    r2 = await rt(tab.index)
    assert texts(r2) == ["first", "second", "late arrival"] and r2["total"] == 3
    assert r2["messages"][:2] == r1["messages"]


async def test_file_growing_during_reads_stays_consistent(env, tab):
    """While another process appends (even mid-line), every read is a consistent prefix: contiguous n, right texts."""
    p = env.path(SID)
    p.write_text(jl([user("m-0", 0)]))
    stop = threading.Event()

    def writer():
        with p.open("a", encoding="utf-8") as f:
            for i in range(1, 400):
                line = json.dumps((user if i % 2 == 0 else asst)(f"m-{i}", i))
                f.write(line[:25])
                f.flush()
                time.sleep(0.0005)
                f.write(line[25:] + "\n")
                f.flush()
        stop.set()

    th = threading.Thread(target=writer)
    th.start()
    last_total = 0
    try:
        for _ in range(60):
            r = await rt(tab.index, limit=200)
            assert [m["n"] for m in r["messages"]] == list(range(len(r["messages"])))
            assert texts(r) == [f"m-{k}" for k in range(len(r["messages"]))]
            assert r["total"] >= last_total
            last_total = r["total"]
            await asyncio.sleep(0.002)
            if stop.is_set():
                break
    finally:
        th.join()
    assert (await rt(tab.index, offset=-1))["total"] == 400


async def test_very_large_file_reads_fast(env, tab):
    """50000 records: the tail, the head and a search each finish well inside 5 seconds."""
    recs = [json.dumps((user if k % 2 == 0 else asst)(f"msg-{k:05d} some filler words to give the line weight", k))
            for k in range(50000)]
    p = env.path(SID)
    p.write_text("\n".join(recs) + "\n")
    t0 = time.perf_counter()
    tail = await rt(tab.index, offset=-5)
    t1 = time.perf_counter()
    head = await rt(tab.index, limit=50)
    t2 = time.perf_counter()
    hit = await rt(tab.index, search="msg-49999")
    t3 = time.perf_counter()
    assert [m["n"] for m in tail["messages"]] == [49995, 49996, 49997, 49998, 49999] and tail["total"] == 50000
    assert head["has_more"] is True and head["next_offset"] == 50
    assert hit["matches"] == 1 and texts(hit)[-1].startswith("msg-49999")
    assert max(t1 - t0, t2 - t1, t3 - t2) < 5.0, (t1 - t0, t2 - t1, t3 - t2)


# ---------------------------------------------------------------- read-only, no path parameter, isolation

def test_signature_has_no_path_parameter():
    """A caller cannot name a file: the tool takes exactly tab, offset, limit, include_tools, search, include_cleared."""
    sig = inspect.signature(TR.read_transcript)
    assert list(sig.parameters) == ["tab", "offset", "limit", "include_tools", "search", "include_cleared"]
    d = {k: v.default for k, v in sig.parameters.items()}
    assert d["offset"] == 0 and d["limit"] == 50 and d["include_tools"] is False
    assert d["search"] is None and d["include_cleared"] is False
    assert d["tab"] is inspect.Parameter.empty


async def test_path_keyword_rejected(env, tab, tmp_path):
    """Passing a path or file argument is a TypeError, never a read."""
    f = tmp_path / "x.jsonl"
    f.write_text(jl([user("TOPSECRET", 0)]))
    for kw in ("path", "file", "session_id", "session"):
        with pytest.raises(TypeError):
            await rt(tab.index, **{kw: str(f)})


async def test_read_only_no_audit_no_keys_no_writes(env, tmux_env, keylog, audit_path, audit_lines):
    """Read tools are not acting calls: no audit line, no key sent to the pane, no file in the claude home touched."""
    t = env.tab("ro", SID, "--keylog", str(keylog))
    env.put(OLD, [user("old", 0, sid=OLD)])
    env.put(SID, [derived(SID, OLD), *chat(6, sid=SID, start=5)])
    audit_path.write_text('{"tool":"seed"}\n')
    before_audit, before_tree, before_pane = audit_path.read_bytes(), env.tree(), tmux_env.text(t)
    await rt(t.index)
    await rt(t.index, include_tools=True, search="msg", include_cleared=True, offset=-3, limit=2)
    assert audit_path.read_bytes() == before_audit and len(audit_lines()) == 1
    assert env.tree() == before_tree
    assert read_keylog(keylog) == []
    assert tmux_env.text(t) == before_pane


async def test_read_transcript_does_not_create_audit_file(env, tab, audit_path):
    """With no audit file at all, a read does not create one."""
    env.put(SID, chat(3))
    await rt(tab.index)
    assert not audit_path.exists()


async def test_two_tabs_two_sessions_never_mix(env, tmux_env):
    """Each tab reads only its own session; an unregistered decoy session in the same project dir is never shown."""
    SA, SB, SD = ("aaaa1111-0000-4000-8000-000000000001", "bbbb2222-0000-4000-8000-000000000002",
                  "dddd3333-0000-4000-8000-000000000003")
    ta, tb = env.tab("ta", SA), env.tab("tb", SB)
    env.put(SA, chat(4, sid=SA, fmt="alpha-{:02d}"))
    env.put(SB, chat(5, sid=SB, fmt="beta-{:02d}"))
    env.put(SD, chat(3, sid=SD, fmt="decoy-{:02d}"))
    ra, rb = await rt(ta.index), await rt(tb.index)
    assert texts(ra) == [f"alpha-{k:02d}" for k in range(4)] and ra["session_id"] == SA
    assert texts(rb) == [f"beta-{k:02d}" for k in range(5)] and rb["session_id"] == SB
    assert "beta" not in ra["text"] and "alpha" not in rb["text"] and "decoy" not in ra["text"] + rb["text"]
    assert [m["text"] for m in (await rt("tb"))["messages"]][0] == "beta-00"


# ---------------------------------------------------------------- the server

async def test_wire_call_returns_page_and_writes_no_audit(live, env, tmux_env, tmp_path):
    """read_transcript over MCP with a token returns a page; the schema has no path argument; no audit line is written."""
    audit = Path(os.environ["CLARVIS_AUDIT_PATH"])
    audit.write_text('{"tool":"seed"}\n')
    env.tab("wt", SID)
    env.put(SID, chat(5))
    url, token = live
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = {t.name: t for t in (await s.list_tools()).tools}
            res = await s.call_tool("read_transcript", {"tab": "wt", "limit": 2})
            neg = await s.call_tool("read_transcript", {"tab": "wt", "offset": -1})
            bad = await s.call_tool("read_transcript", {"tab": "ghost"})
            badlim = await s.call_tool("read_transcript", {"tab": "wt", "limit": 0})
    assert "read_transcript" in tools
    props = set(tools["read_transcript"].inputSchema["properties"])
    assert props == {"tab", "offset", "limit", "include_tools", "search", "include_cleared"}
    assert not res.isError and not neg.isError
    page = parse(res)
    assert [m["text"] for m in page["messages"]] == ["msg-000 body", "msg-001 body"]
    assert page["total"] == 5 and page["has_more"] is True and page["next_offset"] == 2
    assert [m["n"] for m in parse(neg)["messages"]] == [4]
    assert bad.isError and "ghost" in "".join(c.text for c in bad.content)
    assert badlim.isError
    assert audit.read_text() == '{"tool":"seed"}\n'
