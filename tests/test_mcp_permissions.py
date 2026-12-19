"""Per-user MCP permissions set by an administrator (users.mcp_scopes).

Runs on in-memory SQLite, like test_oauth_login. The auth_user_mcp_scopes
function path is PostgreSQL-only and is not covered here.
"""
import hashlib
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
import sqlalchemy as sa

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))

pytest.importorskip("fastapi")

from test_oauth_endpoints import REDIRECT, VERIFIER, Clock, make_service  # noqa: E402
from test_oauth_login import csrf_of, login, make_app, post_pairs, start  # noqa: E402
from oauth.permissions import fetch_allowed_scopes, parse_scopes  # noqa: E402
from oauth.settings import SUPPORTED_SCOPES  # noqa: E402


def sha(pw):
    return hashlib.sha256(pw.encode()).hexdigest()


@pytest.fixture
def svc():
    s = make_service(Clock())
    with s.engine.begin() as conn:
        conn.execute(sa.text(
            "CREATE TABLE users (id INTEGER PRIMARY KEY, email TEXT, password_hash TEXT, name TEXT, "
            "role TEXT, organization_id INTEGER, is_active BOOLEAN, mcp_scopes TEXT)"))
        conn.execute(sa.text(
            "INSERT INTO users VALUES (1,'ann@x.fr',:p,'Ann','manager',7,1,'haccp.records.read'),"
            "(2,'bob@x.fr',:p,'Bob','user',7,1,''),(3,'cy@x.fr',:p,'Cy','user',7,1,NULL)"),
            {"p": sha("pw1")})
    return s


def set_scopes(svc, user_id, value):
    with svc.engine.begin() as conn:
        conn.execute(sa.text("UPDATE users SET mcp_scopes = :v WHERE id = :u"),
                     {"v": value, "u": user_id})


def test_parse_and_fetch(svc):
    assert parse_scopes(None) is None
    assert parse_scopes("") == frozenset()
    assert parse_scopes("haccp.export bogus") == frozenset({"haccp.export"})
    with svc.engine.connect() as conn:
        assert fetch_allowed_scopes(conn, 1) == frozenset({"haccp.records.read"})
        assert fetch_allowed_scopes(conn, 2) == frozenset()
        assert fetch_allowed_scopes(conn, 3) is None
        assert fetch_allowed_scopes(conn, 99) is None


def test_consent_shows_and_grants_only_allowed_scopes(svc):
    client, _ = make_app(svc)
    start(client, scope=" ".join(SUPPORTED_SCOPES))
    login(client)
    page = client.get("/oauth/consent")
    assert 'value="haccp.records.read"' in page.text
    assert 'value="haccp.export"' not in page.text
    # A forged form field for a forbidden scope is ignored.
    r = post_pairs(client, "/oauth/consent", [
        ("csrf", csrf_of(page)), ("decision", "approve"),
        ("scope", "haccp.records.read"), ("scope", "haccp.export")])
    q = parse_qs(urlsplit(r.headers["location"]).query)
    tok = svc.token({"grant_type": "authorization_code", "client_id": "c1", "code": q["code"][0],
                     "code_verifier": VERIFIER, "redirect_uri": REDIRECT})
    assert tok["scope"] == "haccp.records.read"


def test_user_without_permissions_gets_refusal_page(svc):
    client, _ = make_app(svc)
    start(client)
    login(client, user="bob@x.fr")
    page = client.get("/oauth/consent")
    assert page.status_code == 403
    assert "administrateur" in page.text


def test_unrestricted_user_sees_every_scope(svc):
    client, _ = make_app(svc)
    start(client, scope=" ".join(SUPPORTED_SCOPES))
    login(client, user="cy@x.fr")
    page = client.get("/oauth/consent")
    for scope in SUPPORTED_SCOPES:
        assert f'value="{scope}"' in page.text


def test_refresh_drops_scopes_removed_by_admin(svc):
    set_scopes(svc, 3, None)
    client, _ = make_app(svc)
    start(client, scope="haccp.records.read haccp.export")
    login(client, user="cy@x.fr")
    page = client.get("/oauth/consent")
    r = post_pairs(client, "/oauth/consent", [
        ("csrf", csrf_of(page)), ("decision", "approve"),
        ("scope", "haccp.records.read"), ("scope", "haccp.export")])
    q = parse_qs(urlsplit(r.headers["location"]).query)
    tok = svc.token({"grant_type": "authorization_code", "client_id": "c1", "code": q["code"][0],
                     "code_verifier": VERIFIER, "redirect_uri": REDIRECT})
    assert sorted(tok["scope"].split()) == ["haccp.export", "haccp.records.read"]
    set_scopes(svc, 3, "haccp.records.read")
    refreshed = svc.token({"grant_type": "refresh_token", "client_id": "c1",
                           "refresh_token": tok["refresh_token"]})
    assert refreshed["scope"] == "haccp.records.read"


def test_mcp_request_loses_scopes_removed_by_admin():
    from test_mcp_auth import Env
    env = Env()
    with env.engine.begin() as c:
        c.execute(sa.text("ALTER TABLE users ADD COLUMN mcp_scopes TEXT"))
    tok = env.token(scopes=["haccp.records.read", "haccp.export"])
    assert env.get(tok).status_code == 200
    assert env.calls[-1].scopes == frozenset({"haccp.records.read", "haccp.export"})
    with env.engine.begin() as c:
        c.execute(sa.text("UPDATE users SET mcp_scopes = 'haccp.records.read' WHERE id = 7"))
    assert env.get(tok).status_code == 200
    assert env.calls[-1].scopes == frozenset({"haccp.records.read"})