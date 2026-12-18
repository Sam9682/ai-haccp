"""SSO audit entries and throttle (task 6.1; Req 7.4, 10.1, 10.2, 10.4)."""
import sys
from pathlib import Path
import pytest
import sqlalchemy as sa

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
pytest.importorskip("fastapi")

from test_oauth_login import SECRET, clock, make_app, post_pairs, svc  # noqa: E402,F401
from oauth import sso_state  # noqa: E402
from oauth.audit import AuthAuditor  # noqa: E402
from oauth.login import LoginSettings  # noqa: E402
from oauth.throttle import ThrottleLimits  # noqa: E402
from services.audit import build_details  # noqa: E402

TOKEN = "super-secret-token-value"
USERS = {
    TOKEN: {"sub": "u_ann", "amr": ["pwd", "mfa"]},
    "nomfa": {"sub": "u_ann", "amr": ["pwd"]},
    "nolink": {"sub": "u_other", "amr": ["mfa"]},
    "nosub": {"amr": ["mfa"]},
}


def _client(svc, audits, limits=None):
    with svc.engine.begin() as c:
        c.execute(sa.text("INSERT INTO sso_identities (provider, subject, user_id) "
                          "VALUES ('agentic-ai', 'u_ann', 1)"))
    settings = LoginSettings(cookie_secret=SECRET, sso_provider_url="https://sso.example.com",
                             sso_mode="strict", sso_app_id="app", sso_app_secret="s3cret",
                             limits=limits or ThrottleLimits())
    return make_app(svc, settings, sso_validator=USERS.get,
                    audit=lambda a, d: audits.append((a, d)))


def _post(client, ctl, token, state=None):
    state = state or sso_state.issue_state(ctl.signer)[0]
    return post_pairs(client, "/login/sso/callback", [("token", token), ("state", state)])


def test_success_and_refusal_reasons_are_audited_without_token(svc):
    audits = []
    client, ctl = _client(svc, audits)
    assert _post(client, ctl, TOKEN).status_code == 303
    assert _post(client, ctl, "nomfa").status_code == 401
    assert _post(client, ctl, "nolink").status_code == 401
    assert _post(client, ctl, "unknown").status_code == 401
    assert _post(client, ctl, TOKEN, state="forged").status_code == 403
    ok = [d for a, d in audits if a == "sso_login_succeeded"]
    assert len(ok) == 1
    assert (ok[0]["user_id"], ok[0]["organization_id"]) == (1, 7)
    assert ok[0]["sub"] == "u_ann" and ok[0]["amr"] == ["pwd", "mfa"]
    reasons = [d["reason"] for a, d in audits if a == "sso_login_refused"]
    assert reasons == ["mfa_required", "no_link", "invalid", "state"]
    for _, d in audits:
        assert TOKEN not in str(d) and "s3cret" not in str(d) and "nomfa" not in str(d)


def test_audit_rows_keep_sub_amr_reason_only(svc):
    auditor = AuthAuditor(svc.engine)
    auditor("sso_login_succeeded", {"user_id": 1, "organization_id": 7, "sub": "u_ann",
                                    "amr": ["mfa"], "token": TOKEN})
    auditor("sso_login_refused", {"reason": "no_link", "token": TOKEN})
    with svc.engine.connect() as c:
        rows = c.execute(sa.text(
            "SELECT action, result, actor_user_id, organization_id, details FROM audit_events "
            "WHERE action LIKE 'sso_login_%' ORDER BY id")).all()
    assert [(r.action, r.result) for r in rows] == [
        ("sso_login_succeeded", "success"), ("sso_login_refused", "failure")]
    assert (rows[0].actor_user_id, rows[0].organization_id) == (1, 7)
    assert all(TOKEN not in str(r.details) for r in rows)
    assert build_details("sso_login_succeeded", {"sub": "x", "amr": ["mfa"], "token": "t"}) == {
        "sub": "x", "amr": ["mfa"]}


def test_sso_failures_are_throttled_with_retry_after(svc):
    audits = []
    client, ctl = _client(svc, audits, ThrottleLimits(max_per_ip=2))
    assert _post(client, ctl, "unknown").status_code == 401
    assert _post(client, ctl, "unknown").status_code == 401
    r = _post(client, ctl, TOKEN)  # valid token, but the source is now blocked
    assert r.status_code == 429 and int(r.headers["retry-after"]) > 0
    assert "login_blocked" in [a for a, _ in audits]
