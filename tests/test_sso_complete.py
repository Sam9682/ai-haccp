"""GET /login/sso/complete (task 4.6): both cookies, equal nonces, no code without Pending_Cookie."""
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import pytest
sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
pytest.importorskip("fastapi")
from test_oauth_login import clock, post_pairs, start, svc  # noqa: E402,F401
from test_sso_callback import _strict_client  # noqa: E402
from oauth import sso_state  # noqa: E402

VALID = {"tok": {"sub": "u_ann", "amr": ["pwd", "mfa"]}}.get


def _begin_sso(client):
    start(client)
    r = client.get("/login/sso")
    assert r.status_code == 302
    return parse_qs(urlparse(r.headers["location"]).query)["state"][0]


def test_complete_logs_in_and_clears_result_cookie(svc):
    client, _ = _strict_client(svc, VALID)
    state = _begin_sso(client)
    assert post_pairs(client, "/login/sso/callback",
                      [("token", "tok"), ("state", state)]).status_code == 303
    r = client.get("/login/sso/complete")
    assert r.status_code == 303 and r.headers["location"] == "/oauth/consent"
    set_cookies = r.headers.get_list("set-cookie")
    assert any(c.startswith("haccp_sso_result=") and "Max-Age=0" in c for c in set_cookies)
    pending = next(c for c in set_cookies if c.startswith("haccp_oauth_pending="))
    assert "samesite=lax" in pending.lower()
    assert client.get("/oauth/consent").status_code == 200


def test_complete_without_pending_cookie_issues_nothing(svc):
    client, _ = _strict_client(svc, VALID)
    state = _begin_sso(client)
    post_pairs(client, "/login/sso/callback", [("token", "tok"), ("state", state)])
    client.cookies.delete("haccp_oauth_pending")
    r = client.get("/login/sso/complete")
    assert r.status_code == 400 and "location" not in r.headers
    assert client.get("/oauth/consent").status_code != 200


def test_complete_with_mismatched_nonce_is_403(svc):
    client, ctl = _strict_client(svc, VALID)
    _begin_sso(client)
    other, _ = sso_state.issue_state(ctl.signer)
    post_pairs(client, "/login/sso/callback", [("token", "tok"), ("state", other)])
    r = client.get("/login/sso/complete")
    assert r.status_code == 403 and "location" not in r.headers
    assert client.get("/oauth/consent").status_code != 200


def test_complete_without_result_cookie_is_refused(svc):
    client, _ = _strict_client(svc, VALID)
    _begin_sso(client)
    r = client.get("/login/sso/complete")
    assert r.status_code == 400 and "location" not in r.headers
