"""OAuth server logic and routes (task 6.2).

The service runs against in-memory SQLite built from the Core table
definitions, so the PostgreSQL-only parts (RLS, auth_grant_status) are not
covered here. Route tests are skipped when FastAPI is not installed.
"""
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import sqlalchemy as sa
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
from oauth import hashing, pkce  # noqa: E402
from oauth.clients import seed_preregistered_clients  # noqa: E402
from oauth.keys import KeySet, generate_private_key_pem  # noqa: E402
from oauth.service import (  # noqa: E402
    AuthorizationPageError, AuthorizationRedirectError, OAuthError, OAuthService,
)
from oauth.settings import SUPPORTED_SCOPES, OAuthSettings, SettingsError  # noqa: E402
from oauth.store import metadata as oauth_metadata, oauth_codes, oauth_grants, oauth_refresh_tokens  # noqa: E402
from oauth.tokens import TokenService  # noqa: E402

BASE = "https://haccp.example.com"
REDIRECT = "https://client.example.org/callback"
VERIFIER = "v" * 50
CHALLENGE = pkce.s256_challenge(VERIFIER)


class Clock:
    def __init__(self):
        self.now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


def make_service(clock, dcr=False, clients=None):
    engine = sa.create_engine("sqlite://", poolclass=StaticPool,
                              connect_args={"check_same_thread": False})
    oauth_metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(sa.text(
            "CREATE TABLE auth_attempts (subject_type TEXT, subject TEXT, window_start TIMESTAMP, "
            "count INTEGER DEFAULT 0, PRIMARY KEY (subject_type, subject, window_start))"))
    settings = OAuthSettings(public_base_url=BASE, dcr_enabled=dcr, dcr_max_per_hour=2)
    tokens = TokenService(KeySet.from_pem(generate_private_key_pem()), BASE, BASE + "/mcp", 900)
    seed_preregistered_clients(engine, clients if clients is not None else [
        {"client_id": "c1", "client_name": "Client 1", "redirect_uris": [REDIRECT]}])
    return OAuthService(engine, settings, tokens, clock=clock)


@pytest.fixture
def svc(clock):
    return make_service(clock)


def auth_params(**over):
    p = {"client_id": "c1", "redirect_uri": REDIRECT, "response_type": "code",
         "scope": "haccp.records.read", "state": "xyz", "code_challenge": CHALLENGE,
         "code_challenge_method": "S256"}
    p.update(over)
    return {k: v for k, v in p.items() if v is not None}


def get_code(svc, **over):
    req = svc.validate_authorization_request(auth_params(**over))
    return svc.issue_authorization_code(req, user_id=5, organization_id=2)


def exchange(svc, code, **over):
    p = {"grant_type": "authorization_code", "client_id": "c1", "code": code,
         "code_verifier": VERIFIER, "redirect_uri": REDIRECT}
    p.update(over)
    return svc.token(p)


def grant_row(svc, gid=1):
    with svc.engine.connect() as c:
        return c.execute(sa.select(oauth_grants).where(oauth_grants.c.id == gid)).first()


# ---- metadata and registry ------------------------------------------------

def test_metadata_urls_come_from_public_base_url(svc):
    doc = svc.metadata()
    for key in ("issuer", "authorization_endpoint", "token_endpoint", "revocation_endpoint", "jwks_uri"):
        assert doc[key].startswith(BASE)
    assert doc["code_challenge_methods_supported"] == ["S256"]
    assert doc["scopes_supported"] == list(SUPPORTED_SCOPES)
    assert "registration_endpoint" not in doc


def test_metadata_lists_registration_only_when_enabled(clock):
    assert make_service(clock, dcr=True).metadata()["registration_endpoint"] == BASE + "/oauth/register"


def test_settings_require_https_and_parse_clients():
    with pytest.raises(SettingsError):
        OAuthSettings.from_env({"PUBLIC_BASE_URL": "http://haccp.example.com"})
    s = OAuthSettings.from_env({
        "PUBLIC_BASE_URL": BASE + "/", "OAUTH_DCR_ENABLED": "true",
        "OAUTH_PREREGISTERED_CLIENTS": '[{"client_id":"a","redirect_uris":["https://x.test/cb"]}]'})
    assert s.public_base_url == BASE and s.dcr_enabled and len(s.preregistered_clients) == 1


def test_seeding_is_idempotent_and_rejects_bad_redirect(clock):
    svc = make_service(clock)
    entry = {"client_id": "c1", "redirect_uris": [REDIRECT]}
    assert seed_preregistered_clients(svc.engine, [entry]) == 0
    with pytest.raises(SettingsError):
        seed_preregistered_clients(svc.engine, [{"client_id": "z", "redirect_uris": ["http://evil.test/cb"]}])


# ---- authorize ------------------------------------------------------------

@pytest.mark.parametrize("over", [
    {"code_challenge": None}, {"code_challenge_method": "plain"}, {"code_challenge_method": None},
])
def test_authorize_rejects_missing_challenge_or_non_s256(svc, over):
    with pytest.raises(AuthorizationRedirectError) as e:
        svc.validate_authorization_request(auth_params(**over))
    assert e.value.error == "invalid_request" and e.value.state == "xyz"
    assert e.value.redirect_uri == REDIRECT


@pytest.mark.parametrize("over", [
    {"client_id": "nope"}, {"redirect_uri": REDIRECT + "/"}, {"redirect_uri": REDIRECT + "?a=1"},
    {"redirect_uri": None},
])
def test_authorize_page_error_not_redirect(svc, over):
    with pytest.raises(AuthorizationPageError):
        svc.validate_authorization_request(auth_params(**over))


def test_authorize_scope_and_resource_checks(svc):
    with pytest.raises(AuthorizationRedirectError) as e:
        svc.validate_authorization_request(auth_params(scope="haccp.records.read admin"))
    assert e.value.error == "invalid_scope"
    with pytest.raises(AuthorizationRedirectError) as e:
        svc.validate_authorization_request(auth_params(resource="https://other.test/mcp"))
    assert e.value.error == "invalid_target"
    ok = svc.validate_authorization_request(auth_params(resource=BASE + "/mcp"))
    assert ok.scopes == ("haccp.records.read",)


# ---- token: code exchange -------------------------------------------------

def test_code_exchange_issues_tokens_and_stores_only_hashes(svc):
    code = get_code(svc)
    out = exchange(svc, code)
    assert out["token_type"] == "Bearer" and out["expires_in"] == 900
    claims = svc.tokens.verify_access_token(out["access_token"], now=svc._clock().timestamp())
    assert (claims.user_id, claims.organization_id, claims.grant_id) == (5, 2, "1")
    with svc.engine.connect() as c:
        stored = [r.code_hash for r in c.execute(sa.select(oauth_codes))]
        stored += [r.token_hash for r in c.execute(sa.select(oauth_refresh_tokens))]
    assert hashing.hash_secret(code) in stored and hashing.hash_secret(out["refresh_token"]) in stored
    assert code not in stored and out["refresh_token"] not in stored


def test_code_reuse_is_rejected_and_revokes_grant(svc):
    code = get_code(svc)
    first = exchange(svc, code)
    with pytest.raises(OAuthError) as e:
        exchange(svc, code)
    assert e.value.error == "invalid_grant"
    assert grant_row(svc).revoked_at is not None and grant_row(svc).revoke_reason == "code_reuse"
    with pytest.raises(OAuthError):  # refresh token issued from the code is dead too
        svc.token({"grant_type": "refresh_token", "client_id": "c1",
                   "refresh_token": first["refresh_token"]})


@pytest.mark.parametrize("over", [
    {"code_verifier": "w" * 50}, {"redirect_uri": "https://client.example.org/other"},
])
def test_code_exchange_checks_verifier_and_redirect(svc, over):
    with pytest.raises(OAuthError) as e:
        exchange(svc, get_code(svc), **over)
    assert e.value.error == "invalid_grant"


def test_code_exchange_wrong_client_and_expiry(svc, clock):
    seed_preregistered_clients(svc.engine, [{"client_id": "c2", "redirect_uris": [REDIRECT]}])
    with pytest.raises(OAuthError) as e:
        exchange(svc, get_code(svc), client_id="c2")
    assert e.value.error == "invalid_grant"
    code = get_code(svc)
    clock.now += timedelta(seconds=61)
    with pytest.raises(OAuthError) as e:
        exchange(svc, code)
    assert e.value.error == "invalid_grant"
    with pytest.raises(OAuthError) as e:
        exchange(svc, code, client_id="unknown")
    assert e.value.error == "invalid_client" and e.value.status == 401


# ---- token: refresh -------------------------------------------------------

def refresh(svc, token, **over):
    p = {"grant_type": "refresh_token", "client_id": "c1", "refresh_token": token}
    p.update(over)
    return svc.token(p)


def test_refresh_rotates_and_reuse_revokes_grant(svc):
    first = exchange(svc, get_code(svc))
    second = refresh(svc, first["refresh_token"])
    assert second["refresh_token"] != first["refresh_token"]
    svc.tokens.verify_access_token(second["access_token"], now=svc._clock().timestamp())
    with pytest.raises(OAuthError) as e:  # old token presented again
        refresh(svc, first["refresh_token"])
    assert e.value.error == "invalid_grant"
    assert grant_row(svc).revoke_reason == "refresh_reuse"
    with pytest.raises(OAuthError):  # the rotated token is revoked with the grant
        refresh(svc, second["refresh_token"])


def test_refresh_scope_narrowing_and_client_binding(svc, clock):
    first = exchange(svc, get_code(svc))
    with pytest.raises(OAuthError) as e:
        refresh(svc, first["refresh_token"], scope="haccp.export")
    assert e.value.error == "invalid_scope"
    seed_preregistered_clients(svc.engine, [{"client_id": "c2", "redirect_uris": [REDIRECT]}])
    nxt = exchange(svc, get_code(svc))
    with pytest.raises(OAuthError) as e:
        refresh(svc, nxt["refresh_token"], client_id="c2")
    assert e.value.error == "invalid_grant"


def test_refresh_expiry_capped_at_30_days(svc, clock):
    out = exchange(svc, get_code(svc))
    clock.now += timedelta(days=31)
    with pytest.raises(OAuthError):
        refresh(svc, out["refresh_token"])


# ---- revoke ---------------------------------------------------------------

def test_revoke_refresh_token_ends_grant(svc):
    out = exchange(svc, get_code(svc))
    svc.revoke({"token": out["refresh_token"], "client_id": "c1"})
    assert grant_row(svc).revoked_at is not None
    with pytest.raises(OAuthError):
        refresh(svc, out["refresh_token"])


def test_revoke_access_token_and_unknown_token(svc):
    svc.revoke({"token": "garbage"})  # accepted silently
    out = exchange(svc, get_code(svc))
    svc.revoke({"token": out["access_token"]})
    assert grant_row(svc).revoked_at is not None


def test_revoke_with_other_client_id_does_nothing(svc):
    out = exchange(svc, get_code(svc))
    svc.revoke({"token": out["refresh_token"], "client_id": "other"})
    assert grant_row(svc).revoked_at is None


# ---- dynamic registration -------------------------------------------------

def test_register_disabled_by_default(svc):
    with pytest.raises(OAuthError) as e:
        svc.register({"redirect_uris": ["https://a.test/cb"]}, "1.2.3.4")
    assert e.value.status == 404


def test_register_validates_and_rate_limits(clock):
    svc = make_service(clock, dcr=True)
    ok = svc.register({"client_name": "X", "redirect_uris": ["https://a.test/cb"]}, "1.2.3.4")
    assert ok["client_id"].startswith("dcr_") and ok["token_endpoint_auth_method"] == "none"
    assert svc.validate_authorization_request(
        auth_params(client_id=ok["client_id"], redirect_uri="https://a.test/cb")).client_name == "X"
    with pytest.raises(OAuthError) as e:
        svc.register({"redirect_uris": ["http://a.test/cb"]}, "1.2.3.4")
    assert e.value.error == "invalid_redirect_uri"
    with pytest.raises(OAuthError) as e:  # third call in the hour (limit 2)
        svc.register({"redirect_uris": ["https://a.test/cb"]}, "1.2.3.4")
    assert e.value.status == 429
    svc.register({"redirect_uris": ["https://a.test/cb"]}, "9.9.9.9")  # other source unaffected


def test_register_rejects_confidential_client_and_unknown_scope(clock):
    svc = make_service(clock, dcr=True)
    base = {"redirect_uris": ["https://a.test/cb"]}
    for extra in ({"token_endpoint_auth_method": "client_secret_basic"}, {"scope": "root"}):
        with pytest.raises(OAuthError) as e:
            svc.register({**base, **extra}, "1.1.1.1")
        assert e.value.error == "invalid_client_metadata"


# ---- routes (need FastAPI) ------------------------------------------------

def _text(body):
    from fastapi.responses import PlainTextResponse
    return PlainTextResponse(body)


def _client(svc, begin_login=None):
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from oauth.routes import build_router
    app = FastAPI()
    app.include_router(build_router(svc, begin_login))
    return TestClient(app, follow_redirects=False)


def test_routes_authorize_error_page_vs_redirect(svc):
    c = _client(svc)
    r = c.get("/oauth/authorize", params=auth_params(client_id="nope"))
    assert r.status_code == 400 and "location" not in r.headers
    r = c.get("/oauth/authorize", params=auth_params(code_challenge_method="plain"))
    assert r.status_code == 302
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert q["error"] == ["invalid_request"] and q["state"] == ["xyz"]
    r = c.get("/oauth/authorize", params=auth_params())
    assert r.status_code == 503  # no login hook wired yet (task 6.3)


def test_routes_token_flow_and_metadata(svc):
    c = _client(svc, begin_login=lambda req, ar: _text("login"))
    assert c.get("/oauth/authorize", params=auth_params()).text == "login"
    assert c.get("/.well-known/oauth-authorization-server").json()["issuer"] == BASE
    assert c.get("/oauth/jwks.json").json()["keys"][0]["alg"] == "ES256"
    code = get_code(svc)
    r = c.post("/oauth/token", data={"grant_type": "authorization_code", "client_id": "c1",
                                     "code": code, "code_verifier": VERIFIER, "redirect_uri": REDIRECT})
    assert r.status_code == 200 and r.headers["cache-control"] == "no-store"
    r = c.post("/oauth/token", data={"grant_type": "authorization_code", "client_id": "c1",
                                     "code": code, "code_verifier": VERIFIER, "redirect_uri": REDIRECT})
    assert r.status_code == 400 and r.json()["error"] == "invalid_grant"
    assert c.post("/oauth/revoke", data={"token": "x"}).status_code == 200
    assert c.post("/oauth/register", json={}).status_code == 404
