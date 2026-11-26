"""DESIGN Read read_plan(tab): latest plan file for that tab (plan-mode sessions), found from the tab's
session JSONL; only files under ~/.claude/plans.

Interfaces assumed (clarvis_mcp/plans.py): async read_plan(tab) -> dict with "path" (str) and "text" (str);
ClarvisError otherwise. No audit line (read tool). Tab -> session: the registry file
$CLARVIS_CLAUDE_HOME/sessions/<pid>.json whose pid is the tab's claude process (pane pid or its child);
session JSONL: $CLARVIS_CLAUDE_HOME/projects/*/<sessionId>.jsonl, lines like
{"type":"attachment","attachment":{"type":"plan_mode","planFilePath":"<abs path>", ...}}.
Allowed plan root: $CLARVIS_CLAUDE_HOME/plans (stands in for ~/.claude/plans).
"""
import json
import os

import pytest

from conftest import fixture_text  # noqa: F401
from clarvis_mcp import plans as PL
from clarvis_mcp.errors import ClarvisError

SID = "11111111-2222-3333-4444-555555555555"


def plan_line(path):
    return json.dumps({"type": "attachment", "sessionId": SID,
                       "attachment": {"type": "plan_mode", "planFilePath": str(path),
                                      "planExists": True, "reminderType": "full"}})


def other_line():
    return json.dumps({"type": "attachment", "sessionId": SID,
                       "attachment": {"type": "skill_listing", "planFilePath": "/etc/hostname"}})


def user_line():
    return json.dumps({"type": "user", "sessionId": SID, "message": {"role": "user", "content": "hi"}})


@pytest.fixture
def tab(tmux_env, claude_home):
    t = tmux_env.claude("pl")
    pid = int(tmux_env.tmux("display-message", "-p", "-t", f"main:{t.index}", "#{pane_pid}").strip())
    (claude_home / "sessions").mkdir()
    (claude_home / "sessions" / f"{pid}.json").write_text(json.dumps(
        {"pid": pid, "sessionId": SID, "cwd": "/tmp", "kind": "interactive"}))
    (claude_home / "plans").mkdir()
    (claude_home / "projects" / "-tmp-x").mkdir(parents=True)
    return t


def write_jsonl(claude_home, *lines):
    (claude_home / "projects" / "-tmp-x" / f"{SID}.jsonl").write_text("\n".join(lines) + "\n")


async def test_returns_latest_plan_text(tab, claude_home):
    """DESIGN read_plan: latest plan_mode attachment planFilePath; returns the file text."""
    old, new = claude_home / "plans" / "old.md", claude_home / "plans" / "new.md"
    old.write_text("OLD PLAN BODY")
    new.write_text("NEW PLAN BODY")
    write_jsonl(claude_home, user_line(), plan_line(old), "{not json", user_line(), plan_line(new),
                other_line(), user_line())
    r = await PL.read_plan(tab.index)
    assert r["text"] == "NEW PLAN BODY" and r["path"] == str(new)


async def test_by_name_and_ignores_non_plan_attachments(tab, claude_home):
    """DESIGN read_plan: tab by name; only plan_mode attachments count."""
    p = claude_home / "plans" / "p.md"
    p.write_text("BODY")
    write_jsonl(claude_home, plan_line(p), other_line())
    assert (await PL.read_plan("pl"))["text"] == "BODY"


async def test_no_plan_in_session_is_clean_error(tab, claude_home):
    """DESIGN read_plan: a session with no plan gives a clean ClarvisError."""
    write_jsonl(claude_home, user_line())
    with pytest.raises(ClarvisError, match="(?i)plan"):
        await PL.read_plan(tab.index)


async def test_missing_jsonl_is_clean_error(tab, claude_home):
    """DESIGN read_plan: no session transcript yet => ClarvisError, not a traceback."""
    with pytest.raises(ClarvisError):
        await PL.read_plan(tab.index)


async def test_non_claude_tab_is_clean_error(tmux_env, claude_home):
    """DESIGN read_plan: 'plan-mode sessions' only; a plain shell tab is refused."""
    s = tmux_env.shell("sh")
    with pytest.raises(ClarvisError):
        await PL.read_plan(s.index)


async def test_claude_tab_without_registry_is_clean_error(tmux_env, claude_home):
    """DESIGN read_plan: a claude tab with no session registry entry is refused cleanly."""
    c = tmux_env.claude("noreg")
    with pytest.raises(ClarvisError):
        await PL.read_plan(c.index)


async def test_unknown_tab_refused(tmux_env, claude_home):
    """DESIGN Rules: no current tab; unknown tab refused."""
    with pytest.raises(ClarvisError):
        await PL.read_plan("ghost")
    with pytest.raises(ClarvisError):
        await PL.read_plan(None)


async def test_path_outside_plans_dir_refused(tab, claude_home, tmp_path):
    """DESIGN read_plan: path outside ~/.claude/plans refused (and its content never returned)."""
    secret = tmp_path / "secret.txt"
    secret.write_text("TOPSECRET")
    write_jsonl(claude_home, plan_line(secret))
    with pytest.raises(ClarvisError) as e:
        await PL.read_plan(tab.index)
    assert "TOPSECRET" not in str(e.value)


async def test_dotdot_escape_refused(tab, claude_home, tmp_path):
    """DESIGN read_plan: `plans/../x` escapes are refused."""
    secret = tmp_path / "secret2.txt"
    secret.write_text("TOPSECRET")
    write_jsonl(claude_home, plan_line(str(claude_home / "plans" / ".." / ".." / "secret2.txt")))
    with pytest.raises(ClarvisError):
        await PL.read_plan(tab.index)


async def test_symlink_in_plans_escaping_refused(tab, claude_home, tmp_path):
    """DESIGN read_plan: a symlink inside plans/ pointing outside is refused."""
    secret = tmp_path / "secret3.txt"
    secret.write_text("TOPSECRET")
    link = claude_home / "plans" / "link.md"
    os.symlink(secret, link)
    write_jsonl(claude_home, plan_line(link))
    with pytest.raises(ClarvisError):
        await PL.read_plan(tab.index)


async def test_missing_plan_file_is_clean_error(tab, claude_home):
    """DESIGN read_plan: plan path recorded but file gone => ClarvisError."""
    write_jsonl(claude_home, plan_line(claude_home / "plans" / "gone.md"))
    with pytest.raises(ClarvisError):
        await PL.read_plan(tab.index)


async def test_read_plan_writes_no_audit(tab, claude_home, audit_lines):
    """DESIGN Read tools are not acting calls: no audit line."""
    p = claude_home / "plans" / "p.md"
    p.write_text("B")
    write_jsonl(claude_home, plan_line(p))
    await PL.read_plan(tab.index)
    assert audit_lines() == []
