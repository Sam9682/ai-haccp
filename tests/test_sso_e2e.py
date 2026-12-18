"""End-to-end SSO login against the stub provider, and one test per rejection (task 7.2).

Where an existing file already covers a rejection it is not repeated here:
  * missing state, forged state, state replay, missing MFA, query-string token
    -> tests/test_sso_callback.py
  * result cookie without Pending_Cookie or with another nonce -> tests/test_sso_complete.py
This file adds the flows that go through the stub's /sso/auth form and /sso/validate,
plus no link, inactive user, provider token replay and provider failure.
"""
import re
import sys
from html import unescape
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest
import sqlalchemy as sa

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402
from test_oauth_endpoints import BASE  # noqa: E402
from test_oauth_login import (  # noqa: E402,F401
    SECRET, clock, csrf_of, make_app, post_pairs, start, svc,
)
from sso_stub_provider import StubIdentityProvider, create_stub_app  # noqa: E402
from oauth import identity  # noqa: E402
from oauth.login import COOKIE_NAME, LoginSettings  # noqa: E402

APP_ID, APP_SECRET = "haccp-app", "s3cret"
CALLBACK = BASE + "/login/sso/callback"


def _setup(svc, links=(("u_ann", 1), ("u_off", 2)), validator=None):
    provider = StubIdentityProvider()
    provider.register_app(APP_ID, APP_SECRET, [CALLBACK])
    for sub in ("u_ann", "u_off", "u_nolink"):
        provider.add_user(sub)
    with svc.engine.begin() as c:
        for sub, uid in links:
            c.execute(sa.text("INSERT INTO sso_identities (provider, subject, user_id) "
                              "VALUES ('agentic-ai', :s, :u)"), {"s": sub, "u": uid})

    def validate(token):  # same contract as http_sso_validator, in process
        res = provider.validate(token, APP_ID, APP_SECRET)
        return res["user"] if res.get("valid") else None

    settings = LoginSettings(cookie_secret=SECRET, sso_provider_url="https://sso.example.com",
                             sso_mode="strict", sso_app_id=APP_ID, sso_app_secret=APP_SECRET)
    client, ctl = make_app(svc, settings, sso_validator=validator or validate)
    return client, ctl, provider, TestClient(create_stub_app(provider))


def _browser_through_provider(client, stub, sub, amr="pwd,mfa"):
    """Start login, follow /login/sso to the stub, return (fields, action) of its form."""
    start(client)
    r = client.get("/login/sso")
    assert r.status_code == 302
    target = urlparse(r.headers["location"])
    assert target.path == "/sso/auth"
    query = {k: v[0] for k, v in parse_qs(target.query).items()}
    page = stub.get("/sso/auth", params=query, headers={"X-Stub-User": sub, "X-Stub-Amr": amr})
    assert page.status_code == 200
    action = unescape(re.search(r'action="([^"]+)"', page.text).group(1))
    fields = {n: unescape(v) for n, v in re.findall(
        r'<input type="hidden" name="(\w+)" value="([^"]*)"', page.text)}
    assert action == CALLBACK and set(fields) == {"token", "state"}
    return fields


def _cross_site_post(client, fields):
    """POST as the provider's auto-submit does: the browser sends no Pending_Cookie."""
    other_site = TestClient(client.app, base_url=BASE, follow_redirects=False)  # empty jar
    r = post_pairs(other_site, "/login/sso/callback",
                   [("token", fields["token"]), ("state", fields["state"])])
    assert COOKIE_NAME not in other_site.cookies
    for cookie in other_site.cookies.jar:  # the browser keeps what the response set
        client.cookies.jar.set_cookie(cookie)
    return r


def _no_session(client):
    return client.get("/oauth/consent").status_code != 200


def test_full_sso_login_through_consent(svc):
    client, _, provider, stub = _setup(svc)
    fields = _browser_through_provider(client, stub, "u_ann")
    r = _cross_site_post(client, fields)
    assert r.status_code == 303 and r.headers["location"] == "/login/sso/complete"
    assert "token=" not in r.headers["location"]
    r = client.get("/login/sso/complete")
    assert r.status_code == 303 and r.headers["location"] == "/oauth/consent"
    page = client.get("/oauth/consent")
    assert page.status_code == 200
    r = post_pairs(client, "/oauth/consent", [
        ("csrf", csrf_of(page)), ("decision", "approve"), ("scope", "haccp.records.read")])
    assert r.status_code == 302 and "code=" in r.headers["location"]
    assert [e["event"] for e in provider.events] == ["sso_ticket_created", "sso_ticket_consumed"]


def test_cross_site_post_alone_grants_no_session(svc):
    """The result cookie is useless to a browser that never held the Pending_Cookie."""
    client, _, _, stub = _setup(svc)
    fields = _browser_through_provider(client, stub, "u_ann")
    assert _cross_site_post(client, fields).status_code == 303
    client.cookies.delete(COOKIE_NAME)
    r = client.get("/login/sso/complete")
    assert r.status_code == 400 and "location" not in r.headers
    assert _no_session(client)


def test_provider_ticket_replay_is_refused(svc):
    client, _, _, stub = _setup(svc)
    fields = _browser_through_provider(client, stub, "u_ann")
    assert _cross_site_post(client, fields).status_code == 303
    # A second login attempt presents the consumed ticket with a fresh, valid state.
    other = _browser_through_provider(client, stub, "u_ann")
    r = _cross_site_post(client, {"token": fields["token"], "state": other["state"]})
    assert r.status_code == 401 and "haccp_sso_result" not in r.headers.get("set-cookie", "")
    assert _no_session(client)


def test_no_identity_link_is_refused_and_creates_no_user(svc):
    client, _, _, stub = _setup(svc)
    fields = _browser_through_provider(client, stub, "u_nolink")
    assert _cross_site_post(client, fields).status_code == 401
    assert _no_session(client)
    with svc.engine.connect() as c:
        assert c.execute(sa.text("SELECT count(*) FROM users")).scalar() == 3


def test_missing_mfa_from_provider_is_refused(svc):
    client, _, _, stub = _setup(svc)
    fields = _browser_through_provider(client, stub, "u_ann", amr="pwd")
    assert _cross_site_post(client, fields).status_code == 401
    assert _no_session(client)


def test_inactive_user_is_refused(svc):
    client, _, _, stub = _setup(svc)
    fields = _browser_through_provider(client, stub, "u_off")
    assert _cross_site_post(client, fields).status_code == 401
    assert _no_session(client)


def test_suspended_at_provider_is_refused(svc):
    client, _, provider, stub = _setup(svc)
    fields = _browser_through_provider(client, stub, "u_ann")
    provider.suspend_user("u_ann")
    assert _cross_site_post(client, fields).status_code == 401
    assert _no_session(client)


def test_provider_unreachable_is_refused_without_leaking_secret(svc, caplog):
    validator = identity.http_sso_validator("http://127.0.0.1:9", APP_ID, APP_SECRET, timeout=1)
    client, _, _, stub = _setup(svc, validator=validator)
    fields = _browser_through_provider(client, stub, "u_ann")
    r = _cross_site_post(client, fields)
    assert r.status_code == 401 and APP_SECRET not in r.text
    assert APP_SECRET not in caplog.text and fields["token"] not in caplog.text
    assert _no_session(client)
