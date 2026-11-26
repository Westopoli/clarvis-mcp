"""Consent POST attempt limiter.

Interfaces assumed (clarvis_mcp/oauth.py):
  now: module-level callable, default time.time (wall clock: DESIGN Security posture stores epoch seconds);
       the limiter reads time only through it
       (looked up at call time, so monkeypatching clarvis_mcp.oauth.now works).
  limiter: module-level object with reset() and __len__ (count of addresses with state).
  consent(request): per request.client.host; 5 wrong passphrases within 900 s lock the address;
       locked -> 429 + integer Retry-After >= 1, passphrase not compared, no code issued;
       success (302) resets the counter; failures/lockouts logged WARNING on 'clarvis_mcp.oauth'
       with the address and never the guessed passphrase.
"""
import logging
import secrets

import pytest
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

import clarvis_mcp.oauth
from conftest import TEST_PASSPHRASE

WINDOW = 900
LIMIT = 5
ADDR = "1.2.3.4"


@pytest.fixture(autouse=True)
def isolated():
    # State and passphrase come from the autouse clarvis_dirs fixture (temp CLARVIS_CONFIG_DIR/CLARVIS_STATE_DIR).
    clarvis_mcp.oauth.limiter.reset()
    yield
    clarvis_mcp.oauth.limiter.reset()


@pytest.fixture
def clock(monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(clarvis_mcp.oauth, "now", lambda: t[0])
    return t


def make_client(addr=ADDR):
    app = Starlette(routes=[Route("/consent", clarvis_mcp.oauth.consent, methods=["GET", "POST"])])
    return TestClient(app, client=(addr, 5000), follow_redirects=False)


def pending_id():
    cid = secrets.token_urlsafe(16)
    clarvis_mcp.oauth.provider.pending[cid] = {
        "client_id": "c1", "t": __import__("time").time(),
        "params": {"scopes": [], "code_challenge": "x", "redirect_uri": "http://localhost/cb",
                   "redirect_uri_provided_explicitly": True, "state": "s", "resource": None},
    }
    return cid


def post(c, pw, cid=None):
    return c.post("/consent", data={"id": cid or pending_id(), "pw": pw})


def fail_n(c, n):
    for _ in range(n):
        assert post(c, "wrong-guess").status_code == 401


def test_four_failures_then_correct_succeeds(clock):
    c = make_client()
    fail_n(c, 4)
    assert post(c, TEST_PASSPHRASE).status_code == 302


def test_fifth_failure_locks_even_correct_passphrase(clock):
    c = make_client()
    fail_n(c, 5)
    cid = pending_id()
    codes = len(clarvis_mcp.oauth.provider.codes)
    r = post(c, TEST_PASSPHRASE, cid)
    assert r.status_code == 429
    assert cid in clarvis_mcp.oauth.provider.pending
    assert len(clarvis_mcp.oauth.provider.codes) == codes


def test_retry_after_is_seconds_left(clock):
    c = make_client()
    fail_n(c, 5)
    r = post(c, "x")
    assert r.status_code == 429
    ra = r.headers["Retry-After"]
    assert ra.isdigit() and 1 <= int(ra) <= WINDOW
    clock[0] += 400
    r = post(c, "x")
    assert r.status_code == 429
    assert abs(int(r.headers["Retry-After"]) - (WINDOW - 400)) <= 1


def test_locked_post_does_not_check_passphrase(clock, monkeypatch):
    c = make_client()
    fail_n(c, 5)
    calls = []
    real = secrets.compare_digest
    monkeypatch.setattr(secrets, "compare_digest", lambda a, b: calls.append(1) or real(a, b))
    assert post(c, TEST_PASSPHRASE).status_code == 429
    assert calls == []


def test_unlocks_after_window(clock):
    c = make_client()
    fail_n(c, 5)
    clock[0] += WINDOW + 1
    assert post(c, TEST_PASSPHRASE).status_code == 302


def test_success_resets_counter(clock):
    c = make_client()
    fail_n(c, 4)
    assert post(c, TEST_PASSPHRASE).status_code == 302
    fail_n(c, 4)  # would be the 8th failure without the reset
    assert post(c, TEST_PASSPHRASE).status_code == 302


def test_addresses_are_independent(clock):
    a, b = make_client("1.2.3.4"), make_client("5.6.7.8")
    fail_n(a, 5)
    assert post(a, "x").status_code == 429
    assert post(b, TEST_PASSPHRASE).status_code == 302
    fail_n(b, 4)
    assert post(b, TEST_PASSPHRASE).status_code == 302


def test_get_form_unaffected_when_locked(clock):
    c = make_client()
    fail_n(c, 5)
    assert c.get("/consent", params={"id": "abc"}).status_code == 200


def test_failures_and_lockout_logged_without_passphrase(clock, caplog):
    c = make_client()
    guess = "hunter2-secret-guess"
    with caplog.at_level(logging.WARNING, logger="clarvis_mcp.oauth"):
        for _ in range(5):
            assert post(c, guess).status_code == 401
        n_fail = len([r for r in caplog.records if r.name == "clarvis_mcp.oauth"])
        assert n_fail >= 5
        post(c, guess)
    recs = [r for r in caplog.records if r.name == "clarvis_mcp.oauth"]
    assert len(recs) > n_fail  # the lockout hit is logged too
    for r in recs:
        assert r.levelno == logging.WARNING
        assert ADDR in r.getMessage()
        assert guess not in r.getMessage()
        assert TEST_PASSPHRASE not in r.getMessage()


def test_old_failures_age_out_of_window(clock):
    c = make_client()
    fail_n(c, 4)
    clock[0] += WINDOW + 1
    fail_n(c, 4)  # 4 old forgotten; only 4 recent
    assert post(c, TEST_PASSPHRASE).status_code == 302


def test_state_forgotten_after_window(clock):
    c = make_client()
    assert len(clarvis_mcp.oauth.limiter) == 0
    fail_n(c, 2)
    assert len(clarvis_mcp.oauth.limiter) == 1
    clock[0] += WINDOW + 1
    post(c, TEST_PASSPHRASE)  # any later activity may sweep
    c2 = make_client("9.9.9.9")
    post(c2, TEST_PASSPHRASE)
    assert len(clarvis_mcp.oauth.limiter) == 0


def test_lockout_state_forgotten_after_window(clock):
    c = make_client()
    fail_n(c, 5)
    clock[0] += WINDOW + 1
    post(make_client("9.9.9.9"), TEST_PASSPHRASE)
    assert len(clarvis_mcp.oauth.limiter) == 0
