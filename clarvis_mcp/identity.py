"""Is this tmux pane a Claude Code pane?"""
import os
import subprocess


def _is_claude_cmd(cmd: str) -> bool:
    return os.path.basename(cmd.split(" ")[0]) == "claude"


def is_claude_pane(window) -> bool:
    if _is_claude_cmd(window.pane_command or ""):
        return True
    if window.pane_pid:
        r = subprocess.run(["ps", "--ppid", str(window.pane_pid), "-o", "args="],
                           capture_output=True, text=True, check=False)
        return any(_is_claude_cmd(l.strip()) for l in r.stdout.splitlines())
    return False
