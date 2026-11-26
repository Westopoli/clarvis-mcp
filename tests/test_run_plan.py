"""DESIGN Open run_plan(project, plan_path, mode?, model?, effort?, prompt?): open_session, startup
sequence, then send `Run the plan at <plan_path>` (prompt overrides). Returns the new tab.

Interfaces assumed (clarvis_mcp/tools_open.py): async run_plan(project, plan_path, mode=None, model=None,
effort=None, prompt=None) -> {"tab": int}; ClarvisError on refusal; audit line tool "run_plan".
Startup sequence: types `/model <model>` then `/effort <effort>` (each + Enter) when a value is
known (argument, else project default), in that order, before the plan prompt.
"""
import time

import pytest

from open_fixtures import blob, open_env  # noqa: F401
from clarvis_mcp import tools_open as T
from clarvis_mcp.errors import ClarvisError


@pytest.fixture
def plan(open_env):
    p = open_env.proj / "plan.md"
    p.write_text("---\nstatus: ready\n---\n# Plan\nDo it.\n")
    return p


async def test_run_plan_startup_then_prompt(open_env, plan):
    """DESIGN run_plan: startup sequence (/model, /effort from project defaults) then `Run the plan at <path>`."""
    r = await T.run_plan("full", str(plan))
    lines = open_env.submitted(timeout=5)
    assert lines == ["/model opus", "/effort high", f"Run the plan at {plan}"]
    assert isinstance(r["tab"], int)
    assert open_env.win(r["tab"])["cmd"] == "claude"


async def test_run_plan_args_override_defaults(open_env, plan):
    """DESIGN run_plan: model/effort arguments override the project defaults."""
    await T.run_plan("full", str(plan), model="sonnet", effort="low")
    assert open_env.submitted(timeout=5) == ["/model sonnet", "/effort low", f"Run the plan at {plan}"]


async def test_run_plan_without_defaults_sends_only_prompt(open_env, plan):
    """DESIGN run_plan: no model/effort known => no startup slash commands, just the prompt."""
    await T.run_plan("alpha", str(plan))
    assert open_env.submitted(timeout=5) == [f"Run the plan at {plan}"]


async def test_prompt_override_replaces_default(open_env, plan):
    """DESIGN run_plan: `prompt` overrides the default text (e.g. /manager-mode <spec>)."""
    await T.run_plan("alpha", str(plan), prompt="please run it carefully")
    lines = open_env.submitted(timeout=5)
    assert lines[-1] == "please run it carefully"
    assert not any("Run the plan at" in l for l in lines)


async def test_run_plan_session_flags(open_env, plan):
    """DESIGN run_plan = open_session + ...: mode reaches claude argv, session id present."""
    await T.run_plan("alpha", str(plan), mode="plan")
    argv = open_env.wait_runs(1)[0]["argv"]
    assert "--session-id" in argv and argv[argv.index("--permission-mode") + 1] == "plan"


async def test_refuses_missing_plan(open_env, tmp_path):
    """DESIGN run_plan: nonexistent plan file refused; no window opened, claude never started."""
    before = len(open_env.windows())
    with pytest.raises(ClarvisError, match="(?i)plan"):
        await T.run_plan("alpha", str(tmp_path / "nope.md"))
    assert len(open_env.windows()) == before and open_env.runs() == []


async def test_refuses_plan_that_is_a_directory(open_env):
    """DESIGN run_plan: plan_path must be a file."""
    with pytest.raises(ClarvisError):
        await T.run_plan("alpha", str(open_env.proj))
    assert open_env.runs() == []


async def test_unknown_project_refused_before_opening(open_env, plan):
    """DESIGN Projects/run_plan: unknown alias refused, nothing opened."""
    before = len(open_env.windows())
    with pytest.raises(ClarvisError):
        await T.run_plan("nosuch", str(plan))
    assert len(open_env.windows()) == before


async def test_run_plan_audited(open_env, plan, audit_lines):
    """DESIGN Rules: every acting call audited; run_plan line names the new tab and the plan."""
    r = await T.run_plan("alpha", str(plan))
    lines = [l for l in audit_lines() if l["tool"] == "run_plan"]
    assert len(lines) == 1 and lines[0]["tab"] == r["tab"] and str(plan) in blob(lines[0]["args"])


async def test_refusal_audited(open_env, tmp_path, audit_lines):
    """DESIGN Rules: refusals are audited."""
    with pytest.raises(ClarvisError):
        await T.run_plan("alpha", str(tmp_path / "nope.md"))
    assert any(l["tool"] == "run_plan" for l in audit_lines())


async def test_never_targets_preexisting_tab(open_env, plan, tmp_path):
    """DESIGN Rules 'Never send to a tab not named in the call': existing claude tab gets no keys."""
    other_log = tmp_path / "other_keys.jsonl"
    other = open_env.t.claude("other", "--keylog", str(other_log))
    base_before = open_env.t.text(0)
    r = await T.run_plan("full", str(plan))
    open_env.submitted(timeout=5)
    time.sleep(0.3)
    assert r["tab"] != other.index
    assert not other_log.exists() or other_log.read_text() == ""
    assert "Run the plan" not in open_env.t.text(other)
    assert "Run the plan" not in open_env.t.text(0) and open_env.t.text(0) == base_before
