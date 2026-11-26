"""The allow-list (DESIGN 'Security posture'): which tabs the tab tools may touch and which directories the open
tools may use. Read from config.toml [allow] at call time; empty or missing allows nothing; CLARVIS_ALLOW_ALL=1
(tests only; `serve` refuses it without --insecure-local) allows everything."""
import fnmatch
import os
from pathlib import Path

from clarvis_mcp import config, tmux
from clarvis_mcp.errors import ClarvisError


def _all() -> bool:
    return os.environ.get("CLARVIS_ALLOW_ALL") == "1"


def _inside(path: str, cfg) -> bool:
    """`path` is an allowed dir or below one: whole components, both sides resolved (a symlink out does not escape)."""
    real = Path(path).resolve()
    return any(real.is_relative_to(Path(d).resolve()) for d in cfg.allow_dirs)


def allowed(w, cfg=None) -> bool:
    cfg = cfg or config.load()
    return _all() or any(fnmatch.fnmatchcase(w.name, p) for p in cfg.allow_tabs) or (bool(w.cwd) and _inside(w.cwd, cfg))


async def window(tab):
    """Resolve `tab` for a tab tool; refuse it unless allowed. Every tool that takes `tab` goes through here."""
    w = await tmux.resolve_tab(tab)
    if not allowed(w):
        raise ClarvisError(f"tab {w.index} ({w.name}) is not allowed; add its name or directory to [allow] in config.toml")
    return w


def check_dir(path: str, what: str = "directory") -> None:
    """For open_session, open_window and run_plan: `path` must be inside an allowed dir."""
    cfg = config.load()
    if not (_all() or _inside(path, cfg)):
        raise ClarvisError(f"{what} {path!r} is not inside an allowed directory; add it to [allow] dirs in config.toml")
