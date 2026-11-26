#!/usr/bin/env python3
"""Stub `claude` for open_session tests. Records argv/cwd to $STUB_ARGV_LOG, writes the session
registry file ($CLARVIS_CLAUDE_HOME/sessions/<pid>.json) unless $STUB_NO_REGISTRY is set, then
prints nothing. Called by the bash wrapper as `stub_claude.py <wrapper pid> args...`; the wrapper then
`exec -a claude`s the fake Claude TUI (same pid, so the registry pid is the claude process pid)."""
import json
import os
import sys
from pathlib import Path

def main() -> None:
    pid = int(sys.argv[1])
    argv = sys.argv[2:]
    log = os.environ.get("STUB_ARGV_LOG")
    if log:
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"argv": argv, "cwd": os.getcwd(), "pid": pid}) + "\n")
    sid = argv[argv.index("--session-id") + 1] if "--session-id" in argv else "no-session-id"
    home = os.environ.get("CLARVIS_CLAUDE_HOME")
    if home and not os.environ.get("STUB_NO_REGISTRY"):
        d = Path(home) / "sessions"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{pid}.json").write_text(json.dumps(
            {"pid": pid, "sessionId": sid, "cwd": os.getcwd(), "kind": "interactive",
             "entrypoint": "cli"}))


if __name__ == "__main__":
    main()
