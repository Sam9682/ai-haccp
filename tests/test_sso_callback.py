"""POST /login/sso/callback (task 4.5): state without cookie, result cookie, strict rules."""
import sys
from pathlib import Path
from urllib.parse import urlencode

import pytest
import sqlalchemy as sa

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
pytest.importorskip("fastapi")
from test_oauth_login import SECRET, clock, make_app, post_pairs, svc  # noqa: E402,F401
from oauth import sso_state  # noqa: E402
from oauth.login import LoginSettings  # noqa: E402


def _strict_client(svc, validator):
    with svc.engine.begin() as c:
        c.execute(sa.text("INSERT INTO sso_identities (provider, subject, user_id) "
                          "VALUES ('agentic-ai', 'u_ann', 1)"))
    settings = LoginSettings(cookie_secret=SECRET, sso_provider_url="https://sso.example.com",
                             sso_mode="strict", sso_app_id="haccp-app", sso_app_secret="s3cret")
    return make_app(svc, settings, sso_validator=validator)


def test_post_callback_strict_sets_result_cookie_without_pending_cookie(svc):
    client, ctl = _strict_client(svc, {
        "tok": {"sub": "u_ann", "amr": ["pwd", "mfa"]},
        "nomfa": {"sub": "u_ann", "amr": ["pwd"]}}.get)
    state, nonce = sso_state.issue_state(ctl.signer)
    # Cross-site POST: the browser sends no cookie.
    r = post_pairs(client, "/login/sso/callback", [("token", "tok"), ("state", state)])
    assert r.status_code == 303 and r.headers["location"] == "/login/sso/complete"
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["referrer-policy"] == "no-referrer"
    cookie = r.headers["set-cookie"].lower()
    assert "haccp_sso_result=" in cookie and "httponly" in cookie and "secure" in cookie
    assert "samesite=lax" in cookie and "max-age=120" in cookie
    payload = ctl.signer.loads(client.cookies.get("haccp_sso_result"))
    assert (payload["nonce"], payload["uid"], payload["org"]) == (nonce, 1, 7)
    assert payload["exp"] - int(ctl.signer._clock()) <= 120
    # Replay of the same state is refused.
    assert post_pairs(client, "/login/sso/callback",
                      [("token", "tok"), ("state", state)]).status_code == 403
    # Missing MFA, forged state, missing state.
    state2, _ = sso_state.issue_state(ctl.signer)
    assert post_pairs(client, "/login/sso/callback",
                      [("token", "nomfa"), ("state", state2)]).status_code == 401
    assert post_pairs(client, "/login/sso/callback",
                      [("token", "tok"), ("state", "forged")]).status_code == 403
    assert post_pairs(client, "/login/sso/callback", [("token", "tok")]).status_code == 400


def test_strict_rejects_query_string_tokens(svc):
    client, ctl = _strict_client(svc, {"tok": {"sub": "u_ann", "amr": ["mfa"]}}.get)
    state, _ = sso_state.issue_state(ctl.signer)
    r = client.get("/login/sso/callback", params={"token": "tok", "state": state})
    assert r.status_code == 400 and r.headers["referrer-policy"] == "no-referrer"
    r = client.post("/login/sso/callback?token=tok",
                    content=urlencode([("token", "tok"), ("state", state)]),
                    headers={"Content-Type": "application/x-www-form-urlencoded"})
    assert r.status_code == 400
