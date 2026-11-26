"""DESIGN `clarvis_mcp/modes.py` and tool `set_mode`: 'BTab up to 6, re-read after each, error if
not reached, reports where it ended'.

Interfaces assumed:
  normalize_mode(s: str) -> str | None   canonical in {"default","accept-edits","plan","bypass","auto"};
      accepts names/aliases and full mode-line text; None when nothing recognisable.
  async set_mode(tab, target) -> dict {"status": "unchanged"|"set", "mode": canonical, "steps": int}
      raises clarvis_mcp.errors.ClarvisError if unreachable (message names where it ended) or target unknown.
Fake claude cycle order: default, accept-edits, plan, bypass, auto (then wraps).
"""
import json

import pytest

from clarvis_mcp import modes
from clarvis_mcp.errors import ClarvisError


@pytest.mark.parametrize("raw,want", [
    ("auto", "auto"), ("plan", "plan"), ("Plan Mode", "plan"),
    ("accept-edits", "accept-edits"), ("accept edits", "accept-edits"), ("acceptEdits", "accept-edits"),
    ("bypass", "bypass"), ("bypass permissions", "bypass"), ("bypassPermissions", "bypass"),
    ("default", "default"), ("manual", "default"),
    ("  ⏵⏵ bypass permissions on (shift+tab to cycle) · PR #4 · ← 2 agents", "bypass"),
    ("  ⏵⏵ accept edits on (shift+tab to cycle)", "accept-edits"),
    ("  ⏸ plan mode on (shift+tab to cycle)", "plan"),
    ("  ⏵⏵ auto mode on (shift+tab to cycle)", "auto"),
    ("  ? for shortcuts", "default"),
])
def test_normalize_mode(raw, want):
    """DESIGN modes.py 'mode names, aliases'."""
    assert modes.normalize_mode(raw) == want


def _bt(log):
    return [json.loads(l)["key"] for l in log.read_text().splitlines()].count("BTab") if log.exists() else 0


async def test_already_there_is_unchanged_and_sends_nothing(tmux_env, tmp_path):
    """DESIGN set_mode 'reports unchanged when already there'."""
    log = tmp_path / "k.jsonl"
    t = tmux_env.claude("c", "--mode", "plan", "--keylog", str(log))
    r = await modes.set_mode(t.index, "plan")
    assert r["status"] == "unchanged" and r["mode"] == "plan"
    assert _bt(log) == 0


@pytest.mark.parametrize("start,target,presses", [
    ("default", "plan", 2), ("default", "bypass", 3), ("default", "auto", 4),
    ("auto", "default", 1), ("bypass", "accept-edits", 3),
])
async def test_cycles_to_target(tmux_env, tmp_path, start, target, presses):
    """DESIGN set_mode: cycle with BTab, verify, stop at the target."""
    log = tmp_path / "k.jsonl"
    t = tmux_env.claude("c", "--mode", start, "--keylog", str(log))
    r = await modes.set_mode(t.index, target)
    assert r["status"] == "set" and r["mode"] == target and r["steps"] == presses
    assert _bt(log) == presses


async def test_alias_target(tmux_env):
    """DESIGN set_mode(tab, auto|plan|accept-edits|bypass|default): aliases resolve."""
    t = tmux_env.claude("c")
    assert (await modes.set_mode(t.index, "accept edits"))["mode"] == "accept-edits"


async def test_unreachable_raises_and_stops_at_six(tmux_env, tmp_path):
    """DESIGN set_mode 'BTab up to 6 ... error if not reached, reports where it ended'."""
    log = tmp_path / "k.jsonl"
    t = tmux_env.claude("c", "--no-cycle", "--keylog", str(log))
    with pytest.raises(ClarvisError, match="default"):
        await modes.set_mode(t.index, "plan")
    assert _bt(log) == 6


async def test_unknown_target_sends_nothing(tmux_env, tmp_path):
    """DESIGN Rules fail closed: unknown mode name is an error before any key is sent."""
    log = tmp_path / "k.jsonl"
    t = tmux_env.claude("c", "--keylog", str(log))
    with pytest.raises(ClarvisError):
        await modes.set_mode(t.index, "turbo")
    assert _bt(log) == 0


async def test_parked_draft_survives_mode_change(tmux_env):
    """DESIGN set_mode: mode cycling must not disturb a parked draft."""
    t = tmux_env.claude("c", "--draft", "keep me")
    await modes.set_mode(t.index, "plan")
    assert "keep me" in tmux_env.text(t)
