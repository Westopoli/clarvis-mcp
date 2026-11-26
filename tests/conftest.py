"""Shared fixtures: a throwaway tmux server on its own socket. NEVER touches the default server.

Every tmux call here goes through `tmux -L <socket>`; `TMUX`/`TMUX_PANE` are stripped so nothing
can fall back to the user's live session.

Environment contract the implementer must honour (read at CALL time, not import time):
  CLARVIS_TMUX_SOCKET   tmux `-L` socket name (unset = default server; tests always set it)
  CLARVIS_TMUX_SESSION  tmux session holding the tabs (default "main")
  CLARVIS_AUDIT_PATH    audit JSONL path
  CLARVIS_CLAUDE_HOME   stands in for ~/.claude when discovering installed skills
  CLARVIS_CONFIG_DIR    config dir (config.toml, passphrase); tests point it at a temp dir
  CLARVIS_STATE_DIR     state dir (oauth.json, audit, summaries); tests point it at a temp dir
  CLARVIS_TETHER_DIR    stands in for ~/.config/tether (init --import-tether); tests point it at a temp dir
  CLARVIS_ALLOW_ALL     "1" = every tab and dir allowed (test-only; serve refuses it without --insecure-local);
                        set for every test by `clarvis_dirs`, removed by the `allow_list` fixture

Tests never read the real config, state or passphrase (DESIGN Release setup): the directories above and the
finer overrides are set at conftest import (so collection-time imports see them) and again per test by the
autouse `clarvis_dirs` fixture, to fresh temp dirs holding TEST_PASSPHRASE.
"""
from __future__ import annotations

import atexit
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

TESTS = Path(__file__).parent
FIXTURES = TESTS / "fixtures"
FAKE_CLAUDE = TESTS / "fake_claude.py"
SESSION = "main"

TEST_PASSPHRASE = "test-passphrase-not-real-0123"

# Finer env overrides that, unset, would derive from HOME-based defaults; each is pointed inside the temp dirs.
_FINE = {
    "CLARVIS_PASSPHRASE_FILE": ("config", "passphrase"),
    "CLARVIS_ARTIFACTS_FILE": ("config", "artifacts.json"),
    "CLARVIS_AUDIT_PATH": ("state", "audit.jsonl"),
    "CLARVIS_SUMMARIES_DIR": ("state", "summaries"),
}
_UNSET = ("CLARVIS_PUBLIC_URL", "CLARVIS_HOST", "CLARVIS_PORT", "CLARVIS_PROJECTS_FILE")


@dataclass
class ClarvisDirs:
    config: Path
    state: Path
    tether: Path
    passphrase: str = TEST_PASSPHRASE


def _make_dirs(root: Path) -> tuple[dict[str, str], ClarvisDirs]:
    cfg, st, tether = root / "clarvis-config", root / "clarvis-state", root / "tether-absent"
    for d in (cfg, st):
        d.mkdir(parents=True, exist_ok=True)
        d.chmod(0o700)
    pf = cfg / "passphrase"
    pf.write_text(TEST_PASSPHRASE + "\n")
    pf.chmod(0o600)
    env = {"CLARVIS_CONFIG_DIR": str(cfg), "CLARVIS_STATE_DIR": str(st), "CLARVIS_TETHER_DIR": str(tether)}
    for k, (which, name) in _FINE.items():
        env[k] = str((cfg if which == "config" else st) / name)
    return env, ClarvisDirs(cfg, st, tether)


_SESSION_ROOT = Path(tempfile.mkdtemp(prefix="clarvis-test-dirs-"))
atexit.register(shutil.rmtree, _SESSION_ROOT, True)
os.environ.update(_make_dirs(_SESSION_ROOT)[0])
for _k in _UNSET:
    os.environ.pop(_k, None)


@pytest.fixture(autouse=True)
def clarvis_dirs(tmp_path, monkeypatch) -> ClarvisDirs:
    """Fresh config/state dirs (0700) with TEST_PASSPHRASE (0600) for every test; never the real ones.

    CLARVIS_ALLOW_ALL=1 by default (DESIGN Security posture: the test-only switch), so tests written before the
    allow-list keep their meaning. Tests of the allow-list itself opt out through the `allow_list` fixture."""
    env, dirs = _make_dirs(tmp_path / "_clarvis")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    for k in _UNSET:
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("CLARVIS_ALLOW_ALL", "1")
    return dirs


@pytest.fixture
def allow_list(clarvis_dirs, monkeypatch):
    """Opt out of CLARVIS_ALLOW_ALL: the allow-list is in force and config.toml has no [allow] (allows nothing).
    Returns write(tabs=None, dirs=None, extra=""): rewrites the temp config.toml as `extra` (top-level keys or
    other tables such as [confirm]/[limits]) followed by an [allow] table holding the given lists; with tabs and
    dirs both None no [allow] table is written."""
    monkeypatch.delenv("CLARVIS_ALLOW_ALL", raising=False)

    def write(tabs=None, dirs=None, extra: str = "") -> Path:
        body = extra
        if tabs is not None or dirs is not None:
            body += "\n[allow]\n"
            if tabs is not None:
                body += f"tabs = {json.dumps(tabs)}\n"
            if dirs is not None:
                body += f"dirs = {json.dumps([str(d) for d in dirs])}\n"
        f = clarvis_dirs.config / "config.toml"
        f.write_text(body)
        return f

    return write


def fixture_text(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


@dataclass
class Tab:
    index: int
    name: str


class TmuxEnv:
    """Sync helper around the throwaway server (test-side only; clarvis-mcp code is async)."""

    def __init__(self, socket: str, binroot: Path, workdir: Path):
        self.socket = socket
        self.session = SESSION
        self.workdir = workdir
        self.binroot = binroot
        self._n = 0
        self.env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
        # A `claude` executable on PATH whose argv[0] is "claude", so tmux reports
        # pane_current_command == "claude" like the real thing.
        wrapper = binroot / "claude"
        wrapper.write_text(
            "#!/bin/bash\n"
            f'exec -a claude {shlex.quote(sys.executable)} {shlex.quote(str(FAKE_CLAUDE))} "$@"\n'
        )
        wrapper.chmod(0o755)
        self.wrapper = wrapper

    def tmux(self, *args: str, check: bool = True) -> str:
        r = subprocess.run(
            ["tmux", "-L", self.socket, *args], capture_output=True, text=True, env=self.env
        )
        if check and r.returncode != 0:
            raise RuntimeError(f"tmux {args}: {r.stderr}")
        return r.stdout

    def start(self) -> None:
        self.tmux(
            "new-session", "-d", "-s", self.session, "-n", "base", "-x", "120", "-y", "40",
            "env PS1='base$ ' sh",
        )
        self.tmux("set-option", "-g", "remain-on-exit", "off")

    def stop(self) -> None:
        subprocess.run(["tmux", "-L", self.socket, "kill-server"], capture_output=True, env=self.env)

    def _new(self, name: str, command: str) -> Tab:
        out = self.tmux(
            "new-window", "-t", f"{self.session}:", "-n", name, "-P", "-F", "#{window_index}", command
        )
        return Tab(index=int(out.strip()), name=name)

    def claude(self, name: str = "claude", *flags: str) -> Tab:
        cmd = f"PATH={shlex.quote(str(self.binroot))}:$PATH exec claude " + " ".join(map(shlex.quote, flags))
        tab = self._new(name, cmd)
        self.wait_for(tab, "fake claude ready", 5)
        return tab

    def impostor(self, name: str = "impostor", *flags: str) -> Tab:
        """The fake claude run as plain `python3 fake_claude.py`: draws a perfect Claude box but the
        pane command is not `claude` and there is no claude child, so clarvis-mcp must refuse it."""
        cmd = " ".join(map(shlex.quote, [sys.executable, str(FAKE_CLAUDE), *flags]))
        tab = self._new(name, cmd)
        self.wait_for(tab, "fake claude ready", 5)
        return tab

    def shell(self, name: str = "shell") -> Tab:
        tab = self._new(name, "env PS1='plain$ ' bash --norc --noprofile -i")
        self.wait_for(tab, "plain$", 5)
        return tab

    def text(self, tab: Tab | int) -> str:
        idx = tab.index if isinstance(tab, Tab) else tab
        return self.tmux("capture-pane", "-p", "-J", "-t", f"{self.session}:{idx}")

    def ansi(self, tab: Tab | int) -> str:
        idx = tab.index if isinstance(tab, Tab) else tab
        return self.tmux("capture-pane", "-p", "-e", "-J", "-t", f"{self.session}:{idx}")

    def wait_for(self, tab: Tab | int, needle: str, timeout: float = 3.0) -> str:
        end = time.time() + timeout
        txt = ""
        while time.time() < end:
            txt = self.text(tab)
            if needle in txt:
                return txt
            time.sleep(0.05)
        raise AssertionError(f"{needle!r} not in pane after {timeout}s:\n{txt}")

    def wait_gone(self, tab: Tab | int, needle: str, timeout: float = 3.0) -> str:
        end = time.time() + timeout
        txt = ""
        while time.time() < end:
            txt = self.text(tab)
            if needle not in txt:
                return txt
            time.sleep(0.05)
        raise AssertionError(f"{needle!r} still in pane after {timeout}s:\n{txt}")

    def keys(self, tab: Tab | int, *keys: str, literal: bool = False) -> None:
        idx = tab.index if isinstance(tab, Tab) else tab
        args = ["send-keys", "-t", f"{self.session}:{idx}"]
        if literal:
            args.append("-l")
        self.tmux(*args, *keys)
        time.sleep(0.15)


@pytest.fixture
def tmux_env(tmp_path, monkeypatch):
    socket = f"clarvis-test-{os.getpid()}"
    binroot = tmp_path / "bin"
    binroot.mkdir()
    work = tmp_path / "work"
    work.mkdir()
    env = TmuxEnv(socket, binroot, work)
    env.stop()  # stale server from a crashed run with a reused pid
    env.start()
    monkeypatch.delenv("TMUX", raising=False)
    monkeypatch.delenv("TMUX_PANE", raising=False)
    monkeypatch.setenv("CLARVIS_TMUX_SOCKET", socket)
    monkeypatch.setenv("CLARVIS_TMUX_SESSION", SESSION)
    try:
        yield env
    finally:
        env.stop()


@pytest.fixture
def audit_path(tmp_path, monkeypatch) -> Path:
    p = tmp_path / "audit.jsonl"
    monkeypatch.setenv("CLARVIS_AUDIT_PATH", str(p))
    return p


@pytest.fixture
def audit_lines(audit_path):
    def read() -> list[dict]:
        if not audit_path.exists():
            return []
        return [json.loads(l) for l in audit_path.read_text().splitlines() if l.strip()]

    return read


@pytest.fixture
def claude_home(tmp_path, monkeypatch) -> Path:
    home = tmp_path / "claude_home"
    (home / "skills" / "investigate").mkdir(parents=True)
    (home / "skills" / "investigate" / "SKILL.md").write_text("---\nname: investigate\n---\n")
    monkeypatch.setenv("CLARVIS_CLAUDE_HOME", str(home))
    return home


def read_keylog(path) -> list[dict]:
    """Keys the fake claude received (`--keylog PATH`); [] if none/never created."""
    p = Path(path)
    if not p.exists():
        return []
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


@pytest.fixture
def keylog(tmp_path):
    return tmp_path / "keys.jsonl"


# ---- real pty-attached tmux clients (R13): wheel hammer and stacked-prompt probe ------------------------------

import fcntl  # noqa: E402
import pty  # noqa: E402
import select  # noqa: E402
import struct  # noqa: E402
import termios  # noqa: E402
import threading  # noqa: E402

WHEEL_UP = b"\x1b[<64;10;10M"  # SGR mouse wheel-up at (10,10): what a trackpad scroll sends to the client


class PtyClient:
    """A real `tmux attach` on a pty of the throwaway server. Its input is the user's terminal: tests write
    mouse-wheel escape sequences or Escape into it, exactly what a real terminal does."""

    def __init__(self, env: TmuxEnv):
        self.env = env
        self._known = set(self.all_names())
        self.master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
        self.proc = subprocess.Popen(
            ["tmux", "-L", env.socket, "attach", "-t", env.session], stdin=slave, stdout=slave, stderr=slave,
            env=dict(env.env, TERM="xterm-256color"), start_new_session=True)
        os.close(slave)
        self._stop = threading.Event()
        self._drainer = threading.Thread(target=self._drain, daemon=True)
        self._drainer.start()
        before = time.time()
        while time.time() < before + 5 and self.name is None:
            time.sleep(0.05)
        assert self.name, "could not attach a pty client to the throwaway server"
        time.sleep(0.3)

    def _drain(self):
        while True:
            try:
                if select.select([self.master], [], [], 0.2)[0]:
                    if not os.read(self.master, 65536):
                        return
                elif self._stop.is_set():
                    return
            except OSError:
                return

    def all_names(self) -> list[str]:
        return self.env.tmux("list-clients", "-F", "#{client_name}", check=False).split()

    @property
    def name(self) -> str | None:
        """tmux's name for this client (its tty): the client that appeared after this object was created."""
        if "_name" not in self.__dict__:
            new = [n for n in self.all_names() if n not in self._known]
            if not new:
                return None
            self._name = new[0]
        return self._name

    def write(self, data: bytes) -> None:
        try:
            os.write(self.master, data)
        except OSError:
            pass

    def wheel_hammer(self, interval: float = 0.004) -> "WheelHammer":
        return WheelHammer(self, interval)

    def escapes_needed(self, tab, limit: int = 60) -> int:
        """Put `tab`'s pane in copy-mode, then press Escape on this client (`send-keys -K -c`: a bare ESC byte on the
        pty is held back by tmux's input parser) until the pane leaves the mode. With no command-prompt open on
        the client the answer is 1; every stacked prompt costs one more. limit + 1 means the pane never got free."""
        target = f"{self.env.session}:{tab.index if isinstance(tab, Tab) else tab}"
        self.env.tmux("copy-mode", "-t", target)
        for n in range(1, limit + 1):
            self.env.tmux("send-keys", "-K", "-c", self.name, "Escape", check=False)
            time.sleep(0.1)
            if self.env.tmux("display", "-p", "-t", target, "#{pane_in_mode}").strip() == "0":
                return n
        return limit + 1

    def stop(self):
        self._stop.set()
        self.proc.kill()
        self.proc.wait()
        self._drainer.join(2)
        os.close(self.master)


class WheelHammer:
    """Context manager: writes wheel-up events to the client every `interval` s from a thread."""

    def __init__(self, client: PtyClient, interval: float):
        self.client, self.interval, self.count = client, interval, 0
        self._stop = threading.Event()
        self._th = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self._stop.is_set():
            self.client.write(WHEEL_UP)
            self.count += 1
            time.sleep(self.interval)

    def __enter__(self):
        self._th.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._th.join(2)


@pytest.fixture
def pty_clients(tmux_env):
    """Factory: `attach()` returns a new PtyClient. The server gets mouse on, emacs keys, escape-time 0 and a
    WheelUpPane binding that enters copy-mode, as on a real desktop. All clients are killed at teardown."""
    made: list[PtyClient] = []
    tmux_env.tmux("set-option", "-g", "mouse", "on")
    tmux_env.tmux("set-option", "-g", "mode-keys", "emacs")
    tmux_env.tmux("set-option", "-g", "escape-time", "0")
    tmux_env.tmux("bind-key", "-n", "WheelUpPane", "copy-mode", "-e")

    def attach() -> PtyClient:
        c = PtyClient(tmux_env)
        made.append(c)
        return c

    yield attach
    for c in made:
        c.stop()


@pytest.fixture
def pty_client(pty_clients) -> PtyClient:
    return pty_clients()
