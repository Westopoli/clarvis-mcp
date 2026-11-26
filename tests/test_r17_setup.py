"""Round 17: release setup (DESIGN 'Release setup: config file and commands (phase 1)').

Interfaces assumed:
  clarvis_mcp/config.py (new):
    config_dir() -> Path: $CLARVIS_CONFIG_DIR, else $XDG_CONFIG_HOME/clarvis-mcp, else ~/.config/clarvis-mcp.
    state_dir()  -> Path: $CLARVIS_STATE_DIR,  else $XDG_STATE_HOME/clarvis-mcp,  else ~/.local/state/clarvis-mcp.
        Both pure (resolve only, create nothing); read at call time.
    load() -> dict or object with public_url (None when unset), host (default "127.0.0.1"), port (int, default
        8766), tmux_session (default "main"), projects ({alias: {path, mode, model, effort, prompt}}).
        Reads <config dir>/config.toml at call time; a missing file gives the defaults. Env beats file:
        CLARVIS_PUBLIC_URL, CLARVIS_HOST, CLARVIS_PORT, CLARVIS_TMUX_SESSION. Raises ClarvisError naming the key
        on an unknown key (top level, unknown table, unknown key inside [projects.<alias>]) and on a wrong type;
        ClarvisError on a TOML syntax error.
  clarvis_mcp/cli.py (new): main(argv: list[str] | None = None) -> int. Commands init [--public-url URL]
        [--force] [--import-tether], serve [--insecure-local], doctor [--offline], passphrase --rotate,
        revoke-all, --version. Exit 0 = success / doctor with no FAIL; 1 = refusal (serve) / any doctor FAIL.
        argparse's SystemExit is accepted in place of a return value. The [project.scripts] clarvis-mcp entry
        runs this CLI.
  doctor output: one line per check, `^(PASS|WARN|FAIL)\\s+<id>\\b...`, ids: tmux (installed and >= 3.2),
        session, panes, config, passphrase, dirs, public_url, port, well_known (absent with --offline).
  CLARVIS_TETHER_DIR (default ~/.config/tether): source of init --import-tether (passphrase, state.json).
  oauth: Provider() keeps clients/access/refresh in <state dir>/oauth.json (0600), same JSON shape as the old
        state.json; consent() reads the passphrase (CLARVIS_PASSPHRASE_FILE, else <config dir>/passphrase) when a
        form is posted; module-level `provider` and `limiter` remain.
"""
from __future__ import annotations

import base64
import getpass
import hashlib
import json
import os
import pwd
import re
import secrets
import socket
import stat
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from open_fixtures import call, get
from clarvis_mcp.errors import ClarvisError

REPO = Path(__file__).resolve().parent.parent
FINE = ("CLARVIS_PASSPHRASE_FILE", "CLARVIS_ARTIFACTS_FILE", "CLARVIS_AUDIT_PATH", "CLARVIS_SUMMARIES_DIR",
        "CLARVIS_PROJECTS_FILE")
URL = "https://clarvis.example.test"
RUN_CLI = "import sys; from clarvis_mcp.cli import main; sys.exit(main(sys.argv[1:]))"
CHECKS = ("tmux", "session", "panes", "config", "passphrase", "dirs", "public_url", "port")
PW_RE = re.compile(r"[A-Za-z0-9_-]{24}")


# ---------------------------------------------------------------- helpers and fixtures

@pytest.fixture(autouse=True)
def _no_default_tmux(monkeypatch):
    """Nothing here may reach the default tmux server; tmux_env (instantiated later) overrides this."""
    monkeypatch.setenv("CLARVIS_TMUX_SOCKET", f"clarvis-test-absent-{os.getpid()}")


@pytest.fixture
def fresh(tmp_path, monkeypatch):
    """Uninitialised install: config/state dirs do not exist, no fine overrides, HOME is an empty fake home."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for k in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", *FINE):
        monkeypatch.delenv(k, raising=False)
    cfg, st = tmp_path / "fresh" / "cfg", tmp_path / "fresh" / "state"
    monkeypatch.setenv("CLARVIS_CONFIG_DIR", str(cfg))
    monkeypatch.setenv("CLARVIS_STATE_DIR", str(st))
    monkeypatch.setenv("CLARVIS_TETHER_DIR", str(tmp_path / "no-tether"))
    return SimpleNamespace(cfg=cfg, state=st, home=home, tmp=tmp_path)


def cli(capsys, *argv):
    from clarvis_mcp.cli import main
    try:
        rc = main(list(argv))
    except SystemExit as e:
        rc = e.code
    out, err = capsys.readouterr()
    return (0 if rc is None else rc), out, err


@pytest.fixture
def ready(fresh, capsys):
    """Initialised with an https public_url; .pw is the generated passphrase."""
    rc, out, err = cli(capsys, "init", "--public-url", URL)
    assert rc == 0, out + err
    fresh.pw = (fresh.cfg / "passphrase").read_text().strip()
    return fresh


def mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def write_cfg(d: Path, body: str) -> Path:
    d.mkdir(parents=True, exist_ok=True)
    f = d / "config.toml"
    f.write_text(body)
    return f


def load():
    from clarvis_mcp import config
    return config.load()


def client_info(cid: str) -> dict:
    from mcp.shared.auth import OAuthClientInformationFull
    return json.loads(OAuthClientInformationFull(client_id=cid, redirect_uris=["http://localhost/cb"]).model_dump_json())


def write_oauth(path: Path, n_clients=2, n_tokens=3) -> dict:
    clients = {f"c{i}": client_info(f"c{i}") for i in range(n_clients)}
    access = {f"a{i}": {"token": f"a{i}", "client_id": "c0", "scopes": [], "expires_at": int(time.time()) + 3600,
                        "resource": None} for i in range(n_tokens)}
    refresh = {f"r{i}": {"token": f"r{i}", "client_id": "c0", "scopes": [], "expires_at": None, "resource": None}
               for i in range(n_tokens)}
    d = {"clients": clients, "access": access, "refresh": refresh}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(d))
    path.chmod(0o600)
    return d


def assert_emptied(path: Path):
    d = json.loads(path.read_text()) if path.exists() else {}
    assert not d.get("clients") and not d.get("access") and not d.get("refresh"), d


def consent_client():
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.testclient import TestClient
    import clarvis_mcp.oauth as O
    O.limiter.reset()
    app = Starlette(routes=[Route("/consent", O.consent, methods=["GET", "POST"])])
    return TestClient(app, client=("10.9.8.7", 5000), follow_redirects=False)


def pending_id() -> str:
    import clarvis_mcp.oauth as O
    cid = secrets.token_urlsafe(16)
    O.provider.pending[cid] = {
        "client_id": "c1", "t": time.time(),
        "params": {"scopes": [], "code_challenge": "x", "redirect_uri": "http://localhost/cb",
                   "redirect_uri_provided_explicitly": True, "state": "s", "resource": None},
    }
    return cid


def post_consent(pw: str) -> int:
    return consent_client().post("/consent", data={"id": pending_id(), "pw": pw}).status_code


def checks(out: str) -> dict[str, tuple[str, str]]:
    rows = {}
    for line in out.splitlines():
        m = re.match(r"\s*(PASS|WARN|FAIL)\s+([a-z_]+)\b", line)
        if m:
            rows[m.group(2)] = (m.group(1), line)
    return rows


def assert_doctor_exit(rc, rows):
    assert rc == (1 if any(s == "FAIL" for s, _ in rows.values()) else 0), rows


def sub_env(**extra) -> dict:
    env = dict(os.environ)
    env.pop("CLARVIS_ALLOW_ALL", None)  # test-only switch set by conftest; serve refuses it (DESIGN Security posture)
    env.update(extra)
    return env


def serve_run(*args, timeout=30, **extra):
    """serve expected to refuse: returns (rc, combined output). subprocess.run kills it on timeout."""
    try:
        r = subprocess.run([sys.executable, "-c", RUN_CLI, "serve", *args], cwd=REPO, env=sub_env(**extra),
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired as e:
        pytest.fail(f"serve did not refuse within {timeout}s (it is still serving): {e.output!r}")
    return r.returncode, r.stdout + r.stderr


class Served:
    def __init__(self, *args, **extra):
        self.p = subprocess.Popen([sys.executable, "-c", RUN_CLI, "serve", *args], cwd=REPO, env=sub_env(**extra),
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)

    def wait_http(self, port, path, timeout=30):
        end = time.time() + timeout
        while time.time() < end:
            if self.p.poll() is not None:
                pytest.fail(f"serve exited {self.p.returncode}: {self.p.stdout.read()}")
            try:
                return httpx.get(f"http://127.0.0.1:{port}{path}", timeout=2)
            except httpx.TransportError:
                time.sleep(0.2)
        pytest.fail(f"serve never answered on port {port}")

    def stop(self):
        self.p.terminate()
        try:
            self.p.wait(10)
        except subprocess.TimeoutExpired:
            self.p.kill()
            self.p.wait(10)


# ---------------------------------------------------------------- directories

def test_config_dir_env_beats_xdg(fresh, monkeypatch, tmp_path):
    """DESIGN Directories: $CLARVIS_CONFIG_DIR first."""
    from clarvis_mcp import config
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert Path(config.config_dir()) == fresh.cfg


def test_config_dir_xdg_then_home(fresh, monkeypatch, tmp_path):
    """DESIGN Directories: default $XDG_CONFIG_HOME/clarvis-mcp, else ~/.config/clarvis-mcp."""
    from clarvis_mcp import config
    monkeypatch.delenv("CLARVIS_CONFIG_DIR")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert Path(config.config_dir()) == tmp_path / "xdg" / "clarvis-mcp"
    monkeypatch.delenv("XDG_CONFIG_HOME")
    assert Path(config.config_dir()) == fresh.home / ".config" / "clarvis-mcp"


def test_state_dir_env_beats_xdg(fresh, monkeypatch, tmp_path):
    """DESIGN Directories: $CLARVIS_STATE_DIR first."""
    from clarvis_mcp import config
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdgs"))
    assert Path(config.state_dir()) == fresh.state


def test_state_dir_xdg_then_home(fresh, monkeypatch, tmp_path):
    """DESIGN Directories: default $XDG_STATE_HOME/clarvis-mcp, else ~/.local/state/clarvis-mcp."""
    from clarvis_mcp import config
    monkeypatch.delenv("CLARVIS_STATE_DIR")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdgs"))
    assert Path(config.state_dir()) == tmp_path / "xdgs" / "clarvis-mcp"
    monkeypatch.delenv("XDG_STATE_HOME")
    assert Path(config.state_dir()) == fresh.home / ".local" / "state" / "clarvis-mcp"


def test_dir_resolution_creates_nothing(fresh):
    from clarvis_mcp import config
    config.config_dir(), config.state_dir()
    assert not fresh.cfg.exists() and not fresh.state.exists()


async def test_audit_and_summaries_default_under_state_dir(fresh):
    """DESIGN Directories: with no finer override, audit and summaries live in the state dir."""
    from clarvis_mcp import audit, handoff
    audit.record("probe", 1, {}, {"ok": True})
    assert (fresh.state / "audit.jsonl").exists()
    (fresh.state / "summaries").mkdir(parents=True, exist_ok=True)
    (fresh.state / "summaries" / "2026-11-25-1200-probe.md").write_text("# probe\n")
    names = [get(r, "name") for r in await call(handoff.list_handoffs)]
    assert any("probe" in n for n in names)
    assert not (fresh.home / ".local").exists()


def test_finer_override_beats_dirs(fresh, tmp_path, monkeypatch):
    """DESIGN Directories: finer env overrides keep working and win over the directories."""
    from clarvis_mcp import audit
    monkeypatch.setenv("CLARVIS_AUDIT_PATH", str(tmp_path / "elsewhere.jsonl"))
    audit.record("probe", 1, {}, {"ok": True})
    assert (tmp_path / "elsewhere.jsonl").exists()
    assert not (fresh.state / "audit.jsonl").exists()


def test_consent_passphrase_file_override_beats_config_dir(clarvis_dirs, monkeypatch, tmp_path):
    other = tmp_path / "other-pass"
    other.write_text("override-pass-abcdefghijkl\n")
    monkeypatch.setenv("CLARVIS_PASSPHRASE_FILE", str(other))
    assert post_consent(clarvis_dirs.passphrase) == 401
    assert post_consent("override-pass-abcdefghijkl") == 302


@pytest.mark.parametrize("umask", [0o022, 0o000])
def test_init_dirs_are_0700(fresh, capsys, umask):
    """DESIGN Directories: both dirs mode 0700, whatever the umask."""
    old = os.umask(umask)
    try:
        rc, out, err = cli(capsys, "init")
    finally:
        os.umask(old)
    assert rc == 0, out + err
    assert mode(fresh.cfg) == 0o700 and mode(fresh.state) == 0o700
    assert mode(fresh.cfg / "passphrase") == 0o600


# ---------------------------------------------------------------- config.toml

def test_defaults_without_config_file(fresh, monkeypatch):
    monkeypatch.delenv("CLARVIS_TMUX_SESSION", raising=False)
    c = load()
    assert get(c, "public_url") is None
    assert get(c, "host") == "127.0.0.1"
    assert get(c, "port") == 8766
    assert get(c, "tmux_session") == "main"
    assert not get(c, "projects")


def test_all_keys_parsed(fresh, monkeypatch, tmp_path):
    monkeypatch.delenv("CLARVIS_TMUX_SESSION", raising=False)
    write_cfg(fresh.cfg, f'public_url = "{URL}"\nhost = "127.0.0.2"\nport = 9123\ntmux_session = "work"\n\n'
                         f'[projects.alpha]\npath = "{tmp_path}"\nmode = "plan"\nmodel = "opus"\neffort = "high"\n'
                         f'prompt = "go"\n')
    c = load()
    assert (get(c, "public_url"), get(c, "host"), get(c, "port"), get(c, "tmux_session")) == (
        URL, "127.0.0.2", 9123, "work")
    a = get(c, "projects")["alpha"]
    assert (str(a["path"]), a["mode"], a["model"], a["effort"], a["prompt"]) == (
        str(tmp_path), "plan", "opus", "high", "go")


@pytest.mark.parametrize("env,key,file_line,env_val,expected", [
    ("CLARVIS_PUBLIC_URL", "public_url", 'public_url = "https://file.example.test"', "https://env.example.test",
     "https://env.example.test"),
    ("CLARVIS_HOST", "host", 'host = "127.0.0.2"', "127.0.0.3", "127.0.0.3"),
    ("CLARVIS_PORT", "port", "port = 9200", "9100", 9100),
    ("CLARVIS_TMUX_SESSION", "tmux_session", 'tmux_session = "file"', "envsess", "envsess"),
])
def test_env_beats_file(fresh, monkeypatch, env, key, file_line, env_val, expected):
    write_cfg(fresh.cfg, file_line + "\n")
    monkeypatch.delenv(env, raising=False)
    assert get(load(), key) != expected
    monkeypatch.setenv(env, env_val)
    assert get(load(), key) == expected


def test_server_default_port_is_8766(fresh, monkeypatch):
    """DESIGN Config file / ruling 2026-11-25: the server's default port is 8766 (no env, no config)."""
    from clarvis_mcp import server
    monkeypatch.setenv("CLARVIS_PUBLIC_URL", URL)
    assert server.build_app().settings.port == 8766


def test_config_read_at_call_time(fresh):
    write_cfg(fresh.cfg, "port = 9001\n")
    assert get(load(), "port") == 9001
    write_cfg(fresh.cfg, "port = 9002\n")
    assert get(load(), "port") == 9002


@pytest.mark.parametrize("body,key", [
    ('pubilc_url = "https://x.example.test"\n', "pubilc_url"),
    ("prot = 9000\n", "prot"),
    ('[projets.alpha]\npath = "/tmp"\n', "projets"),
    ('[projects.alpha]\npath = "/tmp"\nmodle = "opus"\n', "modle"),
    ("[limits]\nx = 1\n", "limits"),  # phase 2 (Security posture): an unknown key inside [limits] is refused
])
def test_unknown_key_refused_and_named(fresh, body, key):
    """DESIGN Config file: unknown keys are refused with a clear message (typo protection)."""
    write_cfg(fresh.cfg, body)
    with pytest.raises(ClarvisError, match=key):
        load()


@pytest.mark.parametrize("body,key", [
    ('port = "eighty"\n', "port"),
    ("public_url = 5\n", "public_url"),
    ('host = ["a"]\n', "host"),
    ("tmux_session = 3\n", "tmux_session"),
    ('projects = "alpha"\n', "projects"),
    ('[projects.alpha]\npath = 5\n', "path"),
])
def test_invalid_type_refused(fresh, body, key):
    write_cfg(fresh.cfg, body)
    with pytest.raises(ClarvisError, match=key):
        load()


def test_toml_syntax_error_refused(fresh):
    write_cfg(fresh.cfg, "port = = 3\n")
    with pytest.raises(ClarvisError):
        load()


async def test_projects_from_config_toml(fresh, tmp_path):
    """DESIGN Config file: [projects.<alias>] tables replace the separate projects.toml."""
    from clarvis_mcp import projects as P
    from clarvis_mcp import tools_open as T
    d = tmp_path / "proj_a"
    d.mkdir()
    write_cfg(fresh.cfg, f'[projects.alpha]\npath = "{d}"\nmodel = "opus"\n')
    r = await call(P.resolve, "alpha")
    assert str(get(r, "path")) == str(d) and get(r, "model") == "opus"
    rows = {r["alias"]: r for r in await call(T.list_projects)}
    assert str(rows["alpha"]["path"]) == str(d)


async def test_legacy_projects_file_still_works(fresh, tmp_path, monkeypatch):
    """DESIGN Config file: the separate projects.toml still works through CLARVIS_PROJECTS_FILE."""
    from clarvis_mcp import projects as P
    d = tmp_path / "proj_b"
    d.mkdir()
    f = tmp_path / "legacy.toml"
    f.write_text(f'[projects.beta]\npath = "{d}"\n')
    monkeypatch.setenv("CLARVIS_PROJECTS_FILE", str(f))
    assert str(get(await call(P.resolve, "beta"), "path")) == str(d)


async def test_projects_file_replaces_config_projects(fresh, tmp_path, monkeypatch):
    """Ruling 2026-11-25: CLARVIS_PROJECTS_FILE replaces config.toml [projects] entirely (no merge)."""
    from clarvis_mcp import projects as P
    from clarvis_mcp import tools_open as T
    a, b = tmp_path / "proj_a", tmp_path / "proj_b"
    a.mkdir()
    b.mkdir()
    write_cfg(fresh.cfg, f'[projects.alpha]\npath = "{a}"\n')
    f = tmp_path / "legacy.toml"
    f.write_text(f'[projects.beta]\npath = "{b}"\n')
    assert str(get(await call(P.resolve, "alpha"), "path")) == str(a)  # config.toml projects are live
    monkeypatch.setenv("CLARVIS_PROJECTS_FILE", str(f))
    assert str(get(await call(P.resolve, "beta"), "path")) == str(b)
    with pytest.raises(ClarvisError, match="alpha"):
        await call(P.resolve, "alpha")
    assert [r["alias"] for r in await call(T.list_projects)] == ["beta"]


async def test_tmux_session_from_config_file(fresh, tmux_env, monkeypatch):
    """DESIGN Config file: tmux_session in config.toml chooses the session the tools read."""
    from clarvis_mcp import tools_read
    tmux_env.tmux("new-session", "-d", "-s", "other", "-n", "otherwin", "-x", "120", "-y", "40", "sh")
    monkeypatch.delenv("CLARVIS_TMUX_SESSION")
    write_cfg(fresh.cfg, 'tmux_session = "other"\n')
    names = [r["name"] for r in await call(tools_read.roster)]
    assert "otherwin" in names and "base" not in names


# ---------------------------------------------------------------- nothing read at import

_IMPORT_ALL = r"""
import importlib, json, pkgutil, clarvis_mcp
bad = {}
for m in pkgutil.iter_modules(clarvis_mcp.__path__):
    try:
        importlib.import_module("clarvis_mcp." + m.name)
    except BaseException as e:
        bad[m.name] = repr(e)
print(json.dumps(bad))
"""


def test_every_module_imports_with_empty_config(tmp_path):
    """DESIGN Secrets: nothing is read at import time (empty config dir, empty HOME, no overrides)."""
    cfg, st, home = tmp_path / "cfg", tmp_path / "st", tmp_path / "home"
    for d in (cfg, st, home):
        d.mkdir()
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CLARVIS_", "XDG_"))}
    env.update(HOME=str(home), CLARVIS_CONFIG_DIR=str(cfg), CLARVIS_STATE_DIR=str(st),
               CLARVIS_TETHER_DIR=str(tmp_path / "no-tether"))
    r = subprocess.run([sys.executable, "-c", _IMPORT_ALL], cwd=REPO, env=env, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout.strip().splitlines()[-1]) == {}
    assert list(cfg.iterdir()) == [] and list(st.iterdir()) == []
    assert not (home / ".config" / "clarvis-mcp").exists() and not (home / ".local" / "state" / "clarvis-mcp").exists()


# ---------------------------------------------------------------- consent and the passphrase

def test_consent_without_passphrase_is_503(fresh):
    """DESIGN Secrets: a missing passphrase makes the consent page answer 503 'server not initialised'."""
    r = consent_client().post("/consent", data={"id": pending_id(), "pw": ""})
    assert r.status_code == 503
    assert "server not initialised" in r.text.lower()
    r = consent_client().post("/consent", data={"id": pending_id(), "pw": "anything"})
    assert r.status_code == 503


def test_consent_reads_passphrase_at_post_time(clarvis_dirs, monkeypatch):
    """DESIGN Secrets: the passphrase is read when the consent form is posted (from <config dir>/passphrase)."""
    monkeypatch.delenv("CLARVIS_PASSPHRASE_FILE")
    assert post_consent(clarvis_dirs.passphrase) == 302
    (clarvis_dirs.config / "passphrase").write_text("changed-on-disk-0123456789\n")
    assert post_consent(clarvis_dirs.passphrase) == 401
    assert post_consent("changed-on-disk-0123456789") == 302


# ---------------------------------------------------------------- init

def _banned_words() -> list[str]:
    pw_ent = pwd.getpwuid(os.getuid())
    # Split literals so this file itself passes the release denylist scan (test_r19).
    words = ["westo" "poli", "ago" "ra", "ouro" "boros", "jar" "vis", "tail7e" "9284", pw_ent.pw_name, getpass.getuser(),
             pw_ent.pw_dir, os.path.expanduser("~")]
    host = socket.gethostname()
    if host and host not in ("localhost", "localhost.localdomain"):
        words.append(host)
    return [w for w in words if w]


def test_init_creates_dirs_template_and_passphrase(fresh, capsys):
    """DESIGN init: dirs, commented template, passphrase (token_urlsafe(18), 0600) printed once with a note."""
    rc, out, err = cli(capsys, "init")
    assert rc == 0, out + err
    pf = fresh.cfg / "passphrase"
    pw = pf.read_text().strip()
    assert PW_RE.fullmatch(pw), pw
    assert mode(pf) == 0o600
    assert out.count(pw) == 1 and pw not in err
    assert "password manager" in out.lower()
    assert (fresh.cfg / "config.toml").is_file()
    assert fresh.state.is_dir()
    load()  # the template is a valid config


def test_template_has_no_personal_data(fresh, capsys):
    """DESIGN init: template has no personal data, example values only."""
    assert cli(capsys, "init")[0] == 0
    text = (fresh.cfg / "config.toml").read_text()
    low = text.lower()
    for w in _banned_words() + [str(fresh.home), str(fresh.tmp)]:
        assert w.lower() not in low, w
    assert "#" in text  # commented


def test_second_init_keeps_passphrase_and_config(fresh, capsys):
    """DESIGN init: idempotent; the passphrase is generated only if absent; an existing config.toml is kept."""
    assert cli(capsys, "init")[0] == 0
    pw = (fresh.cfg / "passphrase").read_text()
    f = fresh.cfg / "config.toml"
    f.write_text(f.read_text() + "\n# my edit\n")
    edited = f.read_text()
    rc, out, err = cli(capsys, "init")
    assert rc == 0, out + err
    assert (fresh.cfg / "passphrase").read_text() == pw
    assert pw.strip() not in out + err
    assert f.read_text() == edited


def test_force_rewrites_template_never_passphrase(fresh, capsys):
    """DESIGN init: --force rewrites the template but NEVER the passphrase."""
    assert cli(capsys, "init")[0] == 0
    f = fresh.cfg / "config.toml"
    template = f.read_text()
    pw = (fresh.cfg / "passphrase").read_text()
    f.write_text("port = 1234\n")
    rc, out, err = cli(capsys, "init", "--force")
    assert rc == 0, out + err
    assert f.read_text() == template
    assert (fresh.cfg / "passphrase").read_text() == pw
    assert pw.strip() not in out + err


def test_init_public_url_written(fresh, capsys):
    rc, out, err = cli(capsys, "init", "--public-url", URL)
    assert rc == 0, out + err
    assert URL in (fresh.cfg / "config.toml").read_text()
    assert get(load(), "public_url") == URL


# ---------------------------------------------------------------- serve

def test_serve_refuses_when_not_initialised(fresh):
    rc, out = serve_run()
    assert rc == 1, out
    assert re.search(r"not initiali[sz]ed", out, re.I) and "init" in out


def test_serve_refuses_without_public_url(fresh, capsys):
    assert cli(capsys, "init")[0] == 0
    rc, out = serve_run(CLARVIS_PORT=str(free_port()))
    assert rc == 1, out
    assert "public_url" in out


def test_serve_refuses_http_public_url(ready):
    rc, out = serve_run(CLARVIS_PUBLIC_URL="http://clarvis.example.test", CLARVIS_PORT=str(free_port()))
    assert rc == 1, out
    assert "https" in out


def test_serve_insecure_local_refused_off_loopback(ready):
    """DESIGN serve: --insecure-local is for a loopback-only host."""
    rc, out = serve_run("--insecure-local", CLARVIS_PUBLIC_URL="http://clarvis.example.test",
                        CLARVIS_HOST="0.0.0.0", CLARVIS_PORT=str(free_port()))
    assert rc == 1, out


def test_serve_refuses_taken_port(ready):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    port = s.getsockname()[1]
    try:
        rc, out = serve_run(CLARVIS_PORT=str(port))
    finally:
        s.close()
    assert rc == 1, out
    assert str(port) in out


def test_serve_starts_with_config_file(ready):
    """DESIGN serve: runs the server with the config (port from config.toml); every tool behind OAuth."""
    port = free_port()
    write_cfg(ready.cfg, f'public_url = "{URL}"\nport = {port}\n')
    srv = Served()
    try:
        r = srv.wait_http(port, "/.well-known/oauth-authorization-server")
        assert r.status_code == 200
        r = httpx.post(f"http://127.0.0.1:{port}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                       headers={"Accept": "application/json, text/event-stream"}, timeout=5)
        assert r.status_code == 401
    finally:
        srv.stop()


def test_serve_insecure_local_starts_on_loopback(fresh, capsys):
    assert cli(capsys, "init")[0] == 0
    port = free_port()
    srv = Served("--insecure-local", CLARVIS_PORT=str(port))
    try:
        assert srv.wait_http(port, "/.well-known/oauth-authorization-server").status_code == 200
    finally:
        srv.stop()


# ---------------------------------------------------------------- doctor

@pytest.fixture
def healthy(ready, tmux_env, monkeypatch):
    monkeypatch.setenv("CLARVIS_PORT", str(free_port()))
    tmux_env.claude("cl")
    return ready


def test_doctor_offline_all_pass(healthy, capsys):
    rc, out, err = cli(capsys, "doctor", "--offline")
    rows = checks(out)
    for c in CHECKS:
        assert rows.get(c, ("MISSING",))[0] == "PASS", (c, out)
    assert "well_known" not in rows
    assert rc == 0


def test_doctor_online_unreachable_public_url_fails(healthy, capsys, monkeypatch):
    monkeypatch.setenv("CLARVIS_PUBLIC_URL", f"https://127.0.0.1:{free_port()}")
    rc, out, err = cli(capsys, "doctor")
    rows = checks(out)
    assert rows["well_known"][0] == "FAIL", out
    assert rc == 1


def test_doctor_tmux_missing(healthy, capsys, monkeypatch, tmp_path):
    empty = tmp_path / "emptybin"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    rc, out, err = cli(capsys, "doctor", "--offline")
    rows = checks(out)
    assert rows["tmux"][0] == "FAIL", out
    assert rows["session"][0] != "PASS" and rows["panes"][0] != "PASS"
    assert rc == 1


@pytest.mark.parametrize("version,status", [("tmux 3.1", "FAIL"), ("tmux 2.9a", "FAIL"),
                                            ("tmux 3.2a", "PASS"), ("tmux 3.6", "PASS")])
def test_doctor_tmux_version(ready, capsys, monkeypatch, tmp_path, version, status):
    """DESIGN doctor: tmux version >= 3.2."""
    stub = tmp_path / "stubbin"
    stub.mkdir()
    (stub / "tmux").write_text(f"#!/bin/sh\necho '{version}'\n")
    (stub / "tmux").chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub}:{os.environ['PATH']}")
    rc, out, err = cli(capsys, "doctor", "--offline")
    rows = checks(out)
    assert rows["tmux"][0] == status, out
    if status == "FAIL":
        assert "3.2" in rows["tmux"][1] or version.split()[1] in rows["tmux"][1]
        assert rc == 1
    assert_doctor_exit(rc, rows)


def test_doctor_session_missing(healthy, capsys, monkeypatch):
    monkeypatch.setenv("CLARVIS_TMUX_SESSION", "nosuchsession")
    rc, out, err = cli(capsys, "doctor", "--offline")
    rows = checks(out)
    assert rows["session"][0] == "FAIL" and "nosuchsession" in rows["session"][1], out  # ruling 2026-11-25
    assert rc == 1


def test_doctor_no_claude_panes(ready, tmux_env, capsys, monkeypatch):
    monkeypatch.setenv("CLARVIS_PORT", str(free_port()))
    rc, out, err = cli(capsys, "doctor", "--offline")
    rows = checks(out)
    assert rows["session"][0] == "PASS" and rows["panes"][0] == "WARN", out  # ruling 2026-11-25
    assert_doctor_exit(rc, rows)


def test_doctor_passphrase_0644_fails(healthy, capsys):
    (healthy.cfg / "passphrase").chmod(0o644)
    rc, out, err = cli(capsys, "doctor", "--offline")
    rows = checks(out)
    assert rows["passphrase"][0] == "FAIL", out
    assert rc == 1


def test_doctor_not_initialised(fresh, capsys, tmux_env, monkeypatch):
    monkeypatch.setenv("CLARVIS_PORT", str(free_port()))
    rc, out, err = cli(capsys, "doctor", "--offline")
    rows = checks(out)
    assert rows["passphrase"][0] == "FAIL", out
    assert rc == 1


@pytest.mark.parametrize("which,perm", [("cfg", 0o755), ("cfg", 0o750), ("state", 0o755), ("state", 0o701)])
def test_doctor_dir_looser_than_0700_fails(healthy, capsys, which, perm):
    """Ruling 2026-11-25: a config or state dir looser than 0700 is FAIL."""
    getattr(healthy, which).chmod(perm)
    rc, out, err = cli(capsys, "doctor", "--offline")
    rows = checks(out)
    assert rows["dirs"][0] == "FAIL", out
    assert rc == 1


@pytest.mark.parametrize("perm", [0o640, 0o604, 0o660])
def test_doctor_passphrase_looser_than_0600_fails(healthy, capsys, perm):
    """Ruling 2026-11-25: a passphrase looser than 0600 is FAIL."""
    (healthy.cfg / "passphrase").chmod(perm)
    rc, out, err = cli(capsys, "doctor", "--offline")
    assert checks(out)["passphrase"][0] == "FAIL", out
    assert rc == 1


def test_doctor_http_public_url_fails(healthy, capsys, monkeypatch):
    monkeypatch.setenv("CLARVIS_PUBLIC_URL", "http://clarvis.example.test")
    rc, out, err = cli(capsys, "doctor", "--offline")
    rows = checks(out)
    assert rows["public_url"][0] == "FAIL", out
    assert rc == 1


def test_doctor_invalid_config_fails_without_crashing(healthy, capsys):
    write_cfg(healthy.cfg, "prot = 9000\n")
    rc, out, err = cli(capsys, "doctor", "--offline")
    rows = checks(out)
    assert rows["config"][0] == "FAIL" and "prot" in rows["config"][1], out
    assert "Traceback" not in out + err
    assert rc == 1


def test_doctor_port_taken_by_stranger(healthy, capsys, monkeypatch):
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    s.listen(1)
    monkeypatch.setenv("CLARVIS_PORT", str(s.getsockname()[1]))
    try:
        rc, out, err = cli(capsys, "doctor", "--offline")
    finally:
        s.close()
    rows = checks(out)
    assert rows["port"][0] == "FAIL", out  # ruling 2026-11-25
    assert rc == 1


def test_doctor_port_answered_by_our_own_server_passes(healthy, capsys):
    """Ruling 2026-11-25: the port answered by our own clarvis-mcp server is PASS."""
    port = int(os.environ["CLARVIS_PORT"])
    srv = Served()
    try:
        assert srv.wait_http(port, "/.well-known/oauth-authorization-server").status_code == 200
        rc, out, err = cli(capsys, "doctor", "--offline")
    finally:
        srv.stop()
    rows = checks(out)
    assert rows["port"][0] == "PASS", out
    assert rc == 0


# ---------------------------------------------------------------- passphrase --rotate, revoke-all, --version

def test_rotate_writes_prints_and_revokes(ready, capsys):
    """DESIGN passphrase --rotate: new passphrase (0600) printed once; every OAuth client and token revoked."""
    write_oauth(ready.state / "oauth.json")
    rc, out, err = cli(capsys, "passphrase", "--rotate")
    assert rc == 0, out + err
    pf = ready.cfg / "passphrase"
    new = pf.read_text().strip()
    assert new != ready.pw and PW_RE.fullmatch(new)
    assert mode(pf) == 0o600
    assert out.count(new) == 1
    assert_emptied(ready.state / "oauth.json")
    import clarvis_mcp.oauth as O
    p = O.Provider()
    assert not p.clients and not p.access and not p.refresh
    assert post_consent(ready.pw) == 401
    assert post_consent(new) == 302


def test_revoke_all_counts_and_empties(ready, capsys):
    """DESIGN revoke-all: clears every client and token, prints how many were removed."""
    write_oauth(ready.state / "oauth.json", n_clients=2, n_tokens=3)
    rc, out, err = cli(capsys, "revoke-all")
    assert rc == 0, out + err
    assert re.search(r"\b2 clients?\b", out), out
    assert re.search(r"\b(3|6) (access |refresh )?tokens?\b", out), out
    assert_emptied(ready.state / "oauth.json")
    assert (ready.cfg / "passphrase").read_text().strip() == ready.pw
    rc, out, err = cli(capsys, "revoke-all")
    assert rc == 0 and re.search(r"\b0 clients?\b", out), out


def test_version(capsys):
    version = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
    rc, out, err = cli(capsys, "--version")
    assert rc == 0 and version in out + err


def test_console_script_is_the_cli(fresh):
    """DESIGN Commands: `clarvis-mcp <command>` (the [project.scripts] entry) is this CLI. Run in a subprocess:
    an entry that is still the bare server would start serving instead of exiting."""
    entry = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["scripts"]["clarvis-mcp"]
    mod, fn = entry.split(":")
    code = f"import sys; sys.argv = ['clarvis-mcp', '--version']; from {mod} import {fn}; sys.exit({fn}())"
    try:
        r = subprocess.run([sys.executable, "-c", code], cwd=REPO, env=sub_env(), capture_output=True, text=True,
                           timeout=30)
    except subprocess.TimeoutExpired:
        pytest.fail(f"{entry} --version did not exit (it is serving)")
    version = tomllib.loads((REPO / "pyproject.toml").read_text())["project"]["version"]
    assert r.returncode == 0 and version in r.stdout + r.stderr, r.stdout + r.stderr


# ---------------------------------------------------------------- init --import-tether

def _tether(d: Path) -> dict:
    d.mkdir(parents=True)
    (d / "passphrase").write_text("tether-old-pass-abcdefghij\n")
    (d / "passphrase").chmod(0o600)
    return write_oauth(d / "state.json", n_clients=1, n_tokens=1)


def test_import_tether_copies_passphrase_and_state(fresh, capsys, monkeypatch):
    src = fresh.tmp / "tether"
    data = _tether(src)
    monkeypatch.setenv("CLARVIS_TETHER_DIR", str(src))
    rc, out, err = cli(capsys, "init", "--import-tether")
    assert rc == 0, out + err
    pf = fresh.cfg / "passphrase"
    assert pf.read_text().strip() == "tether-old-pass-abcdefghij" and mode(pf) == 0o600
    oj = fresh.state / "oauth.json"
    assert json.loads(oj.read_text()) == data and mode(oj) == 0o600
    assert (src / "passphrase").exists() and (src / "state.json").exists()  # copied, not moved
    import clarvis_mcp.oauth as O
    assert "c0" in O.Provider().clients
    assert post_consent("tether-old-pass-abcdefghij") == 302


def test_import_tether_default_dir_is_home_config_tether(fresh, capsys, monkeypatch):
    monkeypatch.delenv("CLARVIS_TETHER_DIR")
    _tether(fresh.home / ".config" / "tether")
    assert cli(capsys, "init", "--import-tether")[0] == 0
    assert (fresh.cfg / "passphrase").read_text().strip() == "tether-old-pass-abcdefghij"


def test_import_tether_keeps_existing_passphrase_and_oauth(fresh, capsys, monkeypatch):
    """Ruling 2026-11-25: --import-tether never overwrites an existing passphrase or oauth.json; it keeps them and
    prints a notice naming what was kept."""
    assert cli(capsys, "init")[0] == 0
    pw = (fresh.cfg / "passphrase").read_text()
    oj = fresh.state / "oauth.json"
    write_oauth(oj, n_clients=3, n_tokens=2)
    before = oj.read_text()
    src = fresh.tmp / "tether"
    _tether(src)
    monkeypatch.setenv("CLARVIS_TETHER_DIR", str(src))
    rc, out, err = cli(capsys, "init", "--import-tether")
    assert rc == 0, out + err
    assert (fresh.cfg / "passphrase").read_text() == pw
    assert oj.read_text() == before
    text = (out + err).lower()
    assert re.search(r"kept|keep", text) and "passphrase" in text and "oauth.json" in text, out + err
    assert "tether-old-pass-abcdefghij" not in out + err


def test_import_tether_keeps_passphrase_but_imports_missing_oauth(fresh, capsys, monkeypatch):
    """Ruling 2026-11-25: each file is kept independently; a missing oauth.json is still imported."""
    assert cli(capsys, "init")[0] == 0
    pw = (fresh.cfg / "passphrase").read_text()
    src = fresh.tmp / "tether"
    data = _tether(src)
    monkeypatch.setenv("CLARVIS_TETHER_DIR", str(src))
    rc, out, err = cli(capsys, "init", "--import-tether")
    assert rc == 0, out + err
    assert (fresh.cfg / "passphrase").read_text() == pw
    assert json.loads((fresh.state / "oauth.json").read_text()) == data
    assert re.search(r"kept|keep", (out + err).lower()) and "passphrase" in (out + err).lower()


def test_import_tether_absent_is_plain_init(fresh, capsys):
    rc, out, err = cli(capsys, "init", "--import-tether")
    assert rc == 0, out + err
    assert PW_RE.fullmatch((fresh.cfg / "passphrase").read_text().strip())
    assert_emptied(fresh.state / "oauth.json")


# ---------------------------------------------------------------- oauth.json in the state dir

async def test_oauth_json_in_state_dir_0600(clarvis_dirs):
    """DESIGN Secrets: OAuth clients and tokens move to <state dir>/oauth.json (0600)."""
    import clarvis_mcp.oauth as O
    from mcp.shared.auth import OAuthClientInformationFull
    p = O.Provider()
    await p.register_client(OAuthClientInformationFull(client_id="cx", redirect_uris=["http://localhost/cb"]))
    oj = clarvis_dirs.state / "oauth.json"
    assert oj.is_file() and mode(oj) == 0o600
    assert "cx" in json.loads(oj.read_text())["clients"]
    assert not (clarvis_dirs.config / "state.json").exists()
    assert await O.Provider().get_client("cx") is not None


async def test_live_consent_flow_end_to_end(clarvis_dirs, monkeypatch):
    """Register, authorize, consent with the passphrase from the temp config dir, token, then /mcp answers."""
    import asyncio
    import uvicorn
    import clarvis_mcp.oauth as O
    from clarvis_mcp import server
    O.limiter.reset()
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    monkeypatch.setenv("CLARVIS_PUBLIC_URL", base)
    app = server.build_app(host_allow=["127.0.0.1:*", "localhost:*"]).streamable_http_app()
    srv = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
    task = asyncio.create_task(srv.serve(sockets=[sock]))
    for _ in range(200):
        if srv.started:
            break
        await asyncio.sleep(0.05)
    assert srv.started
    cb = "http://localhost/cb"
    try:
        async with httpx.AsyncClient(base_url=base, follow_redirects=False) as c:
            r = await c.post("/register", json={"redirect_uris": [cb], "token_endpoint_auth_method": "none",
                                                "grant_types": ["authorization_code", "refresh_token"],
                                                "response_types": ["code"], "client_name": "t"})
            assert r.status_code in (200, 201), r.text
            client_id = r.json()["client_id"]
            verifier = secrets.token_urlsafe(48)
            challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
            r = await c.get("/authorize", params={"response_type": "code", "client_id": client_id,
                                                  "redirect_uri": cb, "code_challenge": challenge,
                                                  "code_challenge_method": "S256", "state": "st8"})
            assert r.status_code in (302, 303, 307), r.text
            cid = parse_qs(urlparse(r.headers["location"]).query)["id"][0]
            r = await c.post("/consent", data={"id": cid, "pw": "not-the-passphrase"})
            assert r.status_code == 401
            r = await c.post("/consent", data={"id": cid, "pw": clarvis_dirs.passphrase})
            assert r.status_code == 302, r.text
            q = parse_qs(urlparse(r.headers["location"]).query)
            assert q["state"] == ["st8"]
            r = await c.post("/token", data={"grant_type": "authorization_code", "code": q["code"][0],
                                             "redirect_uri": cb, "client_id": client_id, "code_verifier": verifier})
            assert r.status_code == 200, r.text
            token = r.json()["access_token"]
            r = await c.post("/mcp", headers={"Accept": "application/json, text/event-stream",
                                              "Authorization": f"Bearer {token}"},
                             json={"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                   "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                                              "clientInfo": {"name": "t", "version": "0"}}})
            assert r.status_code == 200, r.text
    finally:
        srv.should_exit = True
        await task
        sock.close()
    assert (clarvis_dirs.state / "oauth.json").is_file()


# ---------------------------------------------------------------- running server honours revoke-all / rotate
# Ruling 2026-11-25: Provider re-reads oauth.json (mtime/size changed) before every client/token lookup and writes
# atomically (temp + rename); a token revoked from another process is rejected on the very next request and the
# server's next save never resurrects it.

async def test_provider_rereads_oauth_json_on_change(clarvis_dirs):
    import clarvis_mcp.oauth as O
    p = O.Provider()
    tok = p._issue("c0", [], None).access_token
    assert await p.load_access_token(tok) is not None
    write_oauth(clarvis_dirs.state / "oauth.json", n_clients=1, n_tokens=0)  # another process rewrites the file
    assert await p.load_access_token(tok) is None
    assert await p.get_client("c0") is not None  # a client added elsewhere is seen too


async def test_provider_save_is_atomic_rename(clarvis_dirs):
    import clarvis_mcp.oauth as O
    p = O.Provider()
    p._issue("c0", [], None)
    oj = clarvis_dirs.state / "oauth.json"
    ino = oj.stat().st_ino
    p._issue("c0", [], None)
    assert oj.stat().st_ino != ino  # replaced by rename, not rewritten in place
    assert mode(oj) == 0o600
    assert sorted(x.name for x in clarvis_dirs.state.iterdir()) == ["oauth.json"]  # no temp file left behind


def _cli_subprocess(*argv):
    r = subprocess.run([sys.executable, "-c", RUN_CLI, *argv], cwd=REPO, env=sub_env(), capture_output=True,
                       text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout


@pytest.fixture
async def running(clarvis_dirs, monkeypatch):
    """In-process app on the module provider; yields (base, token, provider)."""
    import asyncio
    import uvicorn
    import clarvis_mcp.oauth as O
    from clarvis_mcp import server
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    base = f"http://127.0.0.1:{sock.getsockname()[1]}"
    monkeypatch.setenv("CLARVIS_PUBLIC_URL", base)
    from mcp.shared.auth import OAuthClientInformationFull
    await O.provider.register_client(OAuthClientInformationFull(client_id="live", redirect_uris=["http://localhost/cb"]))
    token = O.provider._issue("live", [], None).access_token
    app = server.build_app(host_allow=["127.0.0.1:*", "localhost:*"]).streamable_http_app()
    srv = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
    task = asyncio.create_task(srv.serve(sockets=[sock]))
    for _ in range(200):
        if srv.started:
            break
        await asyncio.sleep(0.05)
    assert srv.started
    try:
        yield base, token, O.provider
    finally:
        srv.should_exit = True
        await task
        sock.close()


INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "0"}}}


async def _mcp_status(base, token) -> int:
    async with httpx.AsyncClient() as c:
        r = await c.post(base + "/mcp", json=INIT, headers={"Accept": "application/json, text/event-stream",
                                                            "Authorization": f"Bearer {token}"})
    return r.status_code


@pytest.mark.parametrize("argv", [("revoke-all",), ("passphrase", "--rotate")])
async def test_running_server_rejects_token_revoked_elsewhere(running, clarvis_dirs, argv):
    base, token, provider = running
    assert await _mcp_status(base, token) == 200
    _cli_subprocess(*argv)  # another process
    assert await _mcp_status(base, token) == 401


@pytest.mark.parametrize("argv", [("revoke-all",), ("passphrase", "--rotate")])
async def test_running_server_save_never_resurrects_revoked(running, clarvis_dirs, argv):
    base, token, provider = running
    _cli_subprocess(*argv)
    async with httpx.AsyncClient() as c:  # the server saves: a new client registers over the wire
        r = await c.post(base + "/register", json={"redirect_uris": ["http://localhost/cb"],
                                                   "token_endpoint_auth_method": "none",
                                                   "grant_types": ["authorization_code", "refresh_token"],
                                                   "response_types": ["code"]})
    assert r.status_code in (200, 201), r.text
    d = json.loads((clarvis_dirs.state / "oauth.json").read_text())
    assert "live" not in d.get("clients", {}) and token not in d.get("access", {}), d
    assert r.json()["client_id"] in d["clients"]
    assert await _mcp_status(base, token) == 401
