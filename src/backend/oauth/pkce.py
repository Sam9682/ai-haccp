"""PKCE S256 (RFC 7636)."""
import base64
import hashlib
import hmac
import re

_VERIFIER = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_CHALLENGE = re.compile(r"^[A-Za-z0-9\-_]{43}$")


def s256_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def is_valid_challenge(code_challenge: str) -> bool:
    """Shape check for an S256 challenge (43 base64url chars)."""
    return bool(code_challenge) and bool(_CHALLENGE.match(code_challenge))


def verify_s256(code_verifier: str, code_challenge: str) -> bool:
    """True when BASE64URL(SHA256(verifier)) equals the stored challenge.

    Constant-time compare. Malformed input returns False.
    """
    if not code_verifier or not code_challenge:
        return False
    if not _VERIFIER.match(code_verifier):
        return False
    expected = s256_challenge(code_verifier)
    return hmac.compare_digest(expected.encode("ascii"), code_challenge.encode("utf-8"))
