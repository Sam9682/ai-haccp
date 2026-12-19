"""Authentication middleware of the remote MCP server (task 7.3). SQLite, no PostgreSQL."""
import sys
import time
from pathlib import Path

import jwt
import pytest
import sqlalchemy as sa
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))

pytest.importorskip("starlette")
from starlette.applications import Starlette  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402
from starlette.routing import Route  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from oauth.keys import KeySet, generate_private_key_pem  # noqa: E402
from oauth.store import metadata as oauth_metadata  # noqa: E402
from oauth.tokens import TokenService  # noqa: E402
from remote_mcp import metrics  # noqa: E402
from remote_mcp.auth import (  # noqa: E402
    Authenticator, AuthMiddleware, SqlAuthStore, www_authenticate,
)
from services.context import Role  # noqa: E402

BASE = "https://haccp.example.com"
NOW = float(int(time.time()))  # PyJWT checks iat against the real clock
CHALLENGE = f'Bearer resource_metadata="{BASE}/.well-known/oauth-protected-resource"'


def _failures(reason):
    return metrics.authentication_failures.labels(reason)._value.get()


class Env:
    def __init__(self, limit=100):
        self.engine = sa.create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        oauth_metadata.create_all(self.engine)
        with self.engine.begin() as c:
            for ddl in (
                "CREATE TABLE users (id INTEGER, organization_id INTEGER, is_active BOOLEAN, role TEXT)",
                "CREATE TABLE establishments (id INTEGER, organization_id INTEGER)",
                "CREATE TABLE memberships (organization_id INTEGER, user_id INTEGER, "
                "establishment_id INTEGER, role TEXT, can_export BOOLEAN, active BOOLEAN)",
                "CREATE TABLE rate_limits (user_id INTEGER NOT NULL, window_start TEXT NOT NULL, "
                "count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (user_id, window_start))",
                "INSERT INTO users VALUES (7, 3, 1, 'admin'), (8, 3, 1, 'user'), (9, 3, 1, 'user')",
                "INSERT INTO establishments VALUES (11, 3), (12, 3), (99, 4)",
                "INSERT INTO memberships VALUES (3, 7, NULL, 'manager', 0, 1)",
                "INSERT INTO memberships VALUES (3, 9, NULL, 'manager', 0, 0)",
                "INSERT INTO oauth_grants (id, organization_id, user_id, client_id, scopes) "
                "VALUES (5, 3, 7, 'c1', 'haccp.records.read')",
            ):
                c.execute(sa.text(ddl))
        self.keys = KeySet.from_pem(generate_private_key_pem())
        self.tokens = TokenService(self.keys, BASE, BASE + "/mcp", 900)
        self.calls = []
        auth = Authenticator(self.tokens, SqlAuthStore(self.engine), rate_limit=limit,
                             clock=lambda: NOW)

        async def mcp(request):
            self.calls.append(getattr(request.state, "tenant_context", None))
            return JSONResponse({"ok": True})

        async def health(request):
            return JSONResponse({"status": "ok"})

        app = Starlette(routes=[Route("/mcp", mcp, methods=["GET", "POST", "OPTIONS"]),
                                Route("/health", health)])
        app.add_middleware(AuthMiddleware, authenticator=auth, public_base_url=BASE)
        self.client = TestClient(app)

    def token(self, **kw):
        args = dict(user_id=7, organization_id=3, scopes=["haccp.records.read"],
                    grant_id="5", now=NOW)
        args.update(kw)
        return self.tokens.issue_access_token(**args)

    def get(self, token=None, header=None):
        h = {"Authorization": header} if header else (
            {"Authorization": f"Bearer {token}"} if token else {})
        return self.client.post("/mcp", headers=h, json={})


@pytest.fixture
def env():
    return Env()


def assert_rejected(env, resp, reason, before):
    assert resp.status_code == 401
    assert resp.headers["www-authenticate"] == CHALLENGE
    assert resp.json()["error"]["code"] == "AUTH_REQUIRED"
    assert env.calls == []
    assert _failures(reason) == before + 1


def test_valid_token_builds_tenant_context(env):
    resp = env.get(env.token())
    assert resp.status_code == 200
    ctx = env.calls[0]
    assert (ctx.user_id, ctx.organization_id, ctx.grant_id) == (7, 3, "5")
    assert ctx.scopes == frozenset({"haccp.records.read"})
    assert ctx.establishment_ids() == frozenset({11, 12})  # other tenant's 99 excluded
    assert ctx.role_for(11) is Role.MANAGER


@pytest.mark.parametrize("header", [None, "Basic abc", "Bearer ", "Bearer static-api-token"])
def test_missing_or_static_token_rejected(env, header):
    reason = "missing_token" if header in (None, "Basic abc", "Bearer ") else "invalid_token"
    before = _failures(reason)
    assert_rejected(env, env.get(header=header), reason, before)


def test_expired_token_rejected(env):
    before = _failures("expired_token")
    assert_rejected(env, env.get(env.token(now=NOW - 10_000)), "expired_token", before)


def test_wrong_audience_and_issuer_rejected(env):
    other = TokenService(env.keys, BASE, "https://other.example.com/mcp", 900)
    before = _failures("wrong_audience")
    tok = other.issue_access_token(user_id=7, organization_id=3, scopes=["a"], grant_id="5", now=NOW)
    assert_rejected(env, env.get(tok), "wrong_audience", before)
    other = TokenService(env.keys, "https://evil.example.com", BASE + "/mcp", 900)
    tok = other.issue_access_token(user_id=7, organization_id=3, scopes=["a"], grant_id="5", now=NOW)
    before = _failures("invalid_token")
    assert_rejected(env, env.get(tok), "invalid_token", before)


def test_foreign_signature_rejected(env):
    foreign = TokenService(KeySet.from_pem(generate_private_key_pem()), BASE, BASE + "/mcp", 900)
    tok = foreign.issue_access_token(user_id=7, organization_id=3, scopes=["a"], grant_id="5", now=NOW)
    before = _failures("invalid_token")
    assert_rejected(env, env.get(tok), "invalid_token", before)


def test_hs256_token_rejected(env):
    tok = jwt.encode({"iss": BASE, "aud": BASE + "/mcp", "sub": "7", "org": 3, "scope": "a",
                      "sid": "5", "jti": "x", "iat": int(NOW), "exp": int(NOW) + 600},
                     "secret" * 8, algorithm="HS256")
    before = _failures("invalid_token")
    assert_rejected(env, env.get(tok), "invalid_token", before)


def test_revoked_grant_rejected_on_next_request(env):
    tok = env.token()
    assert env.get(tok).status_code == 200
    with env.engine.begin() as c:
        c.execute(sa.text("UPDATE oauth_grants SET revoked_at = '2026-01-01' WHERE id = 5"))
    env.calls.clear()
    before = _failures("revoked_token")
    assert_rejected(env, env.get(tok), "revoked_token", before)


def test_inactive_user_rejected(env):
    with env.engine.begin() as c:
        c.execute(sa.text("UPDATE users SET is_active = 0 WHERE id = 7"))
    before = _failures("revoked_token")
    assert_rejected(env, env.get(env.token()), "revoked_token", before)


def test_unknown_grant_or_mismatched_org_rejected(env):
    before = _failures("revoked_token")
    assert_rejected(env, env.get(env.token(grant_id="404")), "revoked_token", before)
    before = _failures("revoked_token")
    assert_rejected(env, env.get(env.token(organization_id=4)), "revoked_token", before)


def test_rate_limit_returns_429_with_retry_after():
    env = Env(limit=2)
    tok = env.token()
    assert env.get(tok).status_code == 200
    assert env.get(tok).status_code == 200
    before = _failures("rate_limited")
    resp = env.get(tok)
    assert resp.status_code == 429
    assert 1 <= int(resp.headers["retry-after"]) <= 60
    assert len(env.calls) == 2
    assert _failures("rate_limited") == before + 1


def test_database_failure_fails_closed_with_503(env):
    with env.engine.begin() as c:
        c.execute(sa.text("DROP TABLE rate_limits"))
    resp = env.get(env.token())
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "DATABASE_UNAVAILABLE"
    assert env.calls == []


def test_unprotected_path_and_preflight_pass_through(env):
    assert env.client.get("/health").status_code == 200
    assert env.client.options("/mcp").status_code == 200
    assert env.calls == [None]  # reached the app without a context


def test_challenge_header_strips_trailing_slash():
    assert www_authenticate(BASE + "/") == CHALLENGE


def test_user_without_membership_gets_default_role_from_account_role():
    env = Env()
    memberships, ests = SqlAuthStore(env.engine).load_access(3, 8)
    assert [(m.role.value, m.establishment_id) for m in memberships] == [("operator", None)]
    assert ests == frozenset({11, 12})


def test_revoked_memberships_do_not_fall_back_to_default():
    env = Env()
    memberships, _ = SqlAuthStore(env.engine).load_access(3, 9)
    assert memberships == ()
