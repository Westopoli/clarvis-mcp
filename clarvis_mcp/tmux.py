"""Async tmux wrapper. Argv lists only; socket (env) and session (config.py, env beats file) read at call time."""
import asyncio
import contextvars
import os
import uuid
from dataclasses import dataclass

from clarvis_mcp import config
from clarvis_mcp.errors import ClarvisError

_SEP = "|~|"
_FMT = _SEP.join(f"#{{{f}}}" for f in (
    "window_index", "window_name", "pane_current_path", "pane_current_command",
    "pane_pid", "pane_id", "window_id", "pane_in_mode", "pane_mode"))
_locks: dict = {}
ALLOWED_KEYS = frozenset({"Enter", "Escape", "Up", "Down", "Tab", "BTab", "C-c", "C-u", "1", "2", "3",
                          "4", "5", "6", "7", "8", "9", "Space", "Left", "Right"})
_CANCEL_TIMEOUT = 3.0
_CHUNK, _CHUNK_GAP = 200, 0.03  # Claude Code collapses one paste over ~500 chars into "[Pasted text]"; 200 never
# An acting tool sets this to a list; press_key appends each key it presses, so the tool knows the guard ran.
cancel_log: contextvars.ContextVar = contextvars.ContextVar("clarvis_cancel_log", default=None)


@dataclass
class Window:
    index: int
    name: str
    cwd: str
    pane_command: str
    pane_pid: int | None
    pane_id: str
    window_id: str
    pane_mode: str = "none"  # tmux's mode name while the pane is in a mode (copy-mode, tree-mode), else "none"


def _session() -> str:
    return config.load().tmux_session


class TmuxTimeout(ClarvisError):
    pass


async def _tmux(*args: str, timeout: float | None = None, stdin: bytes | None = None) -> str:
    """Run one tmux call; killed and refused after `timeout` s (default $CLARVIS_TMUX_TIMEOUT, read now, else 5)."""
    sock = os.environ.get("CLARVIS_TMUX_SOCKET")
    argv = ["tmux", *(["-L", sock] if sock else []), *args]
    secs = timeout or float(os.environ.get("CLARVIS_TMUX_TIMEOUT") or 5)
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.PIPE if stdin is not None else None,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(stdin), secs)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise TmuxTimeout(f"tmux {args[0]} timed out after {secs:g} s; the pane may be stuck in a mode or prompt")
    if proc.returncode:
        raise ClarvisError(f"tmux {args[0]} failed: {err.decode().strip()}")
    return out.decode()


def _parse(line: str) -> Window:
    i, name, cwd, cmd, pid, pane_id, wid, *rest = line.split(_SEP)  # rest: pane_in_mode, pane_mode (absent: normal)
    in_mode, mode = (rest + ["0", ""])[:2]
    return Window(int(i), name, cwd, cmd, int(pid) if pid.isdigit() else None, pane_id, wid,
                  (mode or "unknown") if in_mode not in ("0", "") else "none")


async def list_windows() -> list[Window]:
    out = await _tmux("list-windows", "-t", f"{_session()}:", "-F", _FMT)
    return [_parse(l) for l in out.splitlines() if l]


async def resolve_tab(tab) -> Window:
    if tab is None or isinstance(tab, bool) or str(tab).strip() == "":
        raise ClarvisError("a tab (window index or name) is required; there is no current tab")
    wins = await list_windows()
    key = str(tab).strip()
    if key.isascii() and key.isdigit():
        hit = [w for w in wins if w.index == int(key)]
    else:
        hit = [w for w in wins if w.name == key]
    if not hit:
        raise ClarvisError(f"no tab {tab!r} in tmux session {_session()!r}")
    if len(hit) > 1:
        raise ClarvisError(f"tab name {tab!r} is ambiguous; use the window index")
    return hit[0]


async def capture(tab, lines: int = 40) -> str:
    w = await resolve_tab(tab)
    out = await _tmux("capture-pane", "-p", "-J", "-t", w.window_id, "-S", f"-{lines}")
    return "\n".join(out.rstrip().splitlines()[-lines:])


async def capture_styled(tab) -> str:
    w = await resolve_tab(tab)
    return await _tmux("capture-pane", "-p", "-e", "-J", "-t", w.window_id, "-S", "0")


async def _read_mode(w) -> tuple[bool, str]:
    out = await _tmux("display", "-p", "-t", w.pane_id, "#{pane_in_mode}|#{pane_mode}")
    n, _, mode = out.strip().partition("|")
    return n not in ("0", ""), mode or "none"


async def pane_mode(tab) -> dict:
    in_mode, mode = await _read_mode(await resolve_tab(tab))
    return {"in_mode": in_mode, "mode": mode if in_mode else "none"}


async def _recover(w, err: "TmuxTimeout") -> ClarvisError:
    """After a killed (timed-out) call: if the pane is in a mode, `-X cancel` it and send C-g once per attached
    client (drops the prompts the killed call opened). Never C-g on a normal pane: it would reach the app."""
    try:
        in_mode, _ = await _read_mode(w)
    except ClarvisError:
        in_mode = w.pane_mode != "none"
    if not in_mode:
        return err
    done = ["send-keys -X cancel"]
    try:
        await _tmux("send-keys", "-t", w.pane_id, "-X", "cancel", timeout=_CANCEL_TIMEOUT)
        for client in (await _tmux("list-clients", "-F", "#{client_name}", timeout=_CANCEL_TIMEOUT)).split():
            await _tmux("send-keys", "-K", "-c", client, "C-g", timeout=_CANCEL_TIMEOUT)
            done.append(f"C-g to client {client}")
    except ClarvisError as e:
        done.append(f"then recovery failed: {e}")
    return ClarvisError(f"{err}; the pane was in a mode, recovery: " + ", ".join(done))


async def deliver_text(tab, text: str) -> None:
    """Put `text` into the pane through tmux buffers (never typed, so copy-mode cannot run it as commands):
    chunks of at most 200 characters, each `load-buffer` (stdin) then `paste-buffer -r -d`, ~30 ms apart."""
    _check_text(text)
    w = await resolve_tab(tab)
    name = f"clarvis-{uuid.uuid4().hex}"
    try:
        for i in range(0, len(text), _CHUNK):
            if i:
                await asyncio.sleep(_CHUNK_GAP)
            await _tmux("load-buffer", "-b", name, "-", stdin=text[i : i + _CHUNK].encode())
            await _tmux("paste-buffer", "-r", "-d", "-b", name, "-t", w.pane_id)
    except TmuxTimeout as e:
        raise await _recover(w, e)
    finally:
        try:
            await _tmux("delete-buffer", "-b", name, timeout=_CANCEL_TIMEOUT)
        except ClarvisError:
            pass  # normally already gone: paste-buffer -d took it


async def press_key(tab, key: str) -> None:
    """One allow-listed key as ONE tmux invocation that first leaves copy-mode itself (no separate check)."""
    _check_keys([key])
    w = await resolve_tab(tab)
    p = w.pane_id
    log = cancel_log.get()
    if log is not None:
        log.append(key)
    try:
        await _tmux("if-shell", "-F", "-t", p, "#{pane_in_mode}", f"send-keys -t {p} -X cancel",
                    ";", "send-keys", "-t", p, key)
    except TmuxTimeout as e:
        raise await _recover(w, e)


def _check_text(text) -> None:
    if not isinstance(text, str) or not text or any(ord(c) < 0x20 or ord(c) == 0x7f for c in text):
        raise ClarvisError("text must be one non-empty line without control characters")


def _check_keys(keys) -> None:
    if not keys or any(not isinstance(k, str) or k not in ALLOWED_KEYS for k in keys):
        raise ClarvisError(f"keys {keys!r} are not all allowed (or empty)")


async def send_keys(tab, keys, literal: bool = False) -> None:
    if literal:
        return await deliver_text(tab, keys)
    _check_keys(keys)
    for k in keys:
        await press_key(tab, k)


async def new_window(name: str, cwd: str | None = None, command: str | None = None) -> Window:
    args = ["new-window", "-d", "-t", f"{_session()}:", "-n", name, "-P", "-F", _FMT]
    if cwd:
        if not os.path.isdir(cwd):
            raise ClarvisError(f"cwd {cwd!r} is not a directory")
        args += ["-c", cwd]
    if command:
        args.append(command)
    w = _parse((await _tmux(*args)).strip())
    # Until the pane's child has exec'd, tmux reports its own command and cwd; wait for the real ones.
    for _ in range(40):
        if w.pane_command != "tmux" and w.cwd:
            break
        await asyncio.sleep(0.05)
        w = next((x for x in await list_windows() if x.window_id == w.window_id), w)
    return w


def tab_lock(window_id: str) -> asyncio.Lock:
    # Keyed by socket and running loop: a lock that has been contended is bound to its loop.
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    return _locks.setdefault((os.environ.get("CLARVIS_TMUX_SOCKET"), window_id, loop), asyncio.Lock())
