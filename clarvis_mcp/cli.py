"""`clarvis-mcp <command>`: init, serve, doctor, passphrase --rotate, revoke-all, unlock (DESIGN 'Release setup',
'Security posture')."""
import argparse
import asyncio
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import stat
import subprocess
import sys
from importlib.metadata import version
from pathlib import Path

import httpx

from clarvis_mcp import config
from clarvis_mcp.errors import ClarvisError

TEMPLATE = """\
# clarvis-mcp configuration. Environment variables beat this file:
# CLARVIS_PUBLIC_URL, CLARVIS_HOST, CLARVIS_PORT, CLARVIS_TMUX_SESSION.
# Unknown keys are refused, so a typo fails loudly.

# The https address the connector uses (your tunnel or reverse proxy), without /mcp.
{public_url}
# Where the server listens. Keep it on loopback and let the tunnel publish it.
# host = "127.0.0.1"
# port = 8766

# The tmux session holding the Claude tabs.
# tmux_session = "main"

# Project aliases for open_session and run_plan: path is required; mode, model, effort, prompt optional.
# [projects.example]
# path = "/path/to/project"
# mode = "plan"
# model = "opus"
# effort = "high"
# prompt = "Run the plan at {{plan}}"

# Which tabs and directories clarvis-mcp may touch. Empty allows nothing: every tab tool refuses until you
# add window names (exact or globs like "api-*"; never indexes, they shift) or directories (a tab whose pane
# is in one, and open_session / open_window / run_plan targets, must be inside one).
# [allow]
# tabs = ["api", "web-*"]
# dirs = ["~/projects"]

# Sign-in limits and token lifetimes (defaults shown). `clarvis-mcp unlock` clears a lockout.
# [limits]
# per_address = 5
# global = 20
# window_seconds = 900
# lockout_seconds = 900
# access_token_seconds = 900
# refresh_token_days = 30

# Ask for a confirmation code before acting on a tab in bypass-permissions mode.
# [confirm]
# bypass_tabs = false
"""


def _write_secret(path: Path, text: str) -> None:
    """Atomic write, 0600 from creation."""
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _new_passphrase(path: Path) -> None:
    pw = secrets.token_urlsafe(18)
    _write_secret(path, pw + "\n")
    print(f"Passphrase (shown once; store it in a password manager): {pw}")


def _passphrase_ok(path: Path) -> bool:
    try:
        return bool(path.read_text(encoding="utf-8").strip())
    except OSError:
        return False


def cmd_init(a) -> int:
    from clarvis_mcp.oauth import state_path
    cfg, st = config.config_dir(), config.state_dir()
    for d in (cfg, st):
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        d.chmod(0o700)
    f = cfg / "config.toml"
    if f.exists() and not a.force:
        print(f"Kept existing {f}" + (" (public_url not changed; edit it there or use --force)" if a.public_url else ""))
    else:
        line = f"public_url = {json.dumps(a.public_url)}" if a.public_url else '# public_url = "https://example.invalid"'
        f.write_text(TEMPLATE.format(public_url=line), encoding="utf-8")
        print(f"Wrote {f}")
    pf = config.passphrase_file()
    if a.import_tether:
        src = Path(os.environ.get("CLARVIS_TETHER_DIR") or Path.home() / ".config" / "tether")
        for name, dest in (("passphrase", pf), ("state.json", state_path())):
            if not (src / name).is_file():
                continue
            if dest.exists():
                print(f"Kept existing {dest.name} ({dest}); not imported from {src / name}")
            else:
                _write_secret(dest, (src / name).read_text(encoding="utf-8"))
                print(f"Imported {src / name} as {dest}")
    if not pf.exists():
        _new_passphrase(pf)
    print("Next: set public_url in config.toml if you have not, then run `clarvis-mcp doctor` and `clarvis-mcp serve`.")
    return 0


def _loopback(host: str) -> bool:
    try:
        return host == "localhost" or ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _port_free(host: str, port: int) -> bool:
    with socket.socket() as s:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # as uvicorn binds
        try:
            s.bind((host, port))
        except OSError:
            return False
    return True


def cmd_serve(a) -> int:
    def refuse(msg: str) -> int:
        print(f"clarvis-mcp serve: {msg}", file=sys.stderr)
        return 1
    if not _passphrase_ok(config.passphrase_file()):
        return refuse("not initialised (no passphrase); run `clarvis-mcp init` first")
    try:
        cfg = config.load()
    except ClarvisError as e:
        return refuse(str(e))
    if os.environ.get("CLARVIS_ALLOW_ALL") and not a.insecure_local:
        return refuse("CLARVIS_ALLOW_ALL is set: it allows every tab and is for tests only; unset it "
                      "(or use --insecure-local for loopback testing)")
    if a.insecure_local:
        if not _loopback(cfg.host):
            return refuse(f"--insecure-local needs a loopback host, not {cfg.host!r}")
    elif not cfg.public_url:
        return refuse("public_url is not set; add it to config.toml (or CLARVIS_PUBLIC_URL)")
    elif not cfg.public_url.startswith("https://"):
        return refuse(f"public_url must be https, not {cfg.public_url!r} (use --insecure-local for loopback testing)")
    if not _port_free(cfg.host, cfg.port):
        return refuse(f"port {cfg.port} on {cfg.host} is already in use")
    from clarvis_mcp import server
    server.build_app().run(transport="streamable-http")
    return 0


def _tmux_check() -> tuple[str, str]:
    if not shutil.which("tmux"):
        return "FAIL", "tmux not found on PATH"
    try:
        out = subprocess.run(["tmux", "-V"], capture_output=True, text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return "FAIL", f"tmux -V failed: {e}"
    m = re.search(r"(\d+)\.(\d+)", out)
    if not m:
        return "FAIL", f"cannot read the tmux version from {out!r}; need 3.2 or newer"
    if (int(m[1]), int(m[2])) < (3, 2):
        return "FAIL", f"{out} is older than 3.2"
    return "PASS", out


def _mode_ok(p: Path) -> bool:
    return not stat.S_IMODE(p.stat().st_mode) & 0o077


def cmd_doctor(a) -> int:
    rows: list[tuple[str, str, str]] = []

    def row(status, cid, msg):
        rows.append((status, cid, msg))
        print(f"{status:<4} {cid:<10} {msg}")

    try:
        cfg, cfg_err = config.load(), None
    except ClarvisError as e:
        cfg, cfg_err = None, str(e)
    tmux_status, msg = _tmux_check()
    row(tmux_status, "tmux", msg)
    if not shutil.which("tmux"):
        row("WARN", "session", "skipped: tmux not available")
        row("WARN", "panes", "skipped: tmux not available")
    elif cfg is None:
        row("WARN", "session", "skipped: config invalid")
        row("WARN", "panes", "skipped: config invalid")
    else:
        from clarvis_mcp import tmux
        from clarvis_mcp.identity import is_claude_pane
        try:
            wins = asyncio.run(tmux.list_windows())
        except Exception as e:  # tmux refusal, timeout or unparseable output: report, never crash
            row("FAIL", "session", f"tmux session {cfg.tmux_session!r} not found: {e}")
            row("WARN", "panes", "skipped: no session")
        else:
            row("PASS", "session", f"tmux session {cfg.tmux_session!r} has {len(wins)} windows")
            n = sum(1 for w in wins if is_claude_pane(w))
            row("PASS" if n else "WARN", "panes", f"{n} Claude panes" if n else "no Claude panes in the session")
    f = config.config_dir() / "config.toml"
    if cfg_err:
        row("FAIL", "config", cfg_err)
    else:
        row("PASS" if f.exists() else "WARN", "config", f"{f} valid" if f.exists() else f"{f} absent; defaults in use")
    pf = config.passphrase_file()
    if not _passphrase_ok(pf):
        row("FAIL", "passphrase", f"{pf} missing or empty; run `clarvis-mcp init`")
    elif not _mode_ok(pf):
        row("FAIL", "passphrase", f"{pf} is {oct(stat.S_IMODE(pf.stat().st_mode))}; run chmod 600 on it")
    else:
        row("PASS", "passphrase", f"{pf} present, 0600")
    bad = [f"{d} " + (oct(stat.S_IMODE(d.stat().st_mode)) if d.is_dir() else "missing")
           for d in (config.config_dir(), config.state_dir()) if not d.is_dir() or not _mode_ok(d)]
    row("FAIL" if bad else "PASS", "dirs", "; ".join(bad) + " (need 0700)" if bad else "config and state dirs 0700")
    if cfg is None:
        row("WARN", "allow", "skipped: config invalid")
    elif not cfg.allow_tabs and not cfg.allow_dirs:
        row("WARN", "allow", "[allow] is empty: every tab tool refuses until you add tabs or dirs to config.toml")
    else:
        missing = [d for d in cfg.allow_dirs if not os.path.isdir(d)]
        row("WARN" if missing else "PASS", "allow", f"{len(cfg.allow_tabs)} tab patterns, {len(cfg.allow_dirs)} dirs"
            + (f"; missing dirs: {', '.join(missing)}" if missing else ""))
    if cfg is None:
        row("WARN", "public_url", "skipped: config invalid")
        row("WARN", "port", "skipped: config invalid")
    else:
        url = cfg.public_url
        if not url:
            row("FAIL", "public_url", "not set; add public_url to config.toml")
        elif not url.startswith("https://"):
            row("FAIL", "public_url", f"{url} is not https")
        else:
            row("PASS", "public_url", url)
        if _port_free(cfg.host, cfg.port):
            row("PASS", "port", f"{cfg.port} free")
        else:
            probe = "127.0.0.1" if cfg.host in ("0.0.0.0", "::", "") else cfg.host
            try:
                ours = "clarvis-mcp" in httpx.get(f"http://{probe}:{cfg.port}/consent", timeout=3).text
            except httpx.HTTPError:
                ours = False
            row("PASS" if ours else "FAIL", "port",
                f"{cfg.port} answered by a clarvis-mcp server" if ours else f"{cfg.port} is held by another program")
        if not a.offline:
            target = (url or "").rstrip("/") + "/.well-known/oauth-authorization-server"
            try:
                code = httpx.get(target, timeout=10).status_code if url else None
            except httpx.HTTPError as e:
                code = type(e).__name__
            row("PASS" if code == 200 else "FAIL", "well_known",
                f"{target} answered 200" if code == 200 else f"{target} unreachable ({code or 'no public_url'})")
    return 1 if any(s == "FAIL" for s, _, _ in rows) else 0


def _revoke() -> None:
    from clarvis_mcp.oauth import Provider
    c, ac, rf = Provider().revoke_all()
    print(f"Revoked {c} clients, {ac} access tokens, {rf} refresh tokens.")


def cmd_passphrase(a) -> int:
    pf = config.passphrase_file()
    if not pf.parent.is_dir():
        print("clarvis-mcp is not initialised; run `clarvis-mcp init` first.", file=sys.stderr)
        return 1
    _new_passphrase(pf)
    _revoke()
    print("Every connector must sign in again with the new passphrase.")
    return 0


def cmd_revoke_all(a) -> int:
    _revoke()
    return 0


def cmd_unlock(a) -> int:
    from clarvis_mcp.oauth import limiter
    d = limiter.load()
    limiter.reset()
    for addr in sorted(set(d["fails"]) | set(d["locked"])):
        print(f"Cleared {addr}" + (" (locked out)" if addr in d["locked"] else f" ({len(d['fails'][addr])} failures)"))
    if d["global_until"]:
        print("Cleared the global lockout")
    elif d["global_fails"]:
        print(f"Cleared {len(d['global_fails'])} failures from the global count")
    if not (d["fails"] or d["locked"] or d["global_until"] or d["global_fails"]):
        print("Nothing to clear.")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="clarvis-mcp", description="MCP server driving Claude Code tabs in tmux.")
    p.add_argument("--version", action="version", version=f"clarvis-mcp {version('clarvis-mcp')}")
    sub = p.add_subparsers(dest="command", required=True)
    s = sub.add_parser("init", help="create the config and state dirs, config.toml template and passphrase")
    s.add_argument("--public-url")
    s.add_argument("--force", action="store_true", help="rewrite config.toml from the template (never the passphrase)")
    s.add_argument("--import-tether", action="store_true", help="copy the passphrase and OAuth state of a tether install")
    s.set_defaults(fn=cmd_init)
    s = sub.add_parser("serve", help="run the server")
    s.add_argument("--insecure-local", action="store_true", help="allow a missing or http public_url on a loopback host")
    s.set_defaults(fn=cmd_serve)
    s = sub.add_parser("doctor", help="check the install")
    s.add_argument("--offline", action="store_true", help="skip the public URL check")
    s.set_defaults(fn=cmd_doctor)
    s = sub.add_parser("passphrase", help="rotate the passphrase (revokes every client and token)")
    s.add_argument("--rotate", action="store_true", required=True)
    s.set_defaults(fn=cmd_passphrase)
    sub.add_parser("revoke-all", help="revoke every OAuth client and token").set_defaults(fn=cmd_revoke_all)
    sub.add_parser("unlock", help="clear every sign-in lockout and failure count").set_defaults(fn=cmd_unlock)
    a = p.parse_args(argv)
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
