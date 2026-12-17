"""Account grants, audit events, and the assembled auth app (task 6.4).

Runs on in-memory SQLite like the other OAuth tests. The PostgreSQL paths
(``write_event`` hash chain, row level security, ``auth_grant_status``) need a
real server and are not covered here.
"""
import sys
from pathlib import Path

import pytest
import sqlalchemy as sa

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
from test_oauth_endpoints import (  # noqa: E402
    BASE, REDIRECT, VERIFIER, Clock, auth_params, exchange, make_service,
)
from oauth.audit import AuthAuditor  # noqa: E402
from oauth.service import OAuthError  # noqa: E402
from oauth.settings import SettingsError  # noqa: E402
from oauth.store import audit_events  # noqa: E402

fastapi = pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from oauth.account import build_account_router  # noqa: E402
from oauth.app import create_app, parse_cors_origins  # noqa: E402
from oauth.login import LoginController, LoginSettings  # noqa: E402
from oauth.routes import build_router  # noqa: E402

SCOPES = "haccp.profile.read haccp.records.read"
SECRET = "s" * 40


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def svc(clock):
    s = make_service(clock)
    with s.engine.begin() as conn:
        conn.execute(sa.text(
            "CREATE TABLE memberships (id INTEGER PRIMARY KEY, organization_id INTEGER, "
            "user_id INTEGER, establishment_id INTEGER, role TEXT, active BOOLEAN)"))
        conn.execute(sa.text(
            "INSERT INTO memberships (organization_id, user_id, role, active) VALUES "
            "(2, 5, 'operator', 1), (2, 6, 'client_admin', 1), (2, 7, 'client_admin', 0), "
            "(3, 9, 'client_admin', 1)"))
    s.audit = AuthAuditor(s.engine, clock=clock)
    return s


def tokens_for(svc, user_id, org, scope=SCOPES):
    req = svc.validate_authorization_request(auth_params(scope=scope))
    code = svc.issue_authorization_code(req, user_id=user_id, organization_id=org)
    return exchange(svc, code)


def hdr(tok):
    return {"Authorization": f"Bearer {tok['access_token']}"}


def events(svc, action=None):
    with svc.engine.connect() as c:
        q = sa.select(audit_events).order_by(audit_events.c.id)
        if action:
            q = q.where(audit_events.c.action == action)
        return c.execute(q).all()


@pytest.fixture
def client(svc):
    app = FastAPI()
    app.include_router(build_router(svc))
    app.include_router(build_account_router(svc))
    return TestClient(app, base_url=BASE)


def grant_id_of(svc, tok):
    return int(svc.tokens.verify_access_token(
        tok["access_token"], now=svc._clock().timestamp()).grant_id)


# ---- account endpoints ----

def test_requires_valid_bearer_with_profile_scope(svc, client):
    assert client.get("/account/grants").status_code == 401
    assert client.get("/account/grants", headers={"Authorization": "Bearer junk"}).status_code == 401
    weak = tokens_for(svc, 5, 2, scope="haccp.records.read")
    assert client.get("/account/grants", headers=hdr(weak)).status_code == 401
    assert client.post("/account/grants/1/revoke").status_code == 401


def test_user_lists_only_own_grants_and_admin_lists_tenant(svc, client):
    mine = tokens_for(svc, 5, 2)
    other = tokens_for(svc, 6, 2)
    tokens_for(svc, 9, 3)
    body = client.get("/account/grants", headers=hdr(mine)).json()["grants"]
    assert [g["user_id"] for g in body] == [5]
    assert body[0]["client_name"] == "Client 1" and "haccp.profile.read" in body[0]["scopes"]
    assert client.get("/account/grants?all=true", headers=hdr(mine)).status_code == 403
    admin = client.get("/account/grants?all=true", headers=hdr(other)).json()["grants"]
    assert sorted(g["user_id"] for g in admin) == [5, 6]            # never tenant 3
    assert "no-store" in client.get("/account/grants", headers=hdr(mine)).headers["cache-control"]


def test_inactive_admin_membership_is_not_admin(svc, client):
    t = tokens_for(svc, 7, 2)
    assert client.get("/account/grants?all=true", headers=hdr(t)).status_code == 403


def test_user_revokes_own_grant_and_tokens_stop_working(svc, client):
    t = tokens_for(svc, 5, 2)
    gid = grant_id_of(svc, t)
    r = client.post(f"/account/grants/{gid}/revoke", headers=hdr(t))
    assert r.status_code == 200 and r.json() == {"id": gid, "revoked": True}
    # Next request with the same access token is refused, and so is the refresh token.
    assert client.get("/account/grants", headers=hdr(t)).status_code == 401
    with pytest.raises(OAuthError):
        svc.token({"grant_type": "refresh_token", "client_id": "c1",
                   "refresh_token": t["refresh_token"]})
    with svc.engine.connect() as c:
        row = c.execute(sa.text("SELECT revoke_reason FROM oauth_grants WHERE id = :i"),
                        {"i": gid}).first()
    assert row.revoke_reason == "user_revoked"


def test_user_cannot_revoke_foreign_grant_but_admin_can(svc, client):
    user, admin, outsider = tokens_for(svc, 5, 2), tokens_for(svc, 6, 2), tokens_for(svc, 9, 3)
    gid_user, gid_out = grant_id_of(svc, user), grant_id_of(svc, outsider)
    gid_admin = grant_id_of(svc, admin)
    # A user cannot touch another user's grant. A foreign tenant's grant looks unknown.
    assert client.post(f"/account/grants/{gid_admin}/revoke", headers=hdr(user)).status_code == 404
    assert client.post(f"/account/grants/{gid_out}/revoke", headers=hdr(admin)).status_code == 404
    assert client.post("/account/grants/99999/revoke", headers=hdr(user)).status_code == 404
    assert client.post("/account/grants/0/revoke", headers=hdr(user)).status_code == 422
    assert client.get("/account/grants", headers=hdr(outsider)).status_code == 200
    r = client.post(f"/account/grants/{gid_user}/revoke", headers=hdr(admin))
    assert r.status_code == 200
    assert client.get("/account/grants", headers=hdr(user)).status_code == 401
    revokes = events(svc, "oauth.revoke")
    assert [e.details["reason"] for e in revokes] == ["admin_revoked"]
    assert (revokes[0].actor_user_id, revokes[0].organization_id) == (6, 2)


# ---- audit ----

def test_token_exchange_refresh_and_revoke_are_audited_without_secrets(svc):
    tok = tokens_for(svc, 5, 2)
    new = svc.token({"grant_type": "refresh_token", "client_id": "c1",
                     "refresh_token": tok["refresh_token"]})
    with pytest.raises(OAuthError):
        svc.token({"grant_type": "refresh_token", "client_id": "c1",
                   "refresh_token": "not-a-token"})
    svc.revoke({"token": new["refresh_token"], "client_id": "c1"})
    exch, ref, rev = (events(svc, a) for a in ("oauth.token_exchange", "oauth.refresh", "oauth.revoke"))
    assert exch[0].result == "success" and exch[0].client_id == "c1"
    assert (exch[0].actor_user_id, exch[0].organization_id) == (5, 2)
    assert exch[0].details == {"client_id": "c1", "grant_id": exch[0].resource_id}
    assert [e.result for e in ref] == ["success", "failure"]
    assert ref[1].details == {"client_id": "c1", "error_code": "invalid_grant"}
    assert rev[0].details["reason"] == "token_revoked"
    blob = " ".join(str(e) for e in events(svc))
    for secret in (tok["access_token"], tok["refresh_token"], new["refresh_token"], VERIFIER):
        assert secret not in blob


def test_auditor_drops_non_whitelisted_and_credential_keys(svc):
    svc.audit("oauth.token_exchange", {"client_id": "c1", "password": "pw", "code": "abc",
                                       "refresh_token": "r", "scopes": ["x"], "extra": 1})
    d = events(svc, "oauth.token_exchange")[0].details
    assert d == {"client_id": "c1"}


def test_login_controller_events_map_to_whitelisted_actions(svc):
    ctl = LoginController(svc, LoginSettings(cookie_secret=SECRET), audit=svc.audit)
    ctl._record("login_failed", method="password")
    ctl._record("login_blocked", reason="throttled")
    ctl._record("login_succeeded", method="password", user_id=5, organization_id=2)
    ctl._record("authorization_granted", client_id="c1", scopes=["haccp.records.read"],
                user_id=5, organization_id=2)
    ctl._record("authorization_denied", client_id="c1", user_id=5, organization_id=2)
    failed = events(svc, "login.failed")
    assert [e.organization_id for e in failed] == [None, None]
    assert failed[0].details == {"reason": "invalid_credentials_password"} and failed[0].result == "failure"
    assert failed[1].details == {"reason": "throttled"}
    assert events(svc, "login.succeeded")[0].actor_user_id == 5
    granted, denied = events(svc, "oauth.authorize")
    assert granted.details == {"client_id": "c1", "scopes": ["haccp.records.read"]}
    assert denied.result == "failure" and denied.details["reason"] == "access_denied"


def test_audit_failure_does_not_break_token_flow(svc):
    def boom(action, details):
        raise RuntimeError("db down")
    svc.audit = boom
    assert tokens_for(svc, 5, 2)["token_type"] == "Bearer"


# ---- app assembly ----

def test_parse_cors_origins():
    assert parse_cors_origins(" https://a.example.com/ ,http://localhost:3000,") == [
        "https://a.example.com", "http://localhost:3000"]
    assert parse_cors_origins("") == []
    for bad in ("*", "https://*.example.com", "a.example.com", "https://a.example.com/path"):
        with pytest.raises(SettingsError):
            parse_cors_origins(bad)


def make_app(svc, clock, origins="https://app.example.com"):
    from oauth.keys import generate_private_key_pem
    env = {"PUBLIC_BASE_URL": BASE, "OAUTH_SIGNING_KEYS": generate_private_key_pem(),
           "OAUTH_COOKIE_SECRET": SECRET, "CORS_ALLOWED_ORIGINS": origins,
           "OAUTH_PREREGISTERED_CLIENTS": '[{"client_id": "c2", "client_name": "Two", '
                                          f'"redirect_uris": ["{REDIRECT}"]}}]'}
    return create_app(env, engine=svc.engine)


def test_create_app_wires_routes_cors_and_audit(svc, clock):
    client = TestClient(make_app(svc, clock), base_url=BASE, follow_redirects=False)
    meta = client.get("/.well-known/oauth-authorization-server")
    assert meta.status_code == 200 and meta.json()["issuer"] == BASE
    assert client.get("/oauth/jwks.json").status_code == 200
    assert client.get("/account/grants").status_code == 401
    assert client.get("/login").status_code == 400              # login routes are mounted
    r = client.get("/oauth/authorize", params=auth_params(client_id="c2"))
    assert r.status_code == 302 and r.headers["location"] == "/login"
    # Pre-registered client from the environment was seeded.
    with svc.engine.connect() as c:
        assert c.execute(sa.text(
            "SELECT count(*) FROM oauth_clients WHERE client_id = 'c2'")).scalar() == 1
    # Failed token exchange reaches audit_events through the wired hook.
    r = client.post("/oauth/token", data={"grant_type": "authorization_code", "client_id": "c1",
                                          "code": "x", "code_verifier": VERIFIER,
                                          "redirect_uri": REDIRECT})
    assert r.status_code == 400
    assert events(svc, "oauth.token_exchange")[0].details["error_code"] == "invalid_grant"


def test_cors_allows_only_configured_origins(svc, clock):
    client = TestClient(make_app(svc, clock), base_url=BASE)
    ok = client.get("/oauth/jwks.json", headers={"Origin": "https://app.example.com"})
    assert ok.headers["access-control-allow-origin"] == "https://app.example.com"
    assert "access-control-allow-credentials" not in ok.headers
    bad = client.get("/oauth/jwks.json", headers={"Origin": "https://evil.example.com"})
    assert "access-control-allow-origin" not in bad.headers
    pre = client.options("/account/grants", headers={
        "Origin": "https://evil.example.com", "Access-Control-Request-Method": "GET"})
    assert "access-control-allow-origin" not in pre.headers
    none = TestClient(make_app(svc, clock, origins=""), base_url=BASE)
    r = none.get("/oauth/jwks.json", headers={"Origin": "https://app.example.com"})
    assert "access-control-allow-origin" not in r.headers


def test_database_url_auth_is_required():
    from oauth.app import auth_engine_from_env
    with pytest.raises(SettingsError):
        auth_engine_from_env({"DATABASE_URL": "postgresql://owner@db/x"})
