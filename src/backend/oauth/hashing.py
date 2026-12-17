"""Opaque secrets (authorization codes, refresh tokens) and their stored hashes.

Only the SHA-256 hex digest is stored. The secrets carry 256 random bits, so a
fast unsalted hash is sufficient and allows lookup by hash.
"""
import hashlib
import hmac
import secrets


def generate_secret() -> str:
    """256 random bits, URL-safe."""
    return secrets.token_urlsafe(32)


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def hashes_equal(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))
