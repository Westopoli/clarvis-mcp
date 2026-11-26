"""Round 10: handoff tools (compact_chat, list_handoffs, load_handoff) and the audit `source` marker.

Interfaces assumed (new module clarvis_mcp/handoff.py; tools_act/audit gain `source`):
  handoff.compact_chat(goal, decisions, open_items, tab_notes, bugs, recap, source=None) -> async dict
      {"path","bytes","sections","recap"}; `sections` is the section count (5) or a 5-entry list/dict.
      Raises ClarvisError on any validation failure and then writes no file.
  handoff.list_handoffs() -> [{"name","bytes","modified"}] newest first (sync or async), only *.md.
  handoff.load_handoff(name="latest", offset=0, limit=8000) (sync or async)
      -> {"name","text","offset","next_offset","has_more","total"}, paged by characters.
  Env read at CALL time: CLARVIS_SUMMARIES_DIR (default ~/.local/state/clarvis-mcp/summaries),
      CLARVIS_PASSPHRASE_FILE (default ~/.config/clarvis-mcp/passphrase), CLARVIS_AUDIT_SOURCE (audit source
      override; default "local" for direct Python calls, MCP session id on the wire).
  Every audit line gains "source" (str). compact_chat writes ONE audit line (tool "compact_chat", source =
      the source it ran with) on success; list_handoffs/load_handoff write none. The facts block renders
      each audit line it quotes with at least that line's tool name. Section headings contain the titles in
      TITLES (any markdown level), once each, in order. Scrub rules apply to goal, recap and every item.
      Over the wire compact_chat's `source` is filled from the MCP session id by the server wrapper.
"""
from __future__ import annotations

import inspect
import json
import os
import re
import stat
import subprocess
import time
from pathlib import Path

import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from test_server import live, parse, provider  # noqa: F401  (fixtures reused for the wire test)
from clarvis_mcp import handoff, server
from clarvis_mcp import tools_act as A
from clarvis_mcp.errors import ClarvisError

PASS = "correct horse battery staple 7731"
TITLES = ["Goal and current state", "Decisions", "Open items and pending approvals",
          "What each tab is doing", "Known bugs", "Facts at save time"]
FIELDS = ["decisions", "open_items", "tab_notes", "bugs"]
TOKEN32 = "Ab3_dE-6gH1jK8mN0pQ4rS7tU9vW2xYz"[:32]
assert len(TOKEN32) == 32


async def acall(fn, *a, **k):
    r = fn(*a, **k)
    return await r if inspect.isawaitable(r) else r


def good(**over):
    kw = dict(goal="Ship the handoff tools", decisions=["use markdown files"],
              open_items=["approve the spec"], tab_notes=["tab 1 builds"], bugs=["none known"],
              recap="Saved the plan.")
    kw.update(over)
    return kw


def split_md(md: str):
    heads, body, cur = [], {}, None
    for line in md.splitlines():
        if line.startswith("#"):
            h = line.lstrip("#").strip().lower()
            t = next((t for t in TITLES if t.lower() in h), None)
            if t:
                heads.append(t)
                cur = t
                body[t] = []
                continue
        if cur:
            body[cur].append(line)
    return heads, {k: "\n".join(v) for k, v in body.items()}


def read_md(r) -> str:
    return Path(r["path"]).read_text(encoding="utf-8")


def write_audit(path: Path, *lines: dict) -> None:
    with path.open("a", encoding="utf-8") as f:
        for l in lines:
            f.write(json.dumps(l) + "\n")


def aline(tool, source=None, tab=1):
    l = {"tool": tool, "tab": tab, "args": {}, "result": {"ok": True}, "time": "2026-11-24T10:00:00+0000"}
    if source is not None:
        l["source"] = source
    return l


@pytest.fixture
def sumdir(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "state" / "summaries"  # does not exist yet
    pf = tmp_path / "passphrase"
    pf.write_text(PASS + "\n")
    monkeypatch.setenv("CLARVIS_SUMMARIES_DIR", str(d))
    monkeypatch.setenv("CLARVIS_PASSPHRASE_FILE", str(pf))
    monkeypatch.delenv("CLARVIS_AUDIT_SOURCE", raising=False)
    return d


@pytest.fixture
def chat(sumdir, tmux_env, audit_path) -> Path:
    """Summaries dir + a throwaway tmux server (the facts block reads the roster) + an audit file."""
    return sumdir


# ---------------------------------------------------------------- compact_chat: result, file, markdown

async def test_compact_returns_shape_and_writes_file(chat):
    """compact_chat returns {path,bytes,sections,recap}; the file is in the summaries dir and bytes is its size."""
    r = await handoff.compact_chat(**good())
    assert set(r) == {"path", "bytes", "sections", "recap"}
    p = Path(r["path"])
    assert p.is_absolute() and p.is_file() and p.parent.resolve() == chat.resolve()
    assert r["bytes"] == p.stat().st_size and r["recap"] == "Saved the plan."
    n = r["sections"]
    assert (n == 5) if isinstance(n, int) else len(n) == 5


async def test_markdown_has_five_sections_in_order_then_facts(chat):
    """compact_chat markdown: the five headed sections in order, then 'Facts at save time', each once."""
    md = read_md(await handoff.compact_chat(**good()))
    heads, _ = split_md(md)
    assert heads == TITLES


async def test_items_land_under_their_headings(chat):
    """Goal and each list's items appear under their own section, not elsewhere; multi-line items kept."""
    md = read_md(await handoff.compact_chat(**good(
        goal="GOALTEXT unique", decisions=["DEC one", "DEC two\nsecond line"], open_items=["OPEN one"],
        tab_notes=["TAB one"], bugs=["BUG one"])))
    _, body = split_md(md)
    assert "GOALTEXT unique" in body["Goal and current state"]
    assert "DEC one" in body["Decisions"] and "DEC two" in body["Decisions"] and "second line" in body["Decisions"]
    assert "OPEN one" in body["Open items and pending approvals"]
    assert "TAB one" in body["What each tab is doing"]
    assert "BUG one" in body["Known bugs"]
    for title, marker in [("Decisions", "OPEN one"), ("Known bugs", "TAB one"), ("What each tab is doing", "DEC one")]:
        assert marker not in body[title]


async def test_empty_lists_are_allowed(chat):
    """Empty section lists save fine; all headings still present."""
    md = read_md(await handoff.compact_chat(**good(decisions=[], open_items=[], tab_notes=[], bugs=[])))
    assert split_md(md)[0] == TITLES


# ---------------------------------------------------------------- permissions, location, names

async def test_dir_0700_file_0600_even_with_open_umask(chat):
    """Summaries dir is created 0700 and files 0600 regardless of umask."""
    old = os.umask(0)
    try:
        r = await handoff.compact_chat(**good())
    finally:
        os.umask(old)
    assert stat.S_IMODE(chat.stat().st_mode) == 0o700
    assert stat.S_IMODE(Path(r["path"]).stat().st_mode) == 0o600


async def test_default_dir_is_under_home(tmp_path, monkeypatch, tmux_env, audit_path):
    """With CLARVIS_SUMMARIES_DIR unset the default is ~/.local/state/clarvis-mcp/summaries; passphrase default
    is ~/.config/clarvis-mcp/passphrase (and is scrubbed from items)."""
    home = tmp_path / "home"
    (home / ".config" / "clarvis-mcp").mkdir(parents=True)
    (home / ".config" / "clarvis-mcp" / "passphrase").write_text(PASS + "\n")
    monkeypatch.setenv("HOME", str(home))
    for k in ("CLARVIS_CONFIG_DIR", "CLARVIS_STATE_DIR", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(k, raising=False)  # the HOME defaults apply only when no dir override is set
    monkeypatch.delenv("CLARVIS_SUMMARIES_DIR", raising=False)
    monkeypatch.delenv("CLARVIS_PASSPHRASE_FILE", raising=False)
    monkeypatch.delenv("CLARVIS_AUDIT_SOURCE", raising=False)
    r = await handoff.compact_chat(**good())
    assert Path(r["path"]).parent == home / ".local" / "state" / "clarvis-mcp" / "summaries"
    with pytest.raises(ClarvisError):
        await handoff.compact_chat(**good(decisions=[f"the passphrase is {PASS}"]))


async def test_filename_has_date_minute_and_ascii_slug(chat):
    """Name is YYYY-MM-DD-HHMM-<slug>.md, slug ascii and at most 40 chars."""
    r = await handoff.compact_chat(**good(
        goal="  Refactor the Sync Engine: Phase 2 / résumé & NAÏVE plan with a very long title that goes on  "))
    name = Path(r["path"]).name
    m = re.fullmatch(r"(\d{4}-\d{2}-\d{2}-\d{4})-([A-Za-z0-9_-]+)\.md", name)
    assert m, name
    assert len(m.group(2)) <= 40 and name.isascii() and "refactor" in m.group(2).lower()


async def test_non_ascii_goal_still_saves_with_ascii_name(chat):
    """A goal with no ascii letters still saves; the file name stays ascii."""
    r = await handoff.compact_chat(**good(goal="日本語の計画"))
    name = Path(r["path"]).name
    assert name.isascii() and re.fullmatch(r"\d{4}-\d{2}-\d{2}-\d{4}-.*\.md", name)


async def test_same_minute_same_slug_gets_suffixes_and_never_overwrites(chat):
    """Same-minute same-slug saves: base, -2, -3; every earlier file keeps its own content."""
    prefix = "shared prefix words " * 3  # 60 chars: slug (<=40) identical for all three
    tails = ["tail-one", "tail-two", "tail-three"]
    results = [await handoff.compact_chat(**good(goal=prefix + t)) for t in tails]
    names = [Path(r["path"]).name for r in results]
    assert len(set(names)) == 3
    groups: dict[str, list[int]] = {}
    for i, n in enumerate(names):
        groups.setdefault(n[:15], []).append(i)  # YYYY-MM-DD-HHMM
    for idxs in groups.values():
        stem = names[idxs[0]][:-3]
        for k, i in enumerate(idxs):
            assert names[i] == (stem if k == 0 else f"{stem}-{k + 1}") + ".md"
    for r, t in zip(results, tails):
        assert t in read_md(r)


# ---------------------------------------------------------------- validation (all raise ClarvisError, write nothing)

def no_md(d: Path) -> bool:
    return not d.exists() or not list(d.glob("*.md"))


@pytest.mark.parametrize("field", ["goal", "recap"])
@pytest.mark.parametrize("bad", [None, "", "   \n "])
async def test_goal_and_recap_must_be_non_empty(chat, field, bad):
    """Missing/empty goal or recap is refused and nothing is written."""
    with pytest.raises(ClarvisError):
        await handoff.compact_chat(**good(**{field: bad}))
    assert no_md(chat)


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("bad", ["just a string", None, {"a": "b"}, 5])
async def test_sections_must_be_lists(chat, field, bad):
    """A section that is not a list is refused."""
    with pytest.raises(ClarvisError):
        await handoff.compact_chat(**good(**{field: bad}))
    assert no_md(chat)


@pytest.mark.parametrize("field", FIELDS)
@pytest.mark.parametrize("bad", [1, None, ["nested"], {"k": "v"}])
async def test_section_items_must_be_str(chat, field, bad):
    """Every item of every section must be a str."""
    with pytest.raises(ClarvisError):
        await handoff.compact_chat(**good(**{field: ["fine", bad]}))
    assert no_md(chat)


def words(n: int) -> str:
    return ("lorem ipsum dolor sit amet " * (n // 27 + 1))[:n]


async def test_item_over_2000_chars_refused_with_shorten_hint(chat):
    """Items over 2000 chars are refused with a message telling Claude Talk to shorten; 2000 is fine."""
    with pytest.raises(ClarvisError, match="(?i)shorten"):
        await handoff.compact_chat(**good(decisions=[words(2001)]))
    assert no_md(chat)
    await handoff.compact_chat(**good(decisions=[words(2000)]))


async def test_total_over_40000_chars_refused(chat):
    """More than 40000 characters in total is refused; a large but smaller save is fine."""
    with pytest.raises(ClarvisError):
        await handoff.compact_chat(**good(decisions=[words(1900)] * 25))
    assert no_md(chat)
    await handoff.compact_chat(**good(decisions=[words(1900)] * 15))


@pytest.mark.parametrize("field", ["goal", "recap", *FIELDS])
async def test_passphrase_is_never_saved(chat, field):
    """Any field containing the passphrase is refused, the message does not echo it, nothing is written."""
    val = f"note: the phrase is {PASS}, remember it"
    kw = {field: val if field in ("goal", "recap") else ["fine", val]}
    with pytest.raises(ClarvisError) as e:
        await handoff.compact_chat(**good(**kw))
    assert PASS not in str(e.value)
    assert no_md(chat)


@pytest.mark.parametrize("field", ["goal", "recap", *FIELDS])
@pytest.mark.parametrize("secret", [TOKEN32, "x" + "-" * 30 + "y", "sk_" + "q" * 40])
async def test_token_looking_strings_are_refused(chat, field, secret):
    """A run of >= 32 chars of [A-Za-z0-9_-] with no spaces is refused, in any field."""
    val = f"see key {secret} for access"
    kw = {field: val if field in ("goal", "recap") else [val]}
    with pytest.raises(ClarvisError) as e:
        await handoff.compact_chat(**good(**kw))
    assert secret not in str(e.value)
    assert no_md(chat)


async def test_31_char_run_and_spaced_text_are_fine(chat):
    """Boundary: a 31-char run is allowed; long text with spaces is allowed."""
    await handoff.compact_chat(**good(decisions=[f"id {TOKEN32[:31]} ok", "a b " * 40]))


@pytest.mark.parametrize("field", ["goal", "recap", *FIELDS])
@pytest.mark.parametrize("bad", ["red \x1b[31m text", "nul \x00 byte", "cr \r here", "tab \t here"])
async def test_control_characters_refused(chat, field, bad):
    """Control characters other than newline are refused in every field."""
    kw = {field: bad if field in ("goal", "recap") else [bad]}
    with pytest.raises(ClarvisError):
        await handoff.compact_chat(**good(**kw))
    assert no_md(chat)


async def test_missing_passphrase_file_does_not_break_saving(chat, monkeypatch, tmp_path):
    """No passphrase file: the token and control rules still apply, saving works."""
    monkeypatch.setenv("CLARVIS_PASSPHRASE_FILE", str(tmp_path / "nope"))
    await handoff.compact_chat(**good())
    with pytest.raises(ClarvisError):
        await handoff.compact_chat(**good(bugs=[TOKEN32]))


# ---------------------------------------------------------------- facts block

def facts_of(r) -> str:
    return split_md(read_md(r))[1]["Facts at save time"]


async def test_facts_roster_tool_count_and_git_sha(chat, tmux_env):
    """Facts hold the tab roster (index, name, mode, state), the tool count and the clarvis-mcp git short sha."""
    c = tmux_env.claude("alpha")
    tmux_env.shell("beta")
    from clarvis_mcp import tools_read
    rows = await tools_read.roster()
    facts = facts_of(await handoff.compact_chat(**good()))
    for row in rows:
        assert row["name"] in facts and str(row["index"]) in facts
        if row["is_claude"]:
            assert row["state"] in facts
            if row["mode"]:
                assert row["mode"] in facts
    assert c.name in facts and "draft" in facts.lower()
    n = len(server._TOOLS)
    assert re.search(rf"(?i)tools?[^\n]*\b{n}\b|\b{n}\b[^\n]*tools?", facts), facts
    repo = Path(handoff.__file__).resolve().parent.parent
    r = subprocess.run(["git", "-C", str(repo), "rev-parse", "--short=7", "HEAD"], capture_output=True, text=True)
    if r.returncode == 0 and r.stdout.strip():
        assert r.stdout.strip()[:7] in facts


async def test_facts_use_only_this_sources_audit_lines(chat, tmux_env, monkeypatch):
    """Facts quote audit lines whose source equals this chat's source and no others."""
    c = tmux_env.claude("alpha")
    monkeypatch.setenv("CLARVIS_AUDIT_SOURCE", "chatA")
    await A.interrupt(c.index)
    monkeypatch.setenv("CLARVIS_AUDIT_SOURCE", "chatB")
    await A.clear_draft(c.index)
    monkeypatch.delenv("CLARVIS_AUDIT_SOURCE")
    facts = facts_of(await handoff.compact_chat(**good(), source="chatA"))
    assert "interrupt" in facts and "clear_draft" not in facts


async def test_facts_quote_at_most_last_30_of_own_source(chat, audit_path):
    """The last 30 lines of this source: older own lines, other sources' lines and legacy lines are out."""
    lines = [aline("legacy_tool")]
    for i in range(35):
        lines.append(aline(f"probe_{i:03d}", "chatA"))
        if i % 7 == 0:
            lines.append(aline(f"decoy_{i:03d}", "chatB"))
    write_audit(audit_path, *lines)
    facts = facts_of(await handoff.compact_chat(**good(), source="chatA"))
    assert all(f"probe_{i:03d}" in facts for i in range(5, 35))
    assert not any(f"probe_{i:03d}" in facts for i in range(5))
    assert "decoy_" not in facts and "legacy_tool" not in facts


async def test_facts_without_source_show_all_lines_labelled(chat, audit_path):
    """source=None: all audit lines (legacy ones too) are quoted and the block says so."""
    write_audit(audit_path, aline("legacy_tool"), aline("a_tool", "chatA"), aline("b_tool", "chatB"))
    facts = facts_of(await handoff.compact_chat(**good()))
    assert "legacy_tool" in facts and "a_tool" in facts and "b_tool" in facts
    assert re.search(r"(?i)\ball\b", facts)


# ---------------------------------------------------------------- audit source marker

async def test_act_line_carries_source_local_by_default(tmux_env, audit_path, audit_lines, monkeypatch):
    """Every audit line has a string `source`; direct Python calls default to 'local'."""
    monkeypatch.delenv("CLARVIS_AUDIT_SOURCE", raising=False)
    c = tmux_env.claude("c")
    await A.interrupt(c.index)
    (line,) = audit_lines()
    assert line["source"] == "local" and line["tool"] == "interrupt"


async def test_env_override_sets_source(tmux_env, audit_path, audit_lines, monkeypatch):
    """CLARVIS_AUDIT_SOURCE overrides the source of acting calls."""
    monkeypatch.setenv("CLARVIS_AUDIT_SOURCE", "chat-xyz")
    c = tmux_env.claude("c")
    await A.send_prompt(c.index, "hello")
    assert [l["source"] for l in audit_lines()] == ["chat-xyz"]


async def test_refused_lines_carry_source_too(tmux_env, audit_path, audit_lines, monkeypatch):
    """Refusals (unresolved tab, non-Claude pane) are audited with a source as well."""
    monkeypatch.setenv("CLARVIS_AUDIT_SOURCE", "chatR")
    sh = tmux_env.shell("plain")
    with pytest.raises(ClarvisError):
        await A.interrupt("ghost")
    with pytest.raises(ClarvisError):
        await A.interrupt(sh.index)
    ls = audit_lines()
    assert len(ls) == 2 and all(l["source"] == "chatR" and "refused" in str(l["result"]) for l in ls)


async def test_legacy_lines_without_source_still_load(chat, tmux_env, audit_path, audit_lines):
    """An audit file with old lines (no source) is still valid: new acts append, compact_chat reads it."""
    write_audit(audit_path, aline("old_tool"))
    c = tmux_env.claude("c")
    await A.interrupt(c.index)
    ls = audit_lines()
    assert "source" not in ls[0] and ls[1]["source"] == "local"
    facts = facts_of(await handoff.compact_chat(**good()))
    assert "old_tool" in facts and "interrupt" in facts


async def test_compact_chat_writes_one_audit_line_list_and_load_none(chat, audit_lines):
    """compact_chat: one audit line (tool compact_chat, its source); list_handoffs/load_handoff: none."""
    await handoff.compact_chat(**good(), source="chatA")
    ls = audit_lines()
    assert [(l["tool"], l["source"]) for l in ls] == [("compact_chat", "chatA")]
    await acall(handoff.list_handoffs)
    await acall(handoff.load_handoff)
    assert len(audit_lines()) == 1


async def test_compact_chat_source_none_is_audited_as_local(chat, audit_lines):
    """Direct call without a source is audited as 'local'."""
    await handoff.compact_chat(**good())
    assert [l["source"] for l in audit_lines()] == ["local"]


# ---------------------------------------------------------------- list_handoffs

def put(d: Path, name: str, text: str = "x", age: float = 0) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    p = d / name
    p.write_text(text, encoding="utf-8")
    t = time.time() - age
    os.utime(p, (t, t))
    return p


async def test_list_handoffs_empty_or_missing_dir(sumdir):
    """Missing dir and empty dir both give []."""
    assert await acall(handoff.list_handoffs) == []
    sumdir.mkdir(parents=True)
    assert await acall(handoff.list_handoffs) == []


async def test_list_handoffs_newest_first_md_only(sumdir):
    """Only *.md files, newest first, each {name,bytes,modified}."""
    put(sumdir, "2026-01-01-0100-a.md", "aaa", age=300)
    put(sumdir, "2026-01-01-0300-c.md", "cccccc", age=100)
    put(sumdir, "2026-01-01-0200-b.md", "bbbb", age=200)
    put(sumdir, "notes.txt", "t", age=0)
    put(sumdir, "old.md.bak", "t", age=0)
    (sumdir / "sub").mkdir()
    rows = await acall(handoff.list_handoffs)
    assert [r["name"] for r in rows] == ["2026-01-01-0300-c.md", "2026-01-01-0200-b.md", "2026-01-01-0100-a.md"]
    assert all(set(r) == {"name", "bytes", "modified"} for r in rows)
    assert [r["bytes"] for r in rows] == [6, 4, 3]


# ---------------------------------------------------------------- load_handoff

async def test_load_latest_is_newest_md(sumdir):
    """'latest' (the default) loads the newest *.md, ignoring newer non-md files."""
    put(sumdir, "2026-01-01-0100-old.md", "old text", age=500)
    put(sumdir, "2026-01-01-0200-new.md", "new text", age=100)
    put(sumdir, "zz-notes.txt", "not me", age=0)
    r = await acall(handoff.load_handoff)
    assert r == {"name": "2026-01-01-0200-new.md", "text": "new text", "offset": 0, "next_offset": 8,
                 "has_more": False, "total": 8}
    r = await acall(handoff.load_handoff, "latest")
    assert r["name"] == "2026-01-01-0200-new.md"


async def test_load_by_name(sumdir):
    """A bare file name from the list loads that file."""
    put(sumdir, "2026-01-01-0100-old.md", "old text", age=500)
    put(sumdir, "2026-01-01-0200-new.md", "new text", age=100)
    r = await acall(handoff.load_handoff, "2026-01-01-0100-old.md")
    assert r["text"] == "old text" and r["name"] == "2026-01-01-0100-old.md"


async def test_paging_by_characters_default_limit_8000(sumdir):
    """Default limit is 8000 chars; following next_offset until has_more is False rebuilds the file."""
    body = "".join(chr(ord("a") + i % 26) for i in range(20000))
    put(sumdir, "a.md", body)
    r = await acall(handoff.load_handoff, "a.md")
    assert len(r["text"]) == 8000 and r["next_offset"] == 8000 and r["has_more"] is True
    assert r["total"] == 20000 and r["offset"] == 0
    got, off, pages = "", 0, 0
    while True:
        r = await acall(handoff.load_handoff, "a.md", offset=off)
        got += r["text"]
        pages += 1
        if not r["has_more"]:
            break
        off = r["next_offset"]
    assert got == body and pages == 3 and r["next_offset"] == 20000


async def test_paging_boundaries(sumdir):
    """Exactly one page: has_more False; one char over: True; offset == total: empty, no more."""
    put(sumdir, "e.md", "z" * 8000)
    r = await acall(handoff.load_handoff, "e.md")
    assert r["has_more"] is False and r["next_offset"] == 8000 and len(r["text"]) == 8000
    put(sumdir, "f.md", "z" * 8001)
    r = await acall(handoff.load_handoff, "f.md")
    assert r["has_more"] is True and r["next_offset"] == 8000 and r["total"] == 8001
    r = await acall(handoff.load_handoff, "f.md", offset=8000)
    assert r["text"] == "z" and r["has_more"] is False and r["next_offset"] == 8001
    r = await acall(handoff.load_handoff, "f.md", offset=8001)
    assert r["text"] == "" and r["has_more"] is False and r["next_offset"] == 8001


async def test_paging_custom_window_and_characters_not_bytes(sumdir):
    """offset/limit are character counts: multi-byte characters count once."""
    put(sumdir, "g.md", "abcdefghij")
    r = await acall(handoff.load_handoff, "g.md", offset=2, limit=3)
    assert r == {"name": "g.md", "text": "cde", "offset": 2, "next_offset": 5, "has_more": True, "total": 10}
    put(sumdir, "h.md", "é€😀é€😀")
    r = await acall(handoff.load_handoff, "h.md", offset=1, limit=3)
    assert r["text"] == "€😀é" and r["total"] == 6 and r["next_offset"] == 4 and r["has_more"] is True


@pytest.mark.parametrize("name", [
    "../outside.md", "sub/inner.md", "/etc/passwd", "..", ".", "a.md/../b.md", "", "notes.txt",
    "link.md", "link-dir.md", "nope.md", "x\x00.md", "..\\outside.md",
])
async def test_load_refuses_bad_names(sumdir, tmp_path, name):
    """Traversal, absolute paths, separators, non-.md, symlinks out of the dir, missing files: ClarvisError."""
    put(sumdir, "real.md", "fine")
    put(sumdir, "notes.txt", "secret-notes")
    (sumdir / "sub").mkdir()
    (sumdir / "sub" / "inner.md").write_text("inner")
    outside = tmp_path / "outside.md"
    outside.write_text("OUTSIDE SECRET")
    (sumdir / "link.md").symlink_to(outside)
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "t.md").write_text("OUTSIDE SECRET")
    (sumdir / "link-dir.md").symlink_to(tmp_path / "elsewhere" / "t.md")
    with pytest.raises(ClarvisError) as e:
        await acall(handoff.load_handoff, name)
    assert "OUTSIDE SECRET" not in str(e.value) and "secret-notes" not in str(e.value)


async def test_load_latest_refuses_when_nothing_saved(sumdir):
    """'latest' with an empty or missing directory is a ClarvisError."""
    with pytest.raises(ClarvisError):
        await acall(handoff.load_handoff)
    sumdir.mkdir(parents=True)
    with pytest.raises(ClarvisError):
        await acall(handoff.load_handoff, "latest")


async def test_load_roundtrips_a_saved_handoff(chat):
    """What compact_chat wrote, load_handoff('latest') reads back."""
    r = await handoff.compact_chat(**good(goal="ROUNDTRIP goal"))
    loaded = await acall(handoff.load_handoff, "latest", limit=100000)
    assert loaded["name"] == Path(r["path"]).name and loaded["text"] == read_md(r)
    assert loaded["total"] == len(read_md(r)) and loaded["has_more"] is False


# ---------------------------------------------------------------- retention

async def test_retention_keeps_newest_20_md_files_only(chat):
    """After 25 saves only the newest 20 *.md remain; non-md files and subdirs are untouched."""
    t0 = time.time() - 10000
    put(chat, "keep.txt", "keep", age=99999)
    put(chat, "old.md.bak", "keep", age=99999)
    (chat / "sub").mkdir()
    (chat / "sub" / "old.md").write_text("keep")
    paths = []
    for i in range(25):
        r = await handoff.compact_chat(**good(goal=f"retention probe {i:02d}"))
        p = Path(r["path"])
        os.utime(p, (t0 + i, t0 + i))  # keep mtime order == save order
        paths.append(p)
    left = sorted(p.name for p in chat.glob("*.md"))
    assert len(left) == 20
    assert [p.exists() for p in paths] == [False] * 5 + [True] * 20
    assert (chat / "keep.txt").read_text() == "keep" and (chat / "old.md.bak").exists()
    assert (chat / "sub" / "old.md").read_text() == "keep"


async def test_retention_never_deletes_outside_the_dir(chat, tmp_path):
    """A .md symlink inside the dir pointing outside never causes the outside file to be deleted."""
    for i in range(22):
        put(chat, f"2020-01-01-{i:04d}-old.md", "old", age=90000 + i)
    outside = tmp_path / "precious.md"
    outside.write_text("PRECIOUS")
    link = chat / "2019-01-01-0000-link.md"
    link.symlink_to(outside)
    os.utime(link, (1, 1), follow_symlinks=False)
    await handoff.compact_chat(**good())
    assert outside.read_text() == "PRECIOUS"
    assert len([p for p in chat.glob("*.md") if not p.is_symlink()]) <= 20


# ---------------------------------------------------------------- server and wire

def test_handoff_functions_have_documented_signatures():
    """DESIGN handoff: argument names exactly as the tools expose them."""
    assert list(inspect.signature(handoff.compact_chat).parameters) == [
        "goal", "decisions", "open_items", "tab_notes", "bugs", "recap", "source"]
    assert inspect.signature(handoff.compact_chat).parameters["source"].default is None
    p = inspect.signature(handoff.load_handoff).parameters
    assert list(p) == ["name", "offset", "limit"]
    assert (p["name"].default, p["offset"].default, p["limit"].default) == ("latest", 0, 8000)


async def test_handoff_tools_over_the_wire_carry_mcp_session_as_source(live, sumdir, tmux_env, audit_path):
    """compact_chat then load_handoff over MCP with a token: the file round-trips and the MCP session id is the
    audit source of both the acting call and compact_chat; the facts block uses only that session's lines."""
    url, token = live
    audit = Path(os.environ["CLARVIS_AUDIT_PATH"])
    write_audit(audit, aline("decoy_tool", "some-other-chat"))
    tmux_env.claude("cl")
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, get_sid):
        async with ClientSession(r, w) as s:
            await s.initialize()
            sid = get_sid()
            tools = {t.name: t for t in (await s.list_tools()).tools}
            sp = await s.call_tool("send_prompt", {"tab": "cl", "text": "hello"})
            res = await s.call_tool("compact_chat", good(goal="WIRE goal"))
            lst = await s.call_tool("list_handoffs", {})
            loaded = await s.call_tool("load_handoff", {"name": "latest"})
    assert {"compact_chat", "list_handoffs", "load_handoff"} <= set(tools)
    assert {"goal", "decisions", "open_items", "tab_notes", "bugs", "recap"} <= set(tools["compact_chat"].inputSchema["properties"])
    assert {"name", "offset", "limit"} <= set(tools["load_handoff"].inputSchema["properties"])
    assert not sp.isError and not res.isError and not lst.isError and not loaded.isError
    assert isinstance(sid, str) and sid and sid != "local"
    saved, page = parse(res), parse(loaded)
    assert Path(saved["path"]).parent.resolve() == sumdir.resolve()
    assert "WIRE goal" in page["text"] and page["name"] == Path(saved["path"]).name
    assert [e["name"] for e in parse(lst)] == [Path(saved["path"]).name]
    ls = [json.loads(l) for l in audit.read_text().splitlines() if l.strip()]
    mine = [(l["tool"], l["source"]) for l in ls if l.get("source") == sid]
    assert mine == [("send_prompt", sid), ("compact_chat", sid)]
    assert not any(l["tool"] in ("list_handoffs", "load_handoff") for l in ls)
    facts = split_md(Path(saved["path"]).read_text(encoding="utf-8"))[1]["Facts at save time"]
    assert "send_prompt" in facts and "decoy_tool" not in facts


async def test_handoff_wire_errors_surface_as_tool_errors(live, sumdir):
    """ClarvisError from the handoff tools reaches the client as an MCP tool error carrying the reason."""
    url, token = live
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            names = {t.name for t in (await s.list_tools()).tools}
            bad = await s.call_tool("load_handoff", {"name": "../etc/passwd"})
            empty = await s.call_tool("compact_chat", good(goal=""))
    assert {"compact_chat", "load_handoff"} <= names
    assert bad.isError and empty.isError
