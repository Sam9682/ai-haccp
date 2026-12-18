"""OAuth discovery behind the centralized HTTPS reverse proxy (P0).

Public identifiers (production values):
  resource   https://agentic-ai-plateform.com/admin/ai-haccp/mcp
  metadata   https://agentic-ai-plateform.com/.well-known/oauth-protected-resource/admin/ai-haccp/mcp
  issuer     https://agentic-ai-plateform.com   (metadata at /.well-known/oauth-authorization-server)

The tests run the real MCP and OAuth ASGI apps with that configuration, plus static checks of the
nginx template that routes discovery to them. SQLite and fakes, no PostgreSQL, no network.
"""
import re
import sys
import time
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.pool import StaticPool

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src" / "backend"))
sys.path.insert(0, str(ROOT / "tests"))

pytest.importorskip("starlette")
pytest.importorskip("mcp")
pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from oauth import pkce  # noqa: E402
from oauth.clients import seed_preregistered_clients  # noqa: E402
from oauth.keys import KeySet, generate_private_key_pem  # noqa: E402
from oauth.routes import build_router  # noqa: E402
from oauth.service import OAuthService  # noqa: E402
from oauth.settings import OAuthSettings, PublicUrls, SettingsError  # noqa: E402
from oauth.store import metadata as oauth_metadata  # noqa: E402
from oauth.tokens import TokenService  # noqa: E402
from remote_mcp.app import create_app as create_mcp_app  # noqa: E402
from remote_mcp.auth import Authenticator, SqlAuthStore  # noqa: E402
from test_mcp_app import HEAD, INIT, make_dispatcher  # noqa: E402

ORIGIN = "https://agentic-ai-plateform.com"
RESOURCE = ORIGIN + "/admin/ai-haccp/mcp"
PRM_URL = ORIGIN + "/.well-known/oauth-protected-resource/admin/ai-haccp/mcp"
PRM_PATH = "/.well-known/oauth-protected-resource/admin/ai-haccp/mcp"
AS_PATH = "/.well-known/oauth-authorization-server"
PUBLIC_ENV = {
    "PUBLIC_BASE_URL": ORIGIN + "/admin/ai-haccp",
    "OAUTH_ISSUER": ORIGIN,
    "MCP_PUBLIC_RESOURCE_URL": RESOURCE,
    "MCP_RESOURCE_METADATA_URL": PRM_URL,
    "OAUTH_TOKEN_AUDIENCE": RESOURCE,
    "OAUTH_DCR_ENABLED": "true",
    "METRICS_TOKEN": "mt",
}
CHALLENGE = f'Bearer resource_metadata="{PRM_URL}"'
REDIRECT = "https://chatgpt.com/connector_platform_oauth_redirect"
NOW = float(int(time.time()))


# ---- configuration ---------------------------------------------------------

def test_defaults_derive_from_public_base_url_and_keep_legacy_values():
    u = PublicUrls.from_env({"PUBLIC_BASE_URL": "https://h.example.com/"})
    assert u.issuer == "https://h.example.com"
    assert u.resource == u.audience == "https://h.example.com/mcp"
    assert u.resource_metadata_url == "https://h.example.com/.well-known/oauth-protected-resource"


def test_explicit_values_follow_rfc9728_form():
    u = PublicUrls.from_env({"PUBLIC_BASE_URL": ORIGIN + "/admin/ai-haccp",
                             "OAUTH_ISSUER": ORIGIN, "MCP_PUBLIC_RESOURCE_URL": RESOURCE})
    assert u.issuer == ORIGIN and u.resource == u.audience == RESOURCE
    assert u.resource_metadata_url == PRM_URL
    assert PRM_PATH in u.metadata_paths


@pytest.mark.parametrize("name", ["PUBLIC_BASE_URL", "OAUTH_ISSUER", "MCP_PUBLIC_RESOURCE_URL",
                                  "MCP_RESOURCE_METADATA_URL", "OAUTH_TOKEN_AUDIENCE"])
def test_legacy_port_6232_is_refused_in_every_advertised_url(name):
    env = dict(PUBLIC_ENV, **{name: "https://agentic-ai-plateform.com:6232/x"})
    with pytest.raises(SettingsError, match="443"):
        PublicUrls.from_env(env)


def test_audience_must_equal_resource_identifier():
    with pytest.raises(SettingsError):
        PublicUrls.from_env(dict(PUBLIC_ENV, OAUTH_TOKEN_AUDIENCE=ORIGIN + "/other"))


def test_token_service_and_oauth_settings_use_the_public_values():
    env = dict(PUBLIC_ENV, OAUTH_SIGNING_KEYS="")
    urls = PublicUrls.from_env(env)
    settings = OAuthSettings.from_env(env)
    assert settings.issuer == ORIGIN and urls.audience == RESOURCE
    # endpoints stay under the platform prefix, which the proxy routes on port 443
    assert settings.url("/oauth/token") == ORIGIN + "/admin/ai-haccp/oauth/token"


# ---- the two applications behind the proxy --------------------------------

class Deployment:
    def __init__(self):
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
                "CREATE TABLE auth_attempts (subject_type TEXT, subject TEXT, "
                "window_start TIMESTAMP, count INTEGER DEFAULT 0, "
                "PRIMARY KEY (subject_type, subject, window_start))",
                "INSERT INTO users VALUES (7, 3, 1)",
                "INSERT INTO establishments VALUES (11, 3)",
                "INSERT INTO memberships VALUES (3, 7, NULL, 'manager', 1, 1)",
            ):
                c.execute(sa.text(ddl))
        keys = KeySet.from_pem(generate_private_key_pem())
        urls = PublicUrls.from_env(PUBLIC_ENV)
        self.tokens = TokenService(keys, urls.issuer, urls.audience, 900)
        self.service = OAuthService(self.engine, OAuthSettings.from_env(PUBLIC_ENV), self.tokens)
        seed_preregistered_clients(self.engine, [])
        oauth = FastAPI()
        oauth.include_router(build_router(self.service))
        self.oauth = TestClient(oauth)
        self.mcp_app = create_mcp_app(
            PUBLIC_ENV, engine=self.engine, tokens=self.tokens,
            authenticator=Authenticator(self.tokens, SqlAuthStore(self.engine),
                                        rate_limit=1000, clock=lambda: NOW),
            dispatcher=make_dispatcher(), expected_head=lambda: HEAD,
            role_guard=lambda e: None)


@pytest.fixture(scope="module")
def dep():
    d = Deployment()
    with TestClient(d.mcp_app) as mcp:
        d.mcp = mcp
        yield d


MCP_HEADERS = {"Accept": "application/json, text/event-stream"}
RPC = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INIT}


def test_unauthenticated_initialize_returns_401_with_public_metadata_url(dep):
    r = dep.mcp.post("/mcp", headers=MCP_HEADERS, json=RPC)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == CHALLENGE
    assert "6232" not in r.headers["www-authenticate"]


def test_protected_resource_metadata_is_valid_json_with_exact_public_resource(dep):
    for path in (PRM_PATH, "/.well-known/oauth-protected-resource"):
        r = dep.mcp.get(path)
        assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
        body = r.json()
        assert body["resource"] == RESOURCE
        assert body["authorization_servers"] == [ORIGIN]
        assert "header" in body["bearer_methods_supported"]


def test_authorization_server_metadata_is_valid_json_and_public(dep):
    r = dep.oauth.get(AS_PATH)
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    doc = r.json()
    assert doc["issuer"] == ORIGIN
    assert doc["code_challenge_methods_supported"] == ["S256"]
    assert doc["registration_endpoint"].endswith("/oauth/register")
    for key, value in doc.items():
        if key.endswith(("_endpoint", "_uri")) or key == "issuer":
            assert value.startswith("https://") and ":6232" not in value, key
            assert re.match(r"^https://[^/:]+(/|$)", value), f"{key} must use port 443: {value}"


def test_no_advertised_document_mentions_port_6232(dep):
    blob = "".join((dep.mcp.get(PRM_PATH).text, dep.oauth.get(AS_PATH).text,
                    dep.mcp.post("/mcp", headers=MCP_HEADERS, json=RPC).headers["www-authenticate"]))
    assert "6232" not in blob


def test_dynamic_client_registration_returns_201(dep):
    r = dep.oauth.post("/oauth/register", json={
        "client_name": "ChatGPT", "redirect_uris": [REDIRECT],
        "token_endpoint_auth_method": "none", "grant_types": ["authorization_code"],
        "response_types": ["code"], "scope": "haccp.profile.read"})
    assert r.status_code == 201, r.text


def test_pkce_s256_code_flow_issues_token_for_the_public_resource(dep):
    dep.test_dynamic_client = dep.oauth.post("/oauth/register", json={
        "client_name": "ChatGPT", "redirect_uris": [REDIRECT],
        "token_endpoint_auth_method": "none", "scope": "haccp.profile.read"}).json()
    client_id = dep.test_dynamic_client["client_id"]
    verifier = "v" * 64
    params = {"client_id": client_id, "redirect_uri": REDIRECT, "response_type": "code",
              "scope": "haccp.profile.read", "state": "s", "resource": RESOURCE,
              "code_challenge": pkce.s256_challenge(verifier), "code_challenge_method": "S256"}
    request = dep.service.validate_authorization_request(params)  # the resource param is accepted
    assert request.resource == RESOURCE
    code = dep.service.issue_authorization_code(request, user_id=7, organization_id=3)
    with dep.engine.begin() as c:  # the grant created by the consent step
        grant_id = c.execute(sa.text("SELECT max(id) FROM oauth_grants")).scalar()
    r = dep.oauth.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": code, "client_id": client_id,
        "redirect_uri": REDIRECT, "code_verifier": verifier, "resource": RESOURCE})
    assert r.status_code == 200, r.text
    dep.access_token = r.json()["access_token"]
    claims = dep.tokens.verify_access_token(dep.access_token)
    assert claims.iss == ORIGIN and claims.aud == RESOURCE and claims.grant_id == str(grant_id)


def test_oauth_resource_parameter_for_another_audience_is_rejected(dep):
    from oauth.service import AuthorizationRedirectError
    client_id = dep.test_dynamic_client["client_id"]
    with pytest.raises(AuthorizationRedirectError) as exc:
        dep.service.validate_authorization_request({
            "client_id": client_id, "redirect_uri": REDIRECT, "response_type": "code",
            "code_challenge": pkce.s256_challenge("v" * 64), "code_challenge_method": "S256",
            "resource": "https://agentic-ai-plateform.com:6232/mcp"})
    assert exc.value.error == "invalid_target"


def test_authenticated_initialize_and_tools_list_succeed(dep):
    headers = dict(MCP_HEADERS, Authorization=f"Bearer {dep.access_token}")
    init = dep.mcp.post("/mcp", headers=headers, json=RPC)
    assert init.status_code == 200 and init.json()["result"]["serverInfo"]["name"] == "ai-haccp"
    tools = dep.mcp.post("/mcp", headers=headers,
                         json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert tools.status_code == 200 and tools.json()["result"]["tools"]


def test_token_with_legacy_audience_is_rejected_by_the_mcp_server(dep):
    legacy = TokenService(dep.tokens._keys, ORIGIN + "/admin/ai-haccp",
                          ORIGIN + "/admin/ai-haccp/mcp:6232", 900)
    token = legacy.issue_access_token(user_id=7, organization_id=3, scopes=["haccp.profile.read"],
                                      grant_id="1", now=NOW)
    r = dep.mcp.post("/mcp", headers=dict(MCP_HEADERS, Authorization=f"Bearer {token}"), json=RPC)
    assert r.status_code == 401 and r.headers["www-authenticate"] == CHALLENGE


def test_forged_forwarded_headers_do_not_change_advertised_urls(dep):
    spoof = {"X-Forwarded-Host": "evil.example", "X-Forwarded-Proto": "http",
             "X-Forwarded-Port": "6232", "Host": "evil.example:6232"}
    assert dep.mcp.get(PRM_PATH, headers=spoof).json()["resource"] == RESOURCE
    assert dep.mcp.post("/mcp", headers={**MCP_HEADERS, **spoof}, json=RPC
                        ).headers["www-authenticate"] == CHALLENGE
    assert dep.oauth.get(AS_PATH, headers=spoof).json()["issuer"] == ORIGIN


def test_mismatched_injected_tokens_are_refused_at_startup():
    wrong = TokenService(KeySet.from_pem(generate_private_key_pem()), ORIGIN, ORIGIN + "/mcp", 900)
    with pytest.raises(SettingsError):
        create_mcp_app(PUBLIC_ENV, engine=object(), tokens=wrong, role_guard=lambda e: None)


# ---- reverse proxy configuration (conf/nginx.conf.template) ---------------

NGINX = (ROOT / "conf" / "nginx.conf.template").read_text()


def _location(pattern: str) -> str:
    m = re.search(r"location\s+" + re.escape(pattern) + r"\s*\{(.*?)\n        \}", NGINX, re.S)
    assert m, f"location {pattern} missing"
    return m.group(1)


def test_nginx_routes_discovery_to_backends_not_to_the_spa():
    assert "proxy_pass http://mcp_backend" in _location("^~ /.well-known/oauth-protected-resource")
    assert "proxy_pass http://auth_backend" in _location("^~ /.well-known/oauth-authorization-server")
    assert "proxy_pass http://auth_backend" in _location("^~ /.well-known/")
    for pattern in ("^~ /.well-known/oauth-protected-resource",
                    "^~ /.well-known/oauth-authorization-server"):
        body = _location(pattern)
        assert "auth_request" not in body and "frontend" not in body and "return 30" not in body


def test_nginx_preserves_authorization_and_challenge_on_mcp():
    body = _location("~ ^/mcp/?$")
    assert "proxy_set_header Authorization $http_authorization" in body
    assert "proxy_pass_header WWW-Authenticate" in body
    assert "proxy_hide_header" not in body and "proxy_intercept_errors" not in NGINX


def test_nginx_trusts_forwarded_headers_only_from_private_proxy_ranges():
    sources = re.findall(r"set_real_ip_from\s+(\S+);", NGINX)
    assert sources and "0.0.0.0/0" not in sources
    assert all(s.startswith(("127.", "10.", "172.16.", "192.168.")) for s in sources)
    assert "real_ip_recursive on" in NGINX


def test_internal_service_ports_are_unchanged():
    assert "server mcp-server:8001" in NGINX and "server auth:8002" in NGINX


def test_no_tracked_runtime_file_advertises_port_6232():
    """Only prose documenting the incident and the e2e default may mention the legacy port."""
    offenders = []
    for path in list((ROOT / "src").rglob("*.py")) + [ROOT / "conf" / "nginx.conf.template",
                                                       ROOT / ".env.example"]:
        if "6232" in path.read_text(errors="ignore"):
            offenders.append(str(path.relative_to(ROOT)))
    assert not offenders, offenders
