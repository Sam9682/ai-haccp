"""Transport application of the remote MCP server (task 7.8). SQLite and fakes, no PostgreSQL."""
import dataclasses
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.pool import StaticPool

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))

pytest.importorskip("starlette")
pytest.importorskip("mcp")
from starlette.testclient import TestClient  # noqa: E402

from oauth.keys import KeySet, generate_private_key_pem  # noqa: E402
from oauth.settings import SUPPORTED_SCOPES, SettingsError  # noqa: E402
from oauth.store import metadata as oauth_metadata  # noqa: E402
from oauth.tokens import TokenService  # noqa: E402
from remote_mcp import app as app_module  # noqa: E402
from remote_mcp.app import CorsConfigError, create_app, parse_cors_origins  # noqa: E402
from remote_mcp.auth import Authenticator, SqlAuthStore  # noqa: E402
from remote_mcp.dispatch import Dispatcher  # noqa: E402
from remote_mcp.registry import TOOL_REGISTRY  # noqa: E402
from services.uow import StartupGuardError  # noqa: E402

BASE = "https://haccp.example.com"
ORIGIN = "https://chat.example.com"
NOW = float(int(time.time()))
HEAD = "0006_roles_grants_rls"
ALL_SCOPES = list(SUPPORTED_SCOPES)


class FakeUow:
    pass


@contextmanager
def fake_uow(ctx, *, read_only=False, engine=None, **_):
    yield FakeUow()


def make_dispatcher(seen=None):
    def profile(uow, ctx, args, est):
        if seen is not None:
            seen.append(ctx.user_id)
        return {"user_id": ctx.user_id, "establishments": []}

    registry = {
        n: dataclasses.replace(s, handler=profile if n == "get_user_context" else None)
        for n, s in TOOL_REGISTRY.items()
    }
    return Dispatcher(registry, unit_of_work=fake_uow, usage_logger=lambda *a: None)


class Env:
    def __init__(self, cors=ORIGIN, guard=None, head=HEAD, ready_engine=None):
        self.engine = sa.create_engine(
            "sqlite://", poolclass=StaticPool, connect_args={"check_same_thread": False})
        oauth_metadata.create_all(self.engine)
        with self.engine.begin() as c:
            for ddl in (
                "CREATE TABLE users (id INTEGER, organization_id INTEGER, is_active BOOLEAN)",
                "CREATE TABLE establishments (id INTEGER, organization_id INTEGER)",
                "CREATE TABLE memberships (organization_id INTEGER, user_id INTEGER, "
                "establishment_id INTEGER, role TEXT, can_export BOOLEAN, active BOOLEAN)",
                "CREATE TABLE rate_limits (user_id INTEGER NOT NULL, window_start TEXT NOT NULL, "
                "count INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (user_id, window_start))",
                "CREATE TABLE alembic_version (version_num TEXT)",
                f"INSERT INTO alembic_version VALUES ('{HEAD}')",
                "INSERT INTO users VALUES (7, 3, 1)",
                "INSERT INTO establishments VALUES (11, 3)",
                "INSERT INTO memberships VALUES (3, 7, NULL, 'manager', 1, 1)",
                "INSERT INTO oauth_grants (id, organization_id, user_id, client_id, scopes) "
                "VALUES (5, 3, 7, 'c1', 'x')",
            ):
                c.execute(sa.text(ddl))
        self.tokens = TokenService(KeySet.from_pem(generate_private_key_pem()), BASE, BASE + "/mcp", 900)
        self.guard_calls = []
        self.seen = []
        env = {"PUBLIC_BASE_URL": BASE, "CORS_ALLOWED_ORIGINS": cors, "METRICS_TOKEN": "mt"}
        self.app = create_app(
            env, engine=self.engine, tokens=self.tokens,
            authenticator=Authenticator(self.tokens, SqlAuthStore(self.engine),
                                        rate_limit=1000, clock=lambda: NOW),
            dispatcher=make_dispatcher(self.seen),
            expected_head=lambda: head,
            role_guard=guard or (lambda e: self.guard_calls.append(e)),
        )

    def token(self, scopes=ALL_SCOPES, **kw):
        args = dict(user_id=7, organization_id=3, scopes=scopes, grant_id="5", now=NOW)
        args.update(kw)
        return self.tokens.issue_access_token(**args)

    def rpc(self, client, method, params=None, token="default", id_=1):
        tok = self.token() if token == "default" else token
        headers = {"Accept": "application/json, text/event-stream"}
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        return client.post("/mcp", headers=headers,
                           json={"jsonrpc": "2.0", "id": id_, "method": method, "params": params or {}})


@pytest.fixture
def env():
    return Env()


@pytest.fixture
def client(env):
    with TestClient(env.app) as c:  # runs the lifespan that starts the SDK manager
        yield c


INIT = {"protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "t", "version": "1"}}


def test_initialize_is_stateless_json(env, client):
    r = env.rpc(client, "initialize", INIT)
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("application/json")
    assert "mcp-session-id" not in r.headers
    assert r.json()["result"]["serverInfo"]["name"] == "ai-haccp"
    assert r.json()["result"]["serverInfo"]["version"] == app_module.SERVER_VERSION


def test_tools_list_is_filtered_by_scope(env, client):
    full = env.rpc(client, "tools/list").json()["result"]["tools"]
    assert {t["name"] for t in full} == set(TOOL_REGISTRY)
    assert all("readOnlyHint" in t["annotations"] for t in full)
    narrow = env.rpc(client, "tools/list", token=env.token(["haccp.profile.read"])).json()["result"]["tools"]
    assert {t["name"] for t in narrow} == {n for n, s in TOOL_REGISTRY.items()
                                           if s.scope == "haccp.profile.read"}


def test_tools_call_goes_through_dispatch_without_prior_initialize(env, client):
    r = env.rpc(client, "tools/call", {"name": "get_user_context", "arguments": {}})
    result = r.json()["result"]
    assert result["isError"] is False
    assert result["structuredContent"]["user_id"] == 7
    assert env.seen == [7]


def test_invalid_arguments_are_jsonrpc_error_with_field_list(env, client):
    r = env.rpc(client, "tools/call", {"name": "get_user_context", "arguments": {"organization_id": 9}})
    err = r.json()["error"]
    assert err["code"] == -32602
    assert {"path": "organization_id", "problem": "UNKNOWN_FIELD"} in err["data"]["fields"]


def test_unknown_tool_is_jsonrpc_error(env, client):
    r = env.rpc(client, "tools/call", {"name": "delete_record", "arguments": {}})
    assert r.json()["error"]["code"] == -32602


def test_missing_or_bad_token_gets_401_with_challenge_before_the_sdk(env, client):
    for tok in (None, "garbage"):
        r = env.rpc(client, "tools/list", token=tok)
        assert r.status_code == 401
        assert r.headers["www-authenticate"] == (
            f'Bearer resource_metadata="{BASE}/.well-known/oauth-protected-resource"')
        assert r.json()["error"]["code"] == "AUTH_REQUIRED"


def test_get_and_delete_on_mcp_answer_405_and_keep_no_stream(env, client):
    h = {"Authorization": f"Bearer {env.token()}"}
    for method in ("get", "delete"):
        r = getattr(client, method)("/mcp", headers=h)
        assert r.status_code == 405 and "POST" in r.headers["allow"]


def test_protected_resource_metadata(client):
    r = client.get("/.well-known/oauth-protected-resource")
    assert r.status_code == 200
    body = r.json()
    assert body["resource"] == BASE + "/mcp"
    assert body["authorization_servers"] == [BASE]
    assert body["scopes_supported"] == ALL_SCOPES


def test_health_needs_no_auth_or_database(client):
    r = client.get("/health")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_ready_ok_when_database_at_head(client):
    assert client.get("/ready").status_code == 200


def test_ready_503_when_not_at_head():
    with TestClient(Env(head="0007_next").app) as c:
        r = c.get("/ready")
    assert r.status_code == 503 and r.json()["reason"] == "migration_not_at_head"


def test_ready_503_when_database_unreachable(env, client):
    with env.engine.begin() as c:
        c.execute(sa.text("DROP TABLE alembic_version"))
    r = client.get("/ready")
    assert r.status_code == 503 and r.json()["reason"] == "database_unavailable"
    assert "alembic_version" not in r.text


def test_metrics_requires_bearer_token(client):
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
    r = client.get("/metrics", headers={"Authorization": "Bearer mt"})
    assert r.status_code == 200 and "haccp_mcp_requests_total" in r.text


def test_cors_allows_only_configured_origins(env, client):
    ok = client.options("/mcp", headers={"Origin": ORIGIN, "Access-Control-Request-Method": "POST"})
    assert ok.headers.get("access-control-allow-origin") == ORIGIN
    bad = client.options("/mcp", headers={"Origin": "https://evil.example",
                                          "Access-Control-Request-Method": "POST"})
    assert "access-control-allow-origin" not in bad.headers
    denied = client.post("/mcp", headers={"Origin": ORIGIN}, json={})
    assert denied.status_code == 401
    assert denied.headers.get("access-control-allow-origin") == ORIGIN


def test_empty_cors_setting_allows_no_origin():
    with TestClient(Env(cors="").app) as c:
        r = c.get("/health", headers={"Origin": ORIGIN})
    assert "access-control-allow-origin" not in r.headers


@pytest.mark.parametrize("raw", ["*", "https://*.example.com", "chat.example.com", "https://a.example/x"])
def test_cors_wildcard_or_malformed_origin_is_refused(raw):
    with pytest.raises(CorsConfigError):
        parse_cors_origins(raw)
    assert parse_cors_origins(" https://a.example.com/ , http://localhost:3000") == [
        "https://a.example.com", "http://localhost:3000"]


def test_startup_role_guard_runs_and_failure_stops_the_app():
    e = Env()
    assert e.guard_calls == [e.engine]

    def unsafe(_engine):
        raise StartupGuardError("role 'x' has BYPASSRLS")

    with pytest.raises(StartupGuardError):
        Env(guard=unsafe)


def test_invalid_public_base_url_is_refused():
    with pytest.raises(SettingsError):
        create_app({"PUBLIC_BASE_URL": "ftp://x"}, engine=object(), role_guard=lambda e: None)


# ---- /exports/{token}

class DownloadFakes:
    def __init__(self, monkeypatch):
        self.tokens = {"good": {"content": b"a;b\r\n", "media_type": "text/csv"}}
        self.users = []
        monkeypatch.setattr(app_module._uow, "unit_of_work", self._uow)
        monkeypatch.setattr(app_module._exports, "consume_download", self._consume)

    @contextmanager
    def _uow(self, ctx, **_):
        self.users.append(ctx.user_id)
        yield type("U", (), {"commit": lambda s: None})()

    def _consume(self, uow, token):
        return self.tokens.pop(token, None)  # single use


def test_export_download_is_single_use(env, client, monkeypatch):
    fakes = DownloadFakes(monkeypatch)
    h = {"Authorization": f"Bearer {env.token()}"}
    first = client.get("/exports/good", headers=h)
    assert first.status_code == 200 and first.content == b"a;b\r\n"
    assert first.headers["content-type"].startswith("text/csv")
    assert first.headers["cache-control"] == "no-store"
    assert fakes.users == [7]
    assert client.get("/exports/good", headers=h).status_code == 404


def test_export_download_needs_authentication_and_export_scope(env, client, monkeypatch):
    DownloadFakes(monkeypatch)
    assert client.get("/exports/good").status_code == 401
    h = {"Authorization": f"Bearer {env.token(['haccp.records.read'])}"}
    assert client.get("/exports/good", headers=h).status_code == 403


def test_export_download_refused_when_user_deactivated(env, client, monkeypatch):
    fakes = DownloadFakes(monkeypatch)
    with env.engine.begin() as c:
        c.execute(sa.text("UPDATE users SET is_active = 0"))
    r = client.get("/exports/good", headers={"Authorization": f"Bearer {env.token()}"})
    assert r.status_code == 401
    assert "good" in fakes.tokens  # the file was not consumed


def test_no_other_llm_client_is_imported():
    src = Path(app_module.__file__).read_text(encoding="utf-8").lower()
    for name in ("openai", "anthropic", "ollama", "requests", "httpx"):
        assert f"import {name}" not in src and f"from {name}" not in src
