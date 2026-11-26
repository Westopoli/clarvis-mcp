"""Round 7: write_draft(tab, text) types into the input line and NEVER presses Enter (DESIGN Act, write_draft).

Interfaces assumed (clarvis_mcp/tools_act.py, async, like the other acting tools):
  write_draft(tab, text) -> {"written": text}; raises ClarvisError on refusal; `tab` has no default.
  Refuses (no key sent, one audit line with tab None when unresolved): unknown tab, non-Claude pane,
  unrecognised layout, a real parked draft (message mentions clear_draft), a pending permission prompt,
  empty text, newline/CR/control characters (same check as send_prompt: ord < 0x20 or 0x7f).
  Placeholder/ghost text is typed over. Verifies the box holds the text (whitespace-insensitive).
  Allowed while busy. No length cap (send_prompt has none). Server tool name: write_draft(tab, text).
"""
import asyncio
import inspect

import pytest

from conftest import read_keylog
from clarvis_mcp import tools_act as A
from clarvis_mcp import tools_read as R
from clarvis_mcp.errors import ClarvisError

WORDS = " ".join(f"word{i:03d}" for i in range(45))  # ~360 chars, wraps over several box lines


def names(keylog):
    return [k["key"] for k in read_keylog(keylog)]


def typed(keylog):
    return "".join(k["text"] for k in read_keylog(keylog) if k["key"] == "char")


def test_write_draft_tab_has_no_default():
    """DESIGN Act: every acting tool requires the tab argument; no current tab."""
    assert inspect.signature(A.write_draft).parameters["tab"].default is inspect.Parameter.empty


# (1)
async def test_write_draft_shows_in_read_draft_and_status_no_enter(tmux_env, keylog, audit_lines):
    """DESIGN write_draft: text lands in the box, state stays idle, no Enter is ever pressed."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    r = await A.write_draft(t.index, "review this later")
    assert r == {"written": "review this later"}
    assert await R.read_draft(t.index) == {"draft": "review this later", "present": True, "pane_mode": "none"}
    st = await R.tab_status(t.index)
    assert st["draft"] == "review this later" and st["state"] == "idle"
    assert typed(keylog) == "review this later" and "Enter" not in names(keylog)
    (line,) = audit_lines()
    assert line["tool"] == "write_draft" and line["tab"] == t.index
    assert line["args"]["text"] == "review this later" and "refused" not in str(line["result"])


# (2)
async def test_write_draft_never_submits(tmux_env):
    """DESIGN write_draft 'never presses Enter': the fake never echoes '● got:' even after a wait."""
    t = tmux_env.claude("c")
    await A.write_draft(t.index, "do not run me")
    await asyncio.sleep(1)
    assert "● got:" not in tmux_env.text(t)
    assert "do not run me" in tmux_env.text(t)


# (3)
async def test_write_then_clear_then_write_again(tmux_env):
    """DESIGN write_draft composes with clear_draft: write, clear leaves empty, write again works."""
    t = tmux_env.claude("c")
    await A.write_draft(t.index, "first")
    await A.clear_draft(t.index)
    assert (await R.read_draft(t.index))["present"] is False
    await A.write_draft(t.index, "second")
    assert await R.read_draft(t.index) == {"draft": "second", "present": True, "pane_mode": "none"}


# (4)
async def test_write_over_real_draft_refused_old_draft_intact(tmux_env, keylog, audit_lines):
    """DESIGN write_draft: a real parked draft is refused (clear_draft first) and left untouched."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await A.write_draft(t.index, "old draft")
    before = names(keylog)
    with pytest.raises(ClarvisError, match="clear_draft"):
        await A.write_draft(t.index, "new text")
    assert names(keylog) == before
    assert (await R.read_draft(t.index))["draft"] == "old draft"
    assert len(audit_lines()) == 2


async def test_write_over_launch_draft_refused(tmux_env, keylog):
    """DESIGN write_draft: a draft parked at launch is equally real; nothing is sent."""
    t = tmux_env.claude("c", "--draft", "parked", "--keylog", str(keylog))
    with pytest.raises(ClarvisError, match="clear_draft"):
        await A.write_draft(t.index, "parked")
    assert read_keylog(keylog) == []


async def test_write_over_placeholder_ghost_is_fine(tmux_env):
    """DESIGN write_draft: placeholder (ghost) text is not a draft; typing over it is allowed."""
    t = tmux_env.claude("c", "--placeholder", "Try something")
    await A.write_draft(t.index, "real text")
    assert await R.read_draft(t.index) == {"draft": "real text", "present": True, "pane_mode": "none"}


# (5)
async def test_send_prompt_same_text_submits_written_draft(tmux_env, keylog):
    """DESIGN write_draft 'To submit later: send_prompt(tab, <same text>)': one Enter, no retyping."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await A.write_draft(t.index, "ship it")
    await A.send_prompt(t.index, "ship it")
    tmux_env.wait_for(t, "● got: ship it")
    assert names(keylog).count("Enter") == 1 and names(keylog)[-1] == "Enter"
    assert typed(keylog) == "ship it"


# (6)
KINDS = ["unknown-tab", "non-claude", "unrecognised", "permission", "newline", "cr", "control", "empty"]


@pytest.mark.parametrize("kind", KINDS)
async def test_write_draft_refusals(tmux_env, tmp_path, audit_lines, kind):
    """DESIGN write_draft + Rules fail closed/audit: every refusal raises, sends no key, writes one audit line."""
    log = tmp_path / "k.jsonl"
    text, want_tab = "hello", None
    if kind == "unknown-tab":
        tab = "ghost"
    elif kind == "non-claude":
        t = tmux_env.impostor("imp", "--keylog", str(log)); tab, want_tab = t.index, t.index
    elif kind == "unrecognised":
        t = tmux_env.claude("old", "--unrecognised", "--keylog", str(log)); tab, want_tab = t.index, t.index
    else:
        flags = ["--permission"] if kind == "permission" else []
        t = tmux_env.claude("c", *flags, "--keylog", str(log)); tab, want_tab = t.index, t.index
        text = {"newline": "a\nb", "cr": "a\rb", "control": "a\x1bb", "empty": ""}.get(kind, "hello")
    with pytest.raises(ClarvisError):
        await A.write_draft(tab, text)
    assert read_keylog(log) == []
    (line,) = audit_lines()
    assert line["tool"] == "write_draft" and line["tab"] == want_tab
    assert isinstance(line["result"], dict) and ("refused" in line["result"] or "error" in line["result"])


@pytest.mark.parametrize("ch", ["\x03", "\x15", "\t", "\x00", "\x7f"], ids=lambda c: f"{ord(c):02x}")
async def test_write_draft_control_chars_refused(tmux_env, keylog, ch):
    """DESIGN write_draft: control characters (same set send_prompt refuses) are refused, no key."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.write_draft(t.index, f"a{ch}b")
    assert read_keylog(keylog) == []


async def test_write_draft_unverified_text_errors_no_enter(tmux_env, keylog, audit_lines):
    """DESIGN write_draft: if the box never holds exactly the text, ClarvisError, audited, no Enter."""
    t = tmux_env.claude("c", "--drop-chars", "--keylog", str(keylog))
    with pytest.raises(ClarvisError):
        await A.write_draft(t.index, "hello")
    assert "Enter" not in names(keylog) and names(keylog)
    assert len(audit_lines()) == 1


# (7)
async def test_write_draft_allowed_while_busy(tmux_env, keylog):
    """DESIGN write_draft: allowed while the tab is busy (you may queue a draft)."""
    t = tmux_env.claude("c", "--busy", "--keylog", str(keylog))
    assert await A.write_draft(t.index, "later") == {"written": "later"}
    assert (await R.read_draft(t.index))["draft"] == "later"
    assert "Enter" not in names(keylog)


# (8)
@pytest.mark.parametrize("text", ["-rf /tmp", "--help me", "$(echo hi); `ls` | cat > x & 'q' \"d\" *", "a;b&&c"])
async def test_write_draft_verbatim(tmux_env, keylog, text):
    """DESIGN write_draft/tmux 'argv lists only': leading '-' and shell metacharacters arrive verbatim."""
    t = tmux_env.claude("c", "--keylog", str(keylog))
    await A.write_draft(t.index, text)
    assert typed(keylog) == text
    assert (await R.read_draft(t.index))["draft"] == text


# (9)
async def test_write_draft_wrapped_long_text(tmux_env):
    """DESIGN write_draft: a draft wrapping over several lines verifies and read_draft returns it whole."""
    t = tmux_env.claude("c", "--wrap")
    r = await A.write_draft(t.index, WORDS)
    assert r == {"written": WORDS}
    got = (await R.read_draft(t.index))["draft"]
    assert "".join(got.split()) == "".join(WORDS.split())
