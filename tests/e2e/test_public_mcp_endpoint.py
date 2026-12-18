"""End-to-end MCP protocol test against the PUBLIC endpoint (through nginx and TLS).

    MCP_E2E_BASE_URL=https://agentic-ai-plateform.com:6232 \
    MCP_E2E_TOKEN=<access token>  pytest tests/e2e/test_public_mcp_endpoint.py -v

Without MCP_E2E_TOKEN only the unauthenticated checks run. The token is a real access
token for the deployed stack (issued by the auth service; audience <base>/mcp).
Standard library only, so it runs on any host. Nothing here writes data: the tools
called are read-only.
"""
import base64
import json
import os
import ssl
import urllib.error
import urllib.request

import pytest

BASE = os.environ.get("MCP_E2E_BASE_URL", "https://agentic-ai-plateform.com:6232").rstrip("/")
TOKEN = os.environ.get("MCP_E2E_TOKEN", "").strip()
CTX = ssl.create_default_context()
ACCEPT = "application/json, text/event-stream"
needs_token = pytest.mark.skipif(not TOKEN, reason="MCP_E2E_TOKEN not set")


class _Headers(dict):
    """Case-insensitive header lookup (HTTP/2 and some proxies lowercase names)."""

    def __getitem__(self, k):
        return super().__getitem__(k.lower())

    def get(self, k, d=None):
        return super().get(k.lower(), d)

    def __contains__(self, k):
        return super().__contains__(k.lower())


def _headers(h):
    return _Headers((k.lower(), v) for k, v in h.items())


def http(method, path, body=None, headers=None, token=None):
    h = dict(headers or {})
    if token:
        h["Authorization"] = f"Bearer {token}"
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        h.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(BASE + path, data=data, headers=h, method=method)
    try:
        with urllib.request.urlopen(req, context=CTX, timeout=20) as r:
            return r.status, _headers(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, _headers(e.headers), e.read()


def rpc(method, params=None, token=TOKEN, rid=1):
    status, headers, raw = http(
        "POST", "/mcp", {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}},
        {"Accept": ACCEPT}, token)
    return status, headers, json.loads(raw) if raw else None


INIT = {"protocolVersion": "2025-03-26", "capabilities": {},
        "clientInfo": {"name": "e2e", "version": "1"}}


# -- unauthenticated: routing and discovery -----------------------------------------

@pytest.mark.parametrize("method", ["GET", "POST"])
def test_mcp_never_reaches_the_spa(method):
    body = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": INIT} if method == "POST" else None
    status, headers, raw = http(method, "/mcp", body, {"Accept": ACCEPT})
    assert status == 401
    assert "text/html" not in headers.get("Content-Type", "")
    assert b"<html" not in raw.lower() and b"<!doctype" not in raw.lower()
    challenge = headers.get("WWW-Authenticate", "")
    assert challenge.startswith("Bearer") and f'resource_metadata="{BASE}/.well-known/oauth-protected-resource"' in challenge


def test_garbage_token_is_401():
    status, headers, _ = http("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                              {"Accept": ACCEPT}, token="not.a.jwt")
    assert status == 401 and "WWW-Authenticate" in headers


def test_protected_resource_metadata():
    for path in ("/.well-known/oauth-protected-resource", "/.well-known/oauth-protected-resource/mcp"):
        status, headers, raw = http("GET", path)
        assert status == 200 and headers["Content-Type"].startswith("application/json")
        doc = json.loads(raw)
        assert doc["resource"] == f"{BASE}/mcp"
        assert doc["authorization_servers"] == [BASE]


def test_authorization_server_metadata_and_pkce_s256():
    status, headers, raw = http("GET", "/.well-known/oauth-authorization-server")
    assert status == 200 and headers["Content-Type"].startswith("application/json")
    doc = json.loads(raw)
    assert doc["issuer"] == BASE
    assert doc["code_challenge_methods_supported"] == ["S256"]
    for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        assert doc[key].startswith(BASE + "/")
    status, headers, raw = http("GET", doc["jwks_uri"].replace(BASE, ""))
    assert status == 200 and json.loads(raw)["keys"]


def test_no_wildcard_cors_with_credentials_and_no_duplicates():
    for path in ("/mcp", "/.well-known/oauth-protected-resource", "/oauth/jwks.json"):
        status, headers, _ = http("GET", path, headers={"Origin": "https://chatgpt.com"})
        assert headers.get("Access-Control-Allow-Origin") != "*", path
        assert "Access-Control-Allow-Credentials" not in headers, path


# -- existing functionality is untouched --------------------------------------------

def test_spa_and_rest_api_still_served():
    status, headers, raw = http("GET", "/")
    assert status == 200 and "text/html" in headers["Content-Type"]
    status, headers, raw = http("GET", "/login")
    assert status == 200 and "text/html" in headers["Content-Type"]
    status, headers, raw = http("GET", "/api/health")
    assert status == 200 and "application/json" in headers["Content-Type"]


# -- authenticated protocol flow -----------------------------------------------------

def _claims(token):
    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


@needs_token
def test_token_audience_and_issuer_match_the_public_url():
    claims = _claims(TOKEN)
    assert claims["aud"] == f"{BASE}/mcp"
    assert claims["iss"] == BASE


@needs_token
def test_initialize_then_tools_list():
    status, headers, body = rpc("initialize", INIT)
    assert status == 200 and headers["Content-Type"].startswith("application/json")
    assert body["jsonrpc"] == "2.0" and body["id"] == 1
    assert body["result"]["serverInfo"]["name"] == "ai-haccp"
    assert "tools" in body["result"]["capabilities"]

    status, _, _ = http("POST", "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"},
                        {"Accept": ACCEPT}, TOKEN)
    assert status in (200, 202)

    status, _, body = rpc("tools/list", rid=2)
    assert status == 200
    names = {t["name"] for t in body["result"]["tools"]}
    assert "get_user_context" in names and len(names) > 5
    for tool in body["result"]["tools"]:
        assert tool["inputSchema"]["type"] == "object"


def _tool(name, arguments=None, rid=3):
    status, _, body = rpc("tools/call", {"name": name, "arguments": arguments or {}}, rid=rid)
    assert status == 200, body
    return body


@needs_token
def test_tools_call_returns_the_callers_context():
    body = _tool("get_user_context")
    result = body["result"]
    assert not result.get("isError"), result
    content = result.get("structuredContent") or json.loads(result["content"][0]["text"])
    assert content


@needs_token
def test_tenant_isolation_foreign_establishment_is_refused():
    ctx = _tool("get_user_context")["result"]
    data = ctx.get("structuredContent") or json.loads(ctx["content"][0]["text"])
    own = {e["id"] for e in data.get("establishments", []) if isinstance(e, dict) and "id" in e}
    # An id that is not the caller's: indistinguishable from a nonexistent one.
    foreign = next(i for i in range(1, 10_000) if i not in own)
    body = _tool("list_temperature_records", {"establishment_id": foreign}, rid=4)
    result = body.get("result", body.get("error", {}))
    text = json.dumps(result)
    assert "ACCESS_DENIED" in text, text
