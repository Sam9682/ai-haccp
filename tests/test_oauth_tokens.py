"""Pure unit checks for keys, tokens, PKCE, and hashing (task 6.1). No database."""
import base64
import hashlib
import sys
from pathlib import Path

import jwt
import pytest
from hypothesis import given, strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "backend"))

from oauth import hashing, pkce  # noqa: E402
from oauth.keys import KeyConfigError, KeySet, generate_private_key_pem  # noqa: E402
from oauth.tokens import (  # noqa: E402
    MAX_ACCESS_TOKEN_TTL_SECONDS, REQUIRED_CLAIMS, TokenError, TokenService,
    access_token_ttl_seconds, auth_code_ttl_seconds, refresh_token_ttl_days,
)

BASE = "https://haccp.example.com"


def _service(*pems, ttl=None):
    return TokenService(KeySet.from_pem("\n".join(pems)), BASE, BASE + "/mcp", ttl)


def _issue(svc, **kw):
    args = dict(user_id=7, organization_id=3, scopes=["b", "a"], grant_id="g1")
    args.update(kw)
    return svc.issue_access_token(**args)


def test_claims_header_and_roundtrip():
    svc = _service(generate_private_key_pem())
    token = _issue(svc)
    header = jwt.get_unverified_header(token)
    assert header["alg"] == "ES256" and header["kid"]
    raw = jwt.decode(token, options={"verify_signature": False})
    assert set(REQUIRED_CLAIMS) <= set(raw)
    assert raw["scope"] == "a b"
    c = svc.verify_access_token(token)
    assert (c.user_id, c.organization_id, c.grant_id) == (7, 3, "g1")
    assert c.scopes == {"a", "b"}


def test_expired_wrong_audience_wrong_issuer_and_foreign_key_rejected():
    pem = generate_private_key_pem()
    svc = _service(pem)
    old = _issue(svc, now=1_000_000)
    with pytest.raises(TokenError):
        svc.verify_access_token(old)
    other_aud = TokenService(KeySet.from_pem(pem), BASE, "https://x/mcp")
    with pytest.raises(TokenError):
        svc.verify_access_token(_issue(other_aud))
    other_iss = TokenService(KeySet.from_pem(pem), "https://evil", BASE + "/mcp")
    with pytest.raises(TokenError):
        svc.verify_access_token(_issue(other_iss))
    with pytest.raises(TokenError):
        svc.verify_access_token(_issue(_service(generate_private_key_pem())))
    with pytest.raises(TokenError):
        svc.verify_access_token("not-a-jwt")


def test_alg_none_rejected():
    svc = _service(generate_private_key_pem())
    forged = jwt.encode({"iss": BASE}, None, algorithm="none")
    with pytest.raises(TokenError):
        svc.verify_access_token(forged)


def test_key_rotation_old_key_still_verifies_and_first_signs():
    old_pem, new_pem = generate_private_key_pem(), generate_private_key_pem()
    old_token = _issue(_service(old_pem))
    rotated = _service(new_pem, old_pem)
    assert rotated.verify_access_token(old_token).user_id == 7
    new_token = _issue(rotated)
    assert jwt.get_unverified_header(new_token)["kid"] == rotated._keys.signing_key.kid
    assert len(rotated.jwks()["keys"]) == 2
    with pytest.raises(TokenError):  # old key retired
        _service(new_pem).verify_access_token(old_token)


def test_jwks_has_no_private_material_and_kid_is_stable():
    pem = generate_private_key_pem()
    doc = KeySet.from_pem(pem).jwks()
    assert "d" not in doc["keys"][0]
    assert doc["keys"][0]["kid"] == KeySet.from_pem(pem).jwks()["keys"][0]["kid"]


def test_key_config_errors():
    with pytest.raises(KeyConfigError):
        KeySet.from_env({})
    with pytest.raises(KeyConfigError):
        KeySet.from_pem("garbage")
    pem = generate_private_key_pem()
    pub = KeySet.from_pem(pem)._keys[0].public_key
    from cryptography.hazmat.primitives import serialization
    pub_pem = pub.public_bytes(
        serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
    ).decode()
    with pytest.raises(KeyConfigError):  # first key must sign
        KeySet.from_pem(pub_pem)
    assert KeySet.from_pem(pem + pub_pem.replace(pub_pem, "") ).signing_key.kid
    # single-line env form with literal \n
    assert KeySet.from_env({"OAUTH_SIGNING_KEYS": pem.replace("\n", "\\n")})


def test_lifetime_caps():
    assert access_token_ttl_seconds({"OAUTH_ACCESS_TOKEN_TTL_SECONDS": "999999"}) == 3600
    assert refresh_token_ttl_days({"OAUTH_REFRESH_TOKEN_TTL_DAYS": "365"}) == 30
    assert auth_code_ttl_seconds({"OAUTH_AUTH_CODE_TTL_SECONDS": "600"}) == 60
    svc = _service(generate_private_key_pem(), ttl=10**6)
    c = svc.verify_access_token(_issue(svc))
    assert c.exp - c.iat == MAX_ACCESS_TOKEN_TTL_SECONDS
    with pytest.raises(ValueError):
        access_token_ttl_seconds({"OAUTH_ACCESS_TOKEN_TTL_SECONDS": "0"})


def test_pkce_rfc7636_vector():
    verifier = "dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"
    challenge = "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
    assert pkce.s256_challenge(verifier) == challenge
    assert pkce.verify_s256(verifier, challenge)
    assert not pkce.verify_s256(verifier, challenge[:-1] + "A")
    assert not pkce.verify_s256("short", challenge)
    assert not pkce.verify_s256(verifier, "")


@given(st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~",
               min_size=43, max_size=128))
def test_pkce_roundtrip_property(verifier):
    assert pkce.verify_s256(verifier, pkce.s256_challenge(verifier))


def test_hashing():
    s = hashing.generate_secret()
    assert s != hashing.generate_secret()
    h = hashing.hash_secret(s)
    assert h == hashlib.sha256(s.encode()).hexdigest() and s not in h
    assert hashing.hashes_equal(h, hashing.hash_secret(s))
    assert not hashing.hashes_equal(h, hashing.hash_secret("x"))
