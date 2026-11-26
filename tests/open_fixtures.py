"""Fixtures for the Open tools (projects, open_session, open_window, run_plan, read_plan).

Import into a test module with `from open_fixtures import *  # noqa`.

Environment contract the implementer must honour (read at CALL time):
  CLARVIS_PROJECTS_FILE   toml: [projects.<alias>] path=..., optional mode/model/effort/prompt
  CLARVIS_ARTIFACTS_FILE  json registry of artifacts
  CLARVIS_CLAUDE_HOME     stands in for ~/.claude (sessions/*.json registry, projects/*/*.jsonl, plans/)
  CLARVIS_SESSION_WAIT    seconds open_session waits for the registry file (default generous; tests use 1-8)
  HOME                   artifact source files must live under it

`open_env` makes the throwaway tmux server's NEW windows start a plain bash whose PATH has a stub
`claude` first: that is how open_session's "shell window, then type the claude command" is observed.
"""
from __future__ import annotations

import inspect
import json
import os
import shlex
import sys
import time
from pathlib import Path

import pytest

from conftest import SESSION, TESTS  # noqa: F401

STUB = TESTS / "stub_claude.py"


async def call(fn, *a, **k):
    """Call a clarvis-mcp function that may be sync or async."""
    r = fn(*a, **k)
    return await r if inspect.isawaitable(r) else r


def get(obj, key):
    """Field of a dict-or-object result."""
    return obj[key] if isinstance(obj, dict) else getattr(obj, key)


def blob(r) -> str:
    return r if isinstance(r, str) else json.dumps(r, default=str)


class OpenEnv:
    def __init__(self, tmux_env, tmp_path: Path, claude_home: Path):
        self.t = tmux_env
        self.tmp = tmp_path
        self.claude_home = claude_home
        self.argv_log = tmp_path / "argv.jsonl"
        self.keylog = tmp_path / "stub_keys.jsonl"
        self.projects_file = tmp_path / "projects.toml"
        self.stubbin = tmp_path / "stubbin"
        self.stubbin.mkdir()
        w = self.stubbin / "claude"
        fake = TESTS / "fake_claude.py"
        w.write_text(
            "#!/bin/bash\n"
            f'{shlex.quote(sys.executable)} {shlex.quote(str(STUB))} "$$" "$@" || exit 1\n'
            f'exec -a claude {shlex.quote(sys.executable)} {shlex.quote(str(fake))} ${{STUB_KEYLOG:+--keylog "$STUB_KEYLOG"}}\n')
        w.chmod(0o755)
        self.proj = tmp_path / "proj"
        self.proj.mkdir()
        t = tmux_env
        # Windows without an explicit command run this: a plain bash with the stub `claude` first on
        # PATH. (set-environment PATH does not survive this box's shell startup, so PATH is set here.)
        t.tmux("set-option", "-g", "default-shell", "/bin/sh")
        t.tmux("set-option", "-g", "default-command",
               f"env PS1='sh$ ' PATH={shlex.quote(str(self.stubbin))}:\"$PATH\" bash --norc --noprofile -i")
        for k, v in (("STUB_ARGV_LOG", str(self.argv_log)), ("STUB_KEYLOG", str(self.keylog)),
                     ("CLARVIS_CLAUDE_HOME", str(claude_home))):
            self.set_env(k, v)

    def set_env(self, k: str, v: str) -> None:
        self.t.tmux("set-environment", "-g", k, v)
        self.t.tmux("set-environment", "-t", SESSION, k, v)

    def write_projects(self, body: str) -> None:
        self.projects_file.write_text(body)

    def runs(self) -> list[dict]:
        if not self.argv_log.exists():
            return []
        return [json.loads(l) for l in self.argv_log.read_text().splitlines() if l.strip()]

    def wait_runs(self, n: int, timeout: float = 5.0) -> list[dict]:
        end = time.time() + timeout
        while time.time() < end:
            if len(self.runs()) >= n:
                break
            time.sleep(0.05)
        return self.runs()

    def submitted(self, keylog: Path | None = None, timeout: float = 0.0) -> list[str]:
        """Lines typed then Enter'd into the stub's box, in order."""
        p = keylog or self.keylog
        end = time.time() + timeout
        while True:
            lines, cur = [], ""
            if p.exists():
                for l in p.read_text().splitlines():
                    k = json.loads(l)
                    if k["key"] == "char":
                        cur += k["text"]
                    elif k["key"] == "Enter":
                        lines.append(cur)
                        cur = ""
            if lines or time.time() >= end:
                return lines
            time.sleep(0.05)

    def windows(self) -> list[dict]:
        out = self.t.tmux("list-windows", "-t", f"{SESSION}:", "-F", "#{window_index}|#{window_name}|#{pane_pid}|#{pane_current_command}")
        rows = []
        for l in out.splitlines():
            i, n, pid, cmd = l.split("|", 3)
            rows.append({"index": int(i), "name": n, "pid": int(pid), "cmd": cmd})
        return rows

    def win(self, index: int) -> dict:
        return next(w for w in self.windows() if w["index"] == index)


@pytest.fixture
def open_env(tmux_env, claude_home, audit_path, tmp_path, monkeypatch):
    e = OpenEnv(tmux_env, tmp_path, claude_home)
    monkeypatch.setenv("CLARVIS_PROJECTS_FILE", str(e.projects_file))
    monkeypatch.setenv("CLARVIS_SESSION_WAIT", "8")
    e.write_projects(
        f'[projects.alpha]\npath = "{e.proj}"\n\n'
        f'[projects.full]\npath = "{e.proj}"\nmode = "plan"\nmodel = "opus"\neffort = "high"\n'
    )
    return e
