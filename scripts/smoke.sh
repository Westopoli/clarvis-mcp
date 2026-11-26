#!/usr/bin/env bash
# Clean-environment smoke test of the built package.
#
#   scripts/smoke.sh [path/to/clarvis_mcp-*.whl]
#
# Builds the wheel (unless given one), installs it into a fresh venv inside a temp dir with its own HOME and
# XDG dirs, and runs the CLI end to end: --version, init, doctor --offline, serve --insecure-local on a free
# loopback port, passphrase --rotate, revoke-all, unlock. tmux calls go to a private `tmux -L` server this
# script starts and stops. Nothing outside the temp dir is read or written, apart from the package index or
# uv cache used to install the wheel's dependencies. Exits non-zero, saying which check failed, on any failure.
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
PYTHON=${PYTHON:-python3}
REAL_USER=${USER:-$(id -un)}
REAL_HOST=$(hostname 2>/dev/null || true)
REAL_HOME=$HOME

WORK=$(mktemp -d "${TMPDIR:-/tmp}/clarvis-smoke.XXXXXX")
SOCK="clarvis-smoke-$$"
cleanup() {
    tmux -L "$SOCK" kill-server 2>/dev/null || true
    rm -rf "$WORK"
}
trap cleanup EXIT

fail() { echo "SMOKE FAIL: $*" >&2; exit 1; }
ok() { echo "ok   $*"; }

# --- wheel and venv (real environment: the build and the dependency install need the index or uv cache) ---
if [[ $# -ge 1 ]]; then
    WHEEL=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
    [[ -f $WHEEL ]] || fail "no wheel at $1"
else
    (cd "$ROOT" && uv build --wheel --out-dir "$WORK/dist" -q) || fail "uv build failed"
    WHEEL=$(ls "$WORK"/dist/clarvis_mcp-*.whl)
fi
ok "wheel $(basename "$WHEEL")"

VENV=$WORK/venv
if command -v uv >/dev/null; then  # uv installs into the venv, so it needs no pip of its own
    "$PYTHON" -m venv --without-pip "$VENV" || fail "$PYTHON -m venv failed"
    uv pip install -q --python "$VENV/bin/python" "$WHEEL" || fail "installing the wheel failed"
else
    "$PYTHON" -m venv "$VENV" || fail "$PYTHON -m venv failed"
    "$VENV/bin/pip" install -q "$WHEEL" || fail "installing the wheel failed"
fi
ok "installed into a fresh venv ($("$VENV/bin/python" --version))"

# --- isolated environment from here on ---
for v in $(env | sed -n 's/^\(CLARVIS_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$v"; done
unset PYTHONPATH PYTHONHOME VIRTUAL_ENV TMUX
export HOME=$WORK/fakehome
export XDG_CONFIG_HOME=$HOME/.config XDG_STATE_HOME=$HOME/.local/state
export XDG_CACHE_HOME=$HOME/.cache XDG_DATA_HOME=$HOME/.local/share
mkdir -p "$HOME"
cd "$WORK"
PY=$VENV/bin/python
CLI=$VENV/bin/clarvis-mcp
PORT=$("$PY" -c 'import socket; s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
export CLARVIS_HOST=127.0.0.1 CLARVIS_PORT=$PORT CLARVIS_TMUX_SOCKET=$SOCK

mode() { "$PY" -c 'import os, stat, sys; print(format(stat.S_IMODE(os.stat(sys.argv[1]).st_mode), "o"))' "$1"; }

where=$("$PY" -c 'import clarvis_mcp; print(clarvis_mcp.__file__)')
[[ $where == "$VENV"/* ]] || fail "clarvis_mcp imported from $where, not the venv"
ok "package imported from the venv"

# A private tmux server with no 'main' session: doctor must report the session, never reach a real server.
tmux -L "$SOCK" -f /dev/null new-session -d -s smoke || fail "cannot start a private tmux server"
ok "private tmux server -L $SOCK"

# --- --version ---
out=$("$CLI" --version) || fail "--version exited non-zero"
[[ $out == "clarvis-mcp "* ]] || fail "--version printed: $out"
ok "--version: $out"

# --- init ---
out=$("$CLI" init) || fail "init exited non-zero: $out"
CFG=$XDG_CONFIG_HOME/clarvis-mcp
STATE=$XDG_STATE_HOME/clarvis-mcp
PASS=$CFG/passphrase
[[ -s $PASS ]] || fail "init wrote no passphrase at $PASS"
[[ $(mode "$PASS") == 600 ]] || fail "passphrase is $(mode "$PASS"), not 600"
for d in "$CFG" "$STATE"; do
    [[ $(mode "$d") == 700 ]] || fail "$d is $(mode "$d"), not 700"
done
[[ -f $CFG/config.toml ]] || fail "init wrote no config.toml"
for word in "$REAL_USER" "$REAL_HOST" "$REAL_HOME"; do
    [[ ${#word} -ge 3 ]] || continue
    ! grep -qiF -- "$word" "$CFG/config.toml" || fail "config.toml template contains '$word'"
done
grep -qF -- "$(cat "$PASS")" <<<"$out" || fail "init did not print the passphrase it wrote"
ok "init: passphrase 600, dirs 700, template has no user, host or home path"

# --- doctor --offline: fails (no session, empty allow-list, no public_url), but reports rather than crashes ---
set +e
out=$("$CLI" doctor --offline 2>&1)
rc=$?
set -e
echo "$out" | sed 's/^/     doctor: /'
[[ $rc == 1 ]] || fail "doctor --offline exited $rc, expected 1"
! grep -q Traceback <<<"$out" || fail "doctor crashed"
grep -Eq '^(FAIL|WARN) +session ' <<<"$out" || fail "doctor printed no FAIL/WARN session line"
grep -Eq '^(FAIL|WARN) +allow ' <<<"$out" || fail "doctor printed no FAIL/WARN allow line"
ok "doctor --offline: exit 1 with session and allow reported"

# --- serve --insecure-local: /mcp needs a token, the OAuth metadata is public ---
"$PY" - "$CLI" "$PORT" "$WORK/serve.log" <<'EOF' || fail "serve check failed (see above)"
import socket, subprocess, sys, time, urllib.error, urllib.request

cli, port, log = sys.argv[1], int(sys.argv[2]), sys.argv[3]
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # loopback only, never a proxy


def status(path):
    try:
        return opener.open(f"http://127.0.0.1:{port}{path}", timeout=10).status
    except urllib.error.HTTPError as e:
        return e.code


def stop(p):
    p.terminate()
    try:
        p.wait(10)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()


with open(log, "wb") as f:
    p = subprocess.Popen([cli, "serve", "--insecure-local"], stdout=f, stderr=subprocess.STDOUT)
try:
    deadline = time.monotonic() + 30
    while True:
        if p.poll() is not None:
            sys.exit(f"serve exited with {p.returncode} before listening:\n{open(log).read()}")
        try:
            socket.create_connection(("127.0.0.1", port), 0.5).close()
            break
        except OSError:
            if time.monotonic() > deadline:
                sys.exit(f"serve did not listen on {port} within 30 s:\n{open(log).read()}")
            time.sleep(0.2)
    checks = [("/mcp", 401), ("/.well-known/oauth-authorization-server", 200)]
    for path, want in checks:
        got = status(path)
        if got != want:
            sys.exit(f"GET {path} answered {got}, expected {want}")
        print(f"ok   serve: GET {path} -> {got}")
finally:
    stop(p)
EOF
ok "serve stopped"

# --- passphrase --rotate ---
old=$(cat "$PASS")
out=$("$CLI" passphrase --rotate) || fail "passphrase --rotate exited non-zero: $out"
new=$(cat "$PASS")
[[ $new != "$old" ]] || fail "passphrase --rotate left the passphrase unchanged"
grep -qF -- "$new" <<<"$out" || fail "passphrase --rotate did not print the new passphrase"
[[ $(mode "$PASS") == 600 ]] || fail "rotated passphrase is $(mode "$PASS"), not 600"
ok "passphrase --rotate: new value printed, still 600"

# --- revoke-all ---
out=$("$CLI" revoke-all) || fail "revoke-all exited non-zero: $out"
grep -Eq '^Revoked [0-9]+ clients, [0-9]+ access tokens, [0-9]+ refresh tokens\.$' <<<"$out" \
    || fail "revoke-all printed: $out"
ok "revoke-all: $out"

# --- unlock ---
out=$("$CLI" unlock) || fail "unlock exited non-zero: $out"
[[ -n $out ]] || fail "unlock printed nothing"
ok "unlock: $out"

echo "SMOKE PASS"
