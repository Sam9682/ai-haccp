"""Login, consent, SSO hook, and throttling (task 6.3).

Runs on in-memory SQLite, like test_oauth_endpoints. The ``auth_find_user``
function path is PostgreSQL-only and is not covered here. Route tests are
skipped when FastAPI is not installed.
"""
import hashlib
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
import sqlalchemy as sa
from hypothesis import given, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
from test_oauth_endpoints import BASE, CHALLENGE, REDIRECT, VERIFIER, auth_params, make_service  # noqa: E402
from oauth import identity  # noqa: E402
from oauth.settings import SUPPORTED_SCOPES, SettingsError  # noqa: E402
from oauth.throttle import LoginThrottle, ThrottleLimits  # noqa: E402

SECRET = "s" * 40


def sha(pw):
    return hashlib.sha256(pw.encode()).hexdigest()


@pytest.fixture
def svc(clock):
    from test_oauth_endpoints import make_service as ms
    s = ms(clock)
    with s.engine.begin() as conn:
        conn.execute(sa.text(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, password_hash TEXT, name TEXT, "
            "role TEXT, organization_id INTEGER, is_active BOOLEAN)"))
        conn.execute(sa.text(
            "INSERT INTO users VALUES (1,'ann@x.fr',:p,'Ann','manager',7,1),"
            "(2,'off@x.fr',:p,'Off','user',7,0),(3,'orphan@x.fr',:p,'Orph','user',NULL,1)"),
            {"p": sha("pw1")})
    return s


@pytest.fixture
def clock():
    from test_oauth_endpoints import Clock
    return Clock()


# ---- identity hook ----

def test_password_hook(svc):
    ok = identity.authenticate_password(svc.engine, "ANN@x.fr", "pw1")
    assert (ok.user_id, ok.organization_id) == (1, 7)
    assert identity.authenticate_password(svc.engine, "ann@x.fr", "bad") is None
    assert identity.authenticate_password(svc.engine, "off@x.fr", "pw1") is None      # inactive
    assert identity.authenticate_password(svc.engine, "orphan@x.fr", "pw1") is None   # no tenant
    assert identity.authenticate_password(svc.engine, "nobody@x.fr", "pw1") is None


def test_sso_hook_never_creates_accounts(svc):
    validate = {"good": {"email": "ann@x.fr"}, "ghost": {"email": "ghost@x.fr"}}.get
    assert identity.authenticate_sso(svc.engine, "good", validate).user_id == 1
    assert identity.authenticate_sso(svc.engine, "forged", validate) is None
    assert identity.authenticate_sso(svc.engine, "ghost", validate) is None
    with svc.engine.connect() as c:
        assert c.execute(sa.text("SELECT count(*) FROM users")).scalar() == 3


# ---- throttle ----

def test_throttle_per_account_per_ip_and_window(svc, clock):
    t = LoginThrottle(svc.engine, ThrottleLimits(max_per_account=2, max_per_ip=3, window_seconds=60),
                      clock=clock)
    assert not t.is_blocked("ann@x.fr", "1.1.1.1")
    t.record_failure("Ann@x.fr", "1.1.1.1")
    t.record_failure("ann@x.fr", "2.2.2.2")
    assert t.is_blocked("ann@x.fr", "9.9.9.9")           # account limit, any address
    assert not t.is_blocked("bob@x.fr", "1.1.1.1")       # other account, ip at 1 of 3
    t.record_failure("bob@x.fr", "1.1.1.1")
    t.record_failure("cy@x.fr", "1.1.1.1")
    assert t.is_blocked("zed@x.fr", "1.1.1.1")           # ip limit, any account
    clock.now += timedelta(seconds=61)
    assert not t.is_blocked("ann@x.fr", "1.1.1.1")       # new window


def test_throttle_limits_from_env():
    lim = ThrottleLimits.from_env({"LOGIN_MAX_FAILURES_PER_ACCOUNT": "3",
                                   "LOGIN_MAX_FAILURES_PER_IP": "9"})
    assert (lim.max_per_account, lim.max_per_ip) == (3, 9)
    with pytest.raises(ValueError):
        ThrottleLimits.from_env({"LOGIN_MAX_FAILURES_PER_IP": "0"})


# ---- cookie, pages (need FastAPI) ----

fastapi = pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from oauth.login import (  # noqa: E402
    COOKIE_NAME, SCOPE_LABELS_FR, CookieSigner, LoginController, LoginSettings,
)
from oauth.routes import build_router  # noqa: E402


def test_scope_labels_cover_the_ten_scopes():
    assert len(SUPPORTED_SCOPES) == 10
    assert set(SCOPE_LABELS_FR) == set(SUPPORTED_SCOPES)


def test_cookie_secret_must_be_long():
    with pytest.raises(SettingsError):
        CookieSigner("short")


@given(st.dictionaries(st.text(max_size=5), st.integers(), max_size=4), st.integers(0, 200))
def test_cookie_roundtrip_and_tamper(data, pos):
    s = CookieSigner(SECRET)
    value = s.dumps(data)
    loaded = s.loads(value)
    assert loaded is not None and {k: loaded[k] for k in data} == data
    i = pos % len(value)
    tampered = value[:i] + ("A" if value[i] != "A" else "B") + value[i + 1:]
    assert s.loads(tampered) is None
    assert CookieSigner("t" * 40).loads(value) is None


def test_cookie_expires():
    now = [1000.0]
    s = CookieSigner(SECRET, clock=lambda: now[0])
    v = s.dumps({"a": 1}, ttl=10)
    now[0] += 11
    assert s.loads(v) is None


def make_app(svc, settings=None, **kw):
    ctl = LoginController(svc, settings or LoginSettings(cookie_secret=SECRET), **kw)
    app = FastAPI()
    app.include_router(build_router(svc, ctl.begin_login))
    app.include_router(ctl.router())
    return TestClient(app, base_url=BASE, follow_redirects=False), ctl


def csrf_of(resp):
    return re.search(r'name="csrf" value="([^"]+)"', resp.text).group(1)


def start(client, expect=None, **over):
    """Start authorization. The entry point is /login, or /login/sso when SSO is enabled."""
    r = client.get("/oauth/authorize", params=auth_params(**over))
    assert r.status_code == 302
    assert r.headers["location"] in ((expect,) if expect else ("/login", "/login/sso"))
    return r


def post_pairs(client, path, pairs):
    return client.post(path, content=urlencode(pairs),
                       headers={"Content-Type": "application/x-www-form-urlencoded"})


def login(client, user="ann@x.fr", pw="pw1"):
    page = client.get("/login")
    return client.post("/login", data={"csrf": csrf_of(page), "username": user, "password": pw})


def test_pending_cookie_flags_and_security_headers(svc):
    client, _ = make_app(svc)
    r = start(client)
    cookie = r.headers["set-cookie"].lower()
    assert COOKIE_NAME in cookie and "httponly" in cookie and "samesite=lax" in cookie
    assert "secure" in cookie
    page = client.get("/login")
    assert page.status_code == 200 and "Client 1" in page.text
    assert page.headers["x-frame-options"] == "DENY"
    assert page.headers["referrer-policy"] == "no-referrer"
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]


def test_login_without_cookie_is_refused(svc):
    client, _ = make_app(svc)
    assert client.get("/login").status_code == 400
    assert client.get("/oauth/consent").status_code == 400


def test_full_flow_issues_code_and_exchange_works(svc):
    client, _ = make_app(svc)
    start(client, scope=" ".join(SUPPORTED_SCOPES), state="st1")
    r = login(client)
    assert r.status_code == 303 and r.headers["location"] == "/oauth/consent"
    page = client.get("/oauth/consent")
    assert "Client 1" in page.text
    for scope in SUPPORTED_SCOPES:
        assert f'value="{scope}"' in page.text
    assert page.headers["x-frame-options"] == "DENY"
    r = post_pairs(client, "/oauth/consent", [
        ("csrf", csrf_of(page)), ("decision", "approve"),
        ("scope", "haccp.records.read"), ("scope", "haccp.profile.read")])
    assert r.status_code == 302
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert r.headers["location"].startswith(REDIRECT) and q["state"] == ["st1"] and q["iss"] == [BASE]
    tok = svc.token({"grant_type": "authorization_code", "client_id": "c1", "code": q["code"][0],
                     "code_verifier": VERIFIER, "redirect_uri": REDIRECT})
    assert sorted(tok["scope"].split()) == ["haccp.profile.read", "haccp.records.read"]
    claims = svc.tokens.verify_access_token(tok["access_token"], now=svc._clock().timestamp())
    assert (claims.user_id, claims.organization_id) == (1, 7)
    # Pending cookie is cleared.
    assert client.get("/oauth/consent").status_code == 400


def test_deny_and_empty_choice_redirect_access_denied(svc):
    for fields in ([("decision", "deny"), ("scope", "haccp.records.read")], [("decision", "approve")]):
        client, _ = make_app(svc)
        start(client)
        login(client)
        page = client.get("/oauth/consent")
        r = post_pairs(client, "/oauth/consent", [("csrf", csrf_of(page))] + fields)
        q = parse_qs(urlsplit(r.headers["location"]).query)
        assert q["error"] == ["access_denied"] and q["state"] == ["xyz"] and "code" not in q


def test_csrf_enforced_on_login_and_consent(svc):
    client, _ = make_app(svc)
    start(client)
    r = client.post("/login", data={"csrf": "wrong", "username": "ann@x.fr", "password": "pw1"})
    assert r.status_code == 403
    login(client)
    r = post_pairs(client, "/oauth/consent", [
        ("csrf", "wrong"), ("decision", "approve"), ("scope", "haccp.records.read")])
    assert r.status_code == 403
    with svc.engine.connect() as c:
        assert c.execute(sa.text("SELECT count(*) FROM oauth_codes")).scalar() == 0


def test_consent_requires_login(svc):
    client, _ = make_app(svc)
    start(client)
    page = client.get("/login")
    assert client.get("/oauth/consent").headers["location"] == "/login"
    r = post_pairs(client, "/oauth/consent", [
        ("csrf", csrf_of(page)), ("decision", "approve"), ("scope", "haccp.records.read")])
    assert r.status_code == 403


def test_wrong_password_is_generic_and_throttled(svc, monkeypatch):
    monkeypatch.setenv("LOGIN_MAX_FAILURES_PER_ACCOUNT", "2")
    audits = []
    ctl_settings = LoginSettings(cookie_secret=SECRET, limits=ThrottleLimits.from_env())
    ctl = LoginController(svc, ctl_settings, audit=lambda a, d: audits.append((a, d)))
    app = FastAPI()
    app.include_router(build_router(svc, ctl.begin_login))
    app.include_router(ctl.router())
    client = TestClient(app, base_url=BASE, follow_redirects=False)
    start(client)
    for _ in range(2):
        r = login(client, pw="bad")
        assert r.status_code == 401 and "Identifiants incorrects" in r.text
    r = login(client, pw="pw1")                      # right password, account now locked
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    r = login(client, user="nobody@x.fr", pw="x")    # unknown account behaves the same
    assert r.status_code == 401
    assert [a for a, _ in audits].count("login_failed") == 3
    assert "login_blocked" in [a for a, _ in audits]
    assert all("pw" not in str(d) and "bad" not in str(d) for _, d in audits)


def test_sso_flow(svc):
    validate = {"tok": {"email": "ann@x.fr"}}.get
    ctl_settings = LoginSettings(cookie_secret=SECRET, sso_provider_url="https://sso.example.com")
    ctl = LoginController(svc, ctl_settings, sso_validator=validate)
    app = FastAPI()
    app.include_router(build_router(svc, ctl.begin_login))
    app.include_router(ctl.router())
    client = TestClient(app, base_url=BASE, follow_redirects=False)
    start(client, expect="/login/sso")
    assert "/login/sso" in client.get("/login").text
    r = client.get("/login/sso")
    target = urlsplit(r.headers["location"])
    assert target.netloc == "sso.example.com" and target.path == "/sso/auth"
    q = parse_qs(target.query)
    assert q["redirect_uri"] == [BASE + "/login/sso/callback"]
    # Bad token, then wrong state, then success.
    r = client.get("/login/sso/callback", params={"token": "forged", "state": q["state"][0]})
    assert r.status_code == 401
    client.get("/login/sso")
    r = client.get("/login/sso/callback", params={"token": "tok", "state": "other"})
    assert r.status_code == 403
    q = parse_qs(urlsplit(client.get("/login/sso").headers["location"]).query)
    r = client.get("/login/sso/callback", params={"token": "tok", "state": q["state"][0]})
    assert r.status_code == 303 and r.headers["location"] == "/oauth/consent"


def test_sso_start_sends_app_id_and_signed_state_with_nonce_in_cookie(svc):
    from oauth import sso_state
    settings = LoginSettings(cookie_secret=SECRET, sso_provider_url="https://sso.example.com",
                             sso_mode="strict", sso_app_id="haccp-app", sso_app_secret="s3cret")
    ctl = LoginController(svc, settings, sso_validator={"tok": {"sub": "u"}}.get)
    app = FastAPI()
    app.include_router(build_router(svc, ctl.begin_login))
    app.include_router(ctl.router())
    client = TestClient(app, base_url=BASE, follow_redirects=False)
    start(client, expect="/login/sso")
    q = parse_qs(urlsplit(client.get("/login/sso").headers["location"]).query)
    assert q["app_id"] == ["haccp-app"]
    nonce = sso_state.verify_state(ctl.signer, q["state"][0])
    assert nonce
    pending = ctl.signer.loads(client.cookies.get("haccp_oauth_pending"))
    assert pending["sso"] == nonce


def test_sso_disabled_without_provider(svc):
    client, _ = make_app(svc)
    start(client)
    assert "/login/sso" not in client.get("/login").text
    assert client.get("/login/sso").status_code == 503


def _sso_env(**over):
    env = {"OAUTH_COOKIE_SECRET": SECRET}
    env.update(over)
    return env


def test_sso_mode_settings():
    s = LoginSettings.from_env(_sso_env())
    assert s.sso_mode == "legacy" and s.sso_app_id == "" and s.sso_app_secret == ""
    for mode in ("off", "legacy", "OFF "):
        assert LoginSettings.from_env(_sso_env(SSO_MODE=mode)).sso_mode == mode.strip().lower()
    with pytest.raises(SettingsError):
        LoginSettings.from_env(_sso_env(SSO_MODE="on"))
    s = LoginSettings.from_env(_sso_env(SSO_MODE="strict", SSO_APP_ID="haccp",
                                        SSO_APP_SECRET="s3cret-value"))
    assert (s.sso_mode, s.sso_app_id, s.sso_app_secret) == ("strict", "haccp", "s3cret-value")
    assert "s3cret-value" not in repr(s)
    for partial in ({"SSO_APP_ID": "haccp"}, {"SSO_APP_SECRET": "s3cret-value"},
                    {"SSO_APP_ID": "haccp", "SSO_APP_SECRET": "  "}, {}):
        with pytest.raises(SettingsError) as exc:
            LoginSettings.from_env(_sso_env(SSO_MODE="strict", **partial))
        assert "s3cret-value" not in str(exc.value)


def test_sso_provider_url_must_be_https_or_loopback():
    for ok in ("https://sso.example.com", "http://localhost:8001", "http://127.0.0.1",
               "http://[::1]:9000"):
        assert LoginSettings.from_env(_sso_env(SSO_PROVIDER_URL=ok)).sso_provider_url == ok
    for bad in ("http://sso.example.com", "ftp://localhost", "sso.example.com",
                "https://", "https://sso.example.com/?a=1"):
        with pytest.raises(SettingsError):
            LoginSettings.from_env(_sso_env(SSO_PROVIDER_URL=bad))


def test_sso_mode_off_hides_sso_and_keeps_password(svc):
    validate = {"tok": {"email": "ann@x.fr"}}.get
    settings = LoginSettings(cookie_secret=SECRET, sso_provider_url="https://sso.example.com",
                             sso_mode="off")
    client, _ = make_app(svc, settings, sso_validator=validate)
    start(client)
    assert "/login/sso" not in client.get("/login").text
    assert client.get("/login/sso").status_code == 404
    assert client.get("/login/sso/callback", params={"token": "tok"}).status_code == 404
    r = login(client)
    assert r.status_code == 303 and r.headers["location"] == "/oauth/consent"


def test_client_name_is_escaped(svc):
    from oauth.clients import insert_client
    with svc.engine.begin() as conn:
        insert_client(conn, client_id="x1", client_name="<script>alert(1)</script>",
                      redirect_uris=[REDIRECT], scopes=list(SUPPORTED_SCOPES), registration="dynamic")
    client, _ = make_app(svc)
    client.get("/oauth/authorize", params=auth_params(client_id="x1"))
    assert "<script>" not in client.get("/login").text


# ---- P0: OAuth login redirect must stay inside the application (no HTTP 405) ----

PREFIX = "/admin/ai-haccp"


def make_prefixed(svc_factory, clock=None, *, sso=True, mode="strict", validator=None):
    """App whose public base carries the platform prefix, as in production."""
    from dataclasses import replace
    svc = svc_factory
    with svc.engine.begin() as conn:     # strict mode: provider sub 'u1' linked to user 1
        if not conn.execute(sa.text("SELECT 1 FROM sso_identities WHERE subject='u1'")).first():
            conn.execute(sa.text("INSERT INTO sso_identities (provider, subject, user_id) "
                                 "VALUES ('agentic-ai', 'u1', 1)"))
    svc.settings = replace(svc.settings, public_base_url=BASE + PREFIX)
    settings = LoginSettings(
        cookie_secret=SECRET, sso_mode=mode if sso else "off",
        sso_provider_url="https://sso.example.com" if sso else "",
        sso_app_id="haccp-app" if sso else "", sso_app_secret="s3cret" if sso else "")
    ctl = LoginController(svc, settings, sso_validator=validator, clock=clock or time.time)
    app = FastAPI()
    app.include_router(build_router(svc, ctl.begin_login))
    app.include_router(ctl.router())
    return TestClient(app, base_url=BASE, follow_redirects=False), ctl


def _complete_sso(client, ctl, token="tok"):
    """Provider return: cross-site POST (no pending cookie), then same-site GET."""
    from oauth import sso_state
    r = client.get("/login/sso")
    q = parse_qs(urlsplit(r.headers["location"]).query)
    pending = client.cookies.get("haccp_oauth_pending")
    client.cookies.delete("haccp_oauth_pending")           # SameSite=Lax: absent on cross-site POST
    cb = post_pairs(client, "/login/sso/callback", [("token", token), ("state", q["state"][0])])
    client.cookies.set("haccp_oauth_pending", pending, domain=urlsplit(BASE).hostname)
    return cb, q


def test_authorize_never_redirects_to_root_login(svc, clock):
    """GET /oauth/authorize must not target the platform's POST-only /login (405)."""
    for sso in (True, False):
        client, _ = make_prefixed(svc, sso=sso, validator={"tok": {"sub": "u"}}.get)
        r = client.get("/oauth/authorize", params=auth_params())
        loc = r.headers["location"]
        assert r.status_code == 302
        assert loc.startswith(PREFIX + "/login"), loc
        assert loc != "/login"
        assert loc == (PREFIX + "/login/sso" if sso else PREFIX + "/login")


def test_prefixed_pages_post_to_prefixed_endpoints(svc, clock):
    client, _ = make_prefixed(svc, sso=True, mode="legacy", validator={}.get)
    client.get("/oauth/authorize", params=auth_params())
    page = client.get("/login")
    assert f'action="{PREFIX}/login"' in page.text
    assert f'href="{PREFIX}/login/sso"' in page.text
    r = client.post("/login", data={"csrf": csrf_of(page), "username": "ann@x.fr", "password": "pw1"})
    assert r.status_code == 303 and r.headers["location"] == PREFIX + "/oauth/consent"
    consent = client.get("/oauth/consent")
    assert f'action="{PREFIX}/oauth/consent"' in consent.text


def test_unauthenticated_user_authenticates_and_resumes_oauth(svc, clock):
    validate = {"tok": {"sub": "u1", "email": "ann@x.fr", "amr": ["pwd", "mfa"]}}.get
    client, ctl = make_prefixed(svc, validator=validate)
    r = client.get("/oauth/authorize", params=auth_params(state="resume-me"))
    assert r.headers["location"] == PREFIX + "/login/sso"
    sso = client.get("/login/sso")
    target = urlsplit(sso.headers["location"])
    assert target.netloc == "sso.example.com" and target.path == "/sso/auth"
    cb, _ = _complete_sso(client, ctl)
    assert cb.status_code == 303 and cb.headers["location"] == PREFIX + "/login/sso/complete"
    done = client.get("/login/sso/complete")
    assert done.status_code == 303 and done.headers["location"] == PREFIX + "/oauth/consent"
    page = client.get("/oauth/consent")                    # consent required, never skipped
    assert page.status_code == 200 and "Client 1" in page.text
    r = post_pairs(client, "/oauth/consent", [("csrf", csrf_of(page)), ("decision", "approve"),
                                              ("scope", "haccp.records.read")])
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert r.headers["location"].startswith(REDIRECT + "?")      # exact registered redirect URI
    assert q["state"] == ["resume-me"] and q["iss"] == [BASE + PREFIX]
    tok = svc.token({"grant_type": "authorization_code", "client_id": "c1", "code": q["code"][0],
                     "code_verifier": VERIFIER, "redirect_uri": REDIRECT})
    assert tok["access_token"]
    # Authorization code is single use.
    with pytest.raises(Exception):
        svc.token({"grant_type": "authorization_code", "client_id": "c1", "code": q["code"][0],
                   "code_verifier": VERIFIER, "redirect_uri": REDIRECT})
    # Pending transaction is cleared after completion.
    assert client.get("/oauth/consent").status_code == 400


def test_reused_provider_session_needs_no_credentials(svc, clock):
    """Session already open at the provider: the browser never sees a credential form."""
    validate = {"tok": {"sub": "u1", "email": "ann@x.fr", "amr": ["pwd", "mfa"]}}.get
    client, ctl = make_prefixed(svc, validator=validate)
    r = client.get("/oauth/authorize", params=auth_params())
    assert "csrf" not in r.text and "password" not in r.text
    cb, _ = _complete_sso(client, ctl)
    assert cb.status_code == 303 and "password" not in cb.text


def test_expired_transaction_is_refused(svc, clock):
    now = [1_000_000.0]
    client, ctl = make_prefixed(svc, lambda: now[0], validator={"tok": {"email": "ann@x.fr"}}.get)
    client.get("/oauth/authorize", params=auth_params())
    now[0] += 601                                           # pending cookie TTL is 600 s
    assert client.get("/login").status_code == 400
    assert client.get("/oauth/consent").status_code == 400
    assert client.get("/login/sso").status_code == 400
    with svc.engine.connect() as c:
        assert c.execute(sa.text("SELECT count(*) FROM oauth_codes")).scalar() == 0


def test_invalid_session_and_tampered_cookie_are_refused(svc, clock):
    client, ctl = make_prefixed(svc, validator={"tok": {"email": "ann@x.fr"}}.get)
    client.get("/oauth/authorize", params=auth_params())
    good = client.cookies.get("haccp_oauth_pending")
    # Forged provider token, replayed state, and unsigned/tampered cookies.
    cb, q = _complete_sso(client, ctl, token="forged")
    assert cb.status_code == 401
    replay = post_pairs(client, "/login/sso/callback", [("token", "tok"), ("state", q["state"][0])])
    assert replay.status_code == 403                        # state is single use
    client.cookies.set("haccp_oauth_pending", good[:-2] + "xx", domain=urlsplit(BASE).hostname)
    assert client.get("/login").status_code == 400
    client.cookies.set("haccp_oauth_pending", "e30.AAAA", domain=urlsplit(BASE).hostname)
    assert client.get("/oauth/consent").status_code == 400
    r = client.get("/login/sso/complete")                   # no result cookie: no code issued
    assert r.status_code == 400
    with svc.engine.connect() as c:
        assert c.execute(sa.text("SELECT count(*) FROM oauth_codes")).scalar() == 0


def test_settings_path_helper():
    from oauth.settings import OAuthSettings
    assert OAuthSettings(public_base_url="https://h.example").path("/login") == "/login"
    assert OAuthSettings(public_base_url="https://h.example/admin/ai-haccp").path("/login") \
        == "/admin/ai-haccp/login"
