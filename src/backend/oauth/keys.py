"""ES256 signing keys: loading from OAUTH_SIGNING_KEYS and the JWKS document.

OAUTH_SIGNING_KEYS holds one or more PEM blocks (EC P-256). The first block
signs and must be a private key. Every block verifies, so a token signed by a
previous key keeps verifying while that key stays in the list (rotation).
Later blocks may be public keys (verify only). Literal ``\\n`` sequences are
accepted so a PEM can sit on one line of an env file.
"""
import base64
import hashlib
import json
import os
import re
from dataclasses import dataclass
from typing import Optional

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

ENV_VAR = "OAUTH_SIGNING_KEYS"

_PEM_BLOCK = re.compile(
    r"-----BEGIN ([A-Z ]+)-----.*?-----END \1-----", re.DOTALL
)


class KeyConfigError(Exception):
    """OAUTH_SIGNING_KEYS is missing or invalid. Never includes key material."""


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


@dataclass(frozen=True)
class SigningKey:
    kid: str
    public_key: ec.EllipticCurvePublicKey
    private_key: Optional[ec.EllipticCurvePrivateKey] = None

    def jwk(self) -> dict:
        return _public_jwk(self.public_key, self.kid)


def _coords(public_key: ec.EllipticCurvePublicKey) -> tuple[str, str]:
    numbers = public_key.public_numbers()
    return (
        _b64url(numbers.x.to_bytes(32, "big")),
        _b64url(numbers.y.to_bytes(32, "big")),
    )


def _public_jwk(public_key: ec.EllipticCurvePublicKey, kid: str) -> dict:
    x, y = _coords(public_key)
    return {
        "kty": "EC", "crv": "P-256", "x": x, "y": y,
        "use": "sig", "alg": "ES256", "kid": kid,
    }


def compute_kid(public_key: ec.EllipticCurvePublicKey) -> str:
    """RFC 7638 JWK thumbprint (SHA-256), so a key keeps its kid across restarts."""
    x, y = _coords(public_key)
    canonical = json.dumps(
        {"crv": "P-256", "kty": "EC", "x": x, "y": y},
        separators=(",", ":"), sort_keys=True,
    )
    return _b64url(hashlib.sha256(canonical.encode("ascii")).digest())


def _load_block(pem: str) -> SigningKey:
    data = pem.encode("ascii")
    try:
        if "PRIVATE KEY" in pem:
            private = serialization.load_pem_private_key(data, password=None)
            public = private.public_key()
        else:
            private = None
            public = serialization.load_pem_public_key(data)
    except Exception as exc:  # message could echo parser detail; keep it generic
        raise KeyConfigError("A key in OAUTH_SIGNING_KEYS is not a valid PEM") from exc
    if not isinstance(public, ec.EllipticCurvePublicKey) or not isinstance(
        public.curve, ec.SECP256R1
    ):
        raise KeyConfigError("Every key in OAUTH_SIGNING_KEYS must be EC P-256")
    return SigningKey(kid=compute_kid(public), public_key=public, private_key=private)


class KeySet:
    """Ordered keys: the first signs, all verify."""

    def __init__(self, keys: list[SigningKey]):
        if not keys:
            raise KeyConfigError("OAUTH_SIGNING_KEYS contains no key")
        if keys[0].private_key is None:
            raise KeyConfigError("The first key in OAUTH_SIGNING_KEYS must be a private key")
        kids = [k.kid for k in keys]
        if len(set(kids)) != len(kids):
            raise KeyConfigError("OAUTH_SIGNING_KEYS contains the same key twice")
        self._keys = list(keys)
        self._by_kid = {k.kid: k for k in keys}

    @property
    def signing_key(self) -> SigningKey:
        return self._keys[0]

    def get(self, kid: Optional[str]) -> Optional[SigningKey]:
        return self._by_kid.get(kid) if kid else None

    def jwks(self) -> dict:
        """Public JWKS document. Contains no private material."""
        return {"keys": [k.jwk() for k in self._keys]}

    @classmethod
    def from_pem(cls, text: str) -> "KeySet":
        text = text.replace("\\n", "\n")
        blocks = [m.group(0) for m in _PEM_BLOCK.finditer(text)]
        return cls([_load_block(b) for b in blocks])

    @classmethod
    def from_env(cls, environ=None) -> "KeySet":
        value = (environ if environ is not None else os.environ).get(ENV_VAR, "")
        if not value.strip():
            raise KeyConfigError(f"{ENV_VAR} is not set")
        return cls.from_pem(value)


def generate_private_key_pem() -> str:
    """Create a new P-256 private key PEM (for provisioning and tests)."""
    key = ec.generate_private_key(ec.SECP256R1())
    return key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode("ascii")
