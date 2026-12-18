"""SSO_State: strength, signature, expiry, single use (task 4.1)."""
import sys
from pathlib import Path

import pytest
import sqlalchemy as sa
from hypothesis import given, settings, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))
pytest.importorskip("fastapi")
from oauth import sso_state  # noqa: E402
from oauth.login import CookieSigner  # noqa: E402

SECRET = "s" * 40


@pytest.fixture
def env():
    now = [1_700_000_000.0]
    engine = sa.create_engine("sqlite://", poolclass=sa.pool.StaticPool)
    with engine.begin() as c:
        c.execute(sa.text("CREATE TABLE sso_state_used (nonce_hash TEXT PRIMARY KEY, "
                          "expires_at TIMESTAMP NOT NULL)"))
    return CookieSigner(SECRET, clock=lambda: now[0]), engine, now


def test_state_single_use(env):
    signer, engine, _ = env
    state, nonce = sso_state.issue_state(signer)
    with engine.begin() as c:
        assert sso_state.consume_state(c, signer, state, expected_nonce=nonce) == nonce
    with engine.begin() as c:
        assert sso_state.consume_state(c, signer, state) is None


def test_state_expires_after_ten_minutes(env):
    signer, engine, now = env
    state, _ = sso_state.issue_state(signer)
    now[0] += 601
    with engine.begin() as c:
        assert sso_state.consume_state(c, signer, state) is None


def test_state_tampered_or_mismatched(env):
    signer, engine, _ = env
    state, nonce = sso_state.issue_state(signer)
    with engine.begin() as c:
        assert sso_state.consume_state(c, signer, state + "x") is None
        assert sso_state.consume_state(c, signer, None) is None
        assert sso_state.consume_state(c, signer, state, expected_nonce="other") is None
        # a refused attempt does not burn the state
        assert sso_state.consume_state(c, signer, state, expected_nonce=nonce) == nonce


def test_expired_rows_purged(env):
    signer, engine, now = env
    s1, _ = sso_state.issue_state(signer)
    with engine.begin() as c:
        sso_state.consume_state(c, signer, s1)
    now[0] += 700
    s2, _ = sso_state.issue_state(signer)
    with engine.begin() as c:
        sso_state.consume_state(c, signer, s2)
        assert c.execute(sa.text("SELECT COUNT(*) FROM sso_state_used")).scalar() == 1


@settings(max_examples=100)
@given(st.integers(min_value=2, max_value=50))
def test_property_generated_state_strength(n):
    """Property 2. **Validates: Requirements 2.1**"""
    signer = CookieSigner(SECRET)
    nonces = [sso_state.issue_state(signer)[1] for _ in range(n)]
    assert len(set(nonces)) == n
    assert all(len(x) >= 22 for x in nonces)  # 22 base64url chars = 128 bits
