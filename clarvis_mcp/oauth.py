"""Minimal single-user OAuth server for the public MCP endpoint.

claude.ai custom connectors register via OAuth dynamic client registration, so the
server must speak OAuth. This one auto-registers any client, but the consent page
asks for the passphrase (config.passphrase_file(), read on every consent POST) before issuing a code, so only
the owner can authorize. Clients and tokens persist in <state dir>/oauth.json, re-read whenever another process
(revoke-all, passphrase --rotate) has replaced it and written atomically. Nothing is read at import.
"""
import html
import json
import logging
import os
import secrets
import tempfile
import time
from pathlib import Path

from mcp.server.auth.provider import (
    AccessToken, AuthorizationCode, AuthorizationParams, RefreshToken, construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from clarvis_mcp import config

CODE_TTL = 300
DAY = 86400

log = logging.getLogger("clarvis_mcp.oauth")


def state_path() -> Path:
    return config.state_dir() / "oauth.json"


def _write_0600(path: Path, data) -> os.stat_result:
    """Atomic: a 0600 temp file in the same dir, then rename over `path`."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}.", suffix=".tmp")  # created 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f)
            f.flush()
            st = os.fstat(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise
    return st


now = time.time  # wall clock (epoch seconds are persisted); looked up at call time so tests can patch it


class Limiter:
    """Consent failure limiter, [limits] read at call time. Per address: `per_address` failures within
    `window_seconds` lock that address; globally: `global` failures from any addresses within the window lock the
    form for everyone; each lock lasts `lockout_seconds`. State lives in <state dir>/limiter.json (epoch seconds),
    loaded on every use, so it survives restarts and `clarvis-mcp unlock` reaches a running server."""

    @staticmethod
    def path() -> Path:
        return config.state_dir() / "limiter.json"

    def load(self) -> dict:
        """The stored state with expired entries dropped: {"fails": {addr: [t]}, "locked": {addr: until},
        "global_fails": [t], "global_until": until or null}."""
        try:
            d = json.loads(self.path().read_text(encoding="utf-8"))
        except FileNotFoundError:
            d = {}
        except (OSError, ValueError) as e:
            log.warning("limiter state %s unreadable (%s); starting empty", self.path(), e)
            d = {}
        t, window = now(), config.load().limits["window_seconds"]
        fails = {a: [f for f in v if t - f < window] for a, v in (d.get("fails") or {}).items()}
        until = d.get("global_until")
        return {"fails": {a: v for a, v in fails.items() if v},
                "locked": {a: u for a, u in (d.get("locked") or {}).items() if u > t},
                "global_fails": [f for f in d.get("global_fails") or [] if t - f < window],
                "global_until": until if until and until > t else None}

    def _save(self, d: dict) -> None:
        _write_0600(self.path(), d)

    def __len__(self) -> int:
        d = self.load()
        return len(set(d["fails"]) | set(d["locked"]))

    def reset(self) -> None:
        self.path().unlink(missing_ok=True)

    def retry_after(self, addr: str) -> int:
        """Seconds left on this address's or the global lockout, or 0 if neither."""
        d = self.load()
        until = max(d["locked"].get(addr, 0), d["global_until"] or 0)
        return max(1, int(until - now() + 0.999)) if until else 0

    def failure(self, addr: str) -> bool:
        """Record a failure; True if it locked the address or the form."""
        d, t, lim = self.load(), now(), config.load().limits
        locked = False
        fails = d["fails"].setdefault(addr, [])
        fails.append(t)
        if len(fails) >= lim["per_address"]:
            del d["fails"][addr]
            d["locked"][addr] = t + lim["lockout_seconds"]
            locked = True
        d["global_fails"].append(t)
        if len(d["global_fails"]) >= lim["global"]:
            d["global_fails"] = []
            d["global_until"] = t + lim["lockout_seconds"]
            locked = True
        self._save(d)
        return locked

    def success(self, addr: str) -> None:
        """Clears this address's failures only; the global count stands."""
        d = self.load()
        if d["fails"].pop(addr, None) is not None:
            self._save(d)


limiter = Limiter()


class Provider:
    def __init__(self) -> None:
        self._d: dict[str, dict] = {"clients": {}, "access": {}, "refresh": {}}  # oauth.json, synced lazily
        self.codes: dict[str, dict] = {}      # memory only
        self.pending: dict[str, dict] = {}    # memory only: consent id -> authorize params
        self._seen = None                     # (path, inode, mtime, size) of the oauth.json last loaded or saved

    clients = property(lambda self: self._synced("clients"))
    access = property(lambda self: self._synced("access"))
    refresh = property(lambda self: self._synced("refresh"))

    def _synced(self, key: str) -> dict:
        self._sync()
        return self._d[key]

    @staticmethod
    def _sig(path: Path, st) -> tuple:
        return (str(path), st.st_ino, st.st_mtime_ns, st.st_size) if st else (str(path), None)

    def _sync(self) -> None:
        """Reload oauth.json if it changed since this process last loaded or saved it (another process may have
        revoked everything), so a revoked token is refused at once and never written back by the next save."""
        path = state_path()
        try:
            with path.open(encoding="utf-8") as f:
                sig = self._sig(path, os.fstat(f.fileno()))
                if sig == self._seen:
                    return
                d = json.load(f)
        except FileNotFoundError:
            sig, d = self._sig(path, None), {}
            if sig == self._seen:
                return
        self._d = {k: d.get(k, {}) for k in ("clients", "access", "refresh")}
        self._seen = sig

    def _save(self) -> None:
        """Drops expired refresh tokens, then writes oauth.json atomically."""
        t = time.time()
        self._d["refresh"] = {k: v for k, v in self._d["refresh"].items() if not v.get("expires_at") or v["expires_at"] > t}
        path = state_path()
        self._seen = self._sig(path, _write_0600(path, self._d))

    def revoke_all(self) -> tuple[int, int, int]:
        """Drop every client and token; returns how many (clients, access, refresh) were removed."""
        self._sync()
        n = len(self._d["clients"]), len(self._d["access"]), len(self._d["refresh"])
        self._d = {"clients": {}, "access": {}, "refresh": {}}
        self._save()
        return n

    async def get_client(self, client_id):
        self._sync()
        c = self._d["clients"].get(client_id)
        return OAuthClientInformationFull.model_validate(c) if c else None

    async def register_client(self, client_info):
        self._sync()
        self._d["clients"][client_info.client_id] = json.loads(client_info.model_dump_json())
        self._save()

    async def authorize(self, client, params: AuthorizationParams) -> str:
        cid = secrets.token_urlsafe(16)
        self.pending[cid] = {"client_id": client.client_id, "params": params.model_dump(mode="json"), "t": time.time()}
        return f"/consent?id={cid}"

    async def complete(self, cid: str) -> str | None:
        p = self.pending.pop(cid, None)
        if not p or time.time() - p["t"] > CODE_TTL:
            return None
        params = p["params"]
        code = secrets.token_urlsafe(32)
        self.codes[code] = {
            "code": code, "scopes": params["scopes"] or [], "expires_at": time.time() + CODE_TTL,
            "client_id": p["client_id"], "code_challenge": params["code_challenge"],
            "redirect_uri": params["redirect_uri"],
            "redirect_uri_provided_explicitly": params["redirect_uri_provided_explicitly"],
            "resource": params.get("resource"),
        }
        return construct_redirect_uri(params["redirect_uri"], code=code, state=params["state"])

    async def load_authorization_code(self, client, authorization_code):
        c = self.codes.get(authorization_code)
        return AuthorizationCode.model_validate(c) if c and c["client_id"] == client.client_id else None

    def _issue(self, client_id, scopes, resource) -> OAuthToken:
        self._sync()
        a, r = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        lim, t = config.load().limits, int(time.time())
        ttl = lim["access_token_seconds"]
        self._d["access"][a] = {"token": a, "client_id": client_id, "scopes": scopes, "expires_at": t + ttl,
                                "resource": resource}
        self._d["refresh"][r] = {"token": r, "client_id": client_id, "scopes": scopes,
                                 "expires_at": t + lim["refresh_token_days"] * DAY, "resource": resource}
        self._save()
        return OAuthToken(access_token=a, token_type="Bearer", expires_in=ttl, refresh_token=r,
                          scope=" ".join(scopes) or None)

    async def exchange_authorization_code(self, client, authorization_code):
        self.codes.pop(authorization_code.code, None)
        return self._issue(client.client_id, authorization_code.scopes, authorization_code.resource)

    async def load_refresh_token(self, client, refresh_token):
        self._sync()
        r = self._d["refresh"].get(refresh_token)
        if not r or r["client_id"] != client.client_id or (r["expires_at"] and r["expires_at"] < time.time()):
            return None
        return RefreshToken.model_validate(r)

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        self._sync()
        self._d["refresh"].pop(refresh_token.token, None)
        return self._issue(client.client_id, scopes or refresh_token.scopes, refresh_token.resource)

    async def load_access_token(self, token):
        self._sync()
        a = self._d["access"].get(token)
        if not a or (a["expires_at"] and a["expires_at"] < time.time()):
            return None
        return AccessToken.model_validate(a)

    async def revoke_token(self, token):
        self._sync()
        self._d["access"].pop(token.token, None)
        self._d["refresh"].pop(token.token, None)
        self._save()


provider = Provider()

_FORM = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1">
<title>clarvis-mcp sign-in</title><body style="font-family:sans-serif;max-width:24rem;margin:3rem auto;padding:0 1rem">
<h2>Authorize Claude to use clarvis-mcp?</h2><p>Enter the clarvis-mcp passphrase.</p>
<form method=post><input type=hidden name=id value="{id}"><input type=password name=pw autofocus style="width:100%;padding:.5rem">
<p style="color:#b00">{err}</p><button style="padding:.5rem 1rem">Authorize</button></form>"""


async def consent(request: Request):
    if request.method == "GET":
        return HTMLResponse(_FORM.format(id=html.escape(request.query_params.get("id", "")), err=""))
    try:
        passphrase = config.passphrase_file().read_text(encoding="utf-8").strip()
    except OSError:
        passphrase = ""
    if not passphrase:
        log.error("consent posted but no passphrase file: server not initialised (run clarvis-mcp init)")
        return Response("Server not initialised: run clarvis-mcp init on the server.", status_code=503)
    form = await request.form()
    cid = str(form.get("id", ""))
    addr = request.client.host if request.client else "unknown"
    wait = limiter.retry_after(addr)
    if wait:
        log.warning("consent attempt from locked address %s, retry in %ss", addr, wait)
        return Response("Too many attempts. Try again later.", status_code=429, headers={"Retry-After": str(wait)})
    if not secrets.compare_digest(str(form.get("pw", "")), passphrase):
        locked = limiter.failure(addr)
        log.warning("wrong consent passphrase from %s%s", addr, " (address locked out)" if locked else "")
        return HTMLResponse(_FORM.format(id=html.escape(cid), err="Wrong passphrase."), status_code=401)
    limiter.success(addr)
    url = await provider.complete(cid)
    if not url:
        return HTMLResponse("Expired. Start again from Claude.", status_code=400)
    return RedirectResponse(url, status_code=302)
