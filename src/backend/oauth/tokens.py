"""Access token issue and verification (ES256 JWT), and lifetime limits."""
import os
import time
import uuid
from dataclasses import dataclass
from typing import Optional

import jwt
from jwt import InvalidTokenError

from .keys import KeySet

ALGORITHM = "ES256"

# Hard caps (Req 4.5, 4.8).
MAX_ACCESS_TOKEN_TTL_SECONDS = 60 * 60
MAX_REFRESH_TOKEN_TTL_DAYS = 30
MAX_AUTH_CODE_TTL_SECONDS = 60

DEFAULT_ACCESS_TOKEN_TTL_SECONDS = 15 * 60
DEFAULT_REFRESH_TOKEN_TTL_DAYS = 30
DEFAULT_AUTH_CODE_TTL_SECONDS = 60

REQUIRED_CLAIMS = ["iss", "aud", "sub", "org", "scope", "sid", "jti", "iat", "exp"]


class TokenError(Exception):
    """Token failed validation. The message is safe to log, never to show details of the key."""


def _capped(env_name: str, default: int, cap: int, environ=None) -> int:
    raw = (environ if environ is not None else os.environ).get(env_name)
    if raw is None or raw.strip() == "":
        return min(default, cap)
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"{env_name} must be an integer") from exc
    if value <= 0:
        raise ValueError(f"{env_name} must be positive")
    return min(value, cap)


def access_token_ttl_seconds(environ=None) -> int:
    return _capped("OAUTH_ACCESS_TOKEN_TTL_SECONDS", DEFAULT_ACCESS_TOKEN_TTL_SECONDS,
                   MAX_ACCESS_TOKEN_TTL_SECONDS, environ)


def refresh_token_ttl_days(environ=None) -> int:
    return _capped("OAUTH_REFRESH_TOKEN_TTL_DAYS", DEFAULT_REFRESH_TOKEN_TTL_DAYS,
                   MAX_REFRESH_TOKEN_TTL_DAYS, environ)


def auth_code_ttl_seconds(environ=None) -> int:
    return _capped("OAUTH_AUTH_CODE_TTL_SECONDS", DEFAULT_AUTH_CODE_TTL_SECONDS,
                   MAX_AUTH_CODE_TTL_SECONDS, environ)


@dataclass(frozen=True)
class AccessTokenClaims:
    iss: str
    aud: str
    user_id: int
    organization_id: int
    scopes: frozenset
    grant_id: str
    jti: str
    iat: int
    exp: int


def resource_audience(public_base_url: str) -> str:
    return public_base_url.rstrip("/") + "/mcp"


class TokenService:
    def __init__(self, keys: KeySet, issuer: str, audience: str,
                 access_ttl_seconds: Optional[int] = None):
        self._keys = keys
        self.issuer = issuer
        self.audience = audience
        ttl = access_ttl_seconds if access_ttl_seconds is not None else access_token_ttl_seconds()
        if ttl <= 0:
            raise ValueError("access token lifetime must be positive")
        self.access_ttl_seconds = min(ttl, MAX_ACCESS_TOKEN_TTL_SECONDS)

    @classmethod
    def from_env(cls, environ=None) -> "TokenService":
        env = environ if environ is not None else os.environ
        base = env.get("PUBLIC_BASE_URL", "").rstrip("/")
        if not base:
            raise ValueError("PUBLIC_BASE_URL is not set")
        return cls(
            KeySet.from_env(env), issuer=base, audience=resource_audience(base),
            access_ttl_seconds=access_token_ttl_seconds(env),
        )

    def jwks(self) -> dict:
        return self._keys.jwks()

    def issue_access_token(self, *, user_id: int, organization_id: int,
                           scopes, grant_id: str, now: Optional[float] = None) -> str:
        iat = int(now if now is not None else time.time())
        payload = {
            "iss": self.issuer,
            "aud": self.audience,
            "sub": str(user_id),
            "org": organization_id,
            "scope": " ".join(sorted(set(scopes))),
            "sid": grant_id,
            "jti": uuid.uuid4().hex,
            "iat": iat,
            "exp": iat + self.access_ttl_seconds,
        }
        key = self._keys.signing_key
        return jwt.encode(payload, key.private_key, algorithm=ALGORITHM,
                          headers={"kid": key.kid})

    def verify_access_token(self, token: str, now: Optional[float] = None) -> AccessTokenClaims:
        """Validate signature, iss, aud, and exp. Revocation is checked by the caller."""
        try:
            header = jwt.get_unverified_header(token)
        except InvalidTokenError as exc:
            raise TokenError("malformed token") from exc
        if header.get("alg") != ALGORITHM:
            raise TokenError("unsupported algorithm")
        key = self._keys.get(header.get("kid"))
        if key is None:
            raise TokenError("unknown key id")
        try:
            claims = jwt.decode(
                token, key.public_key, algorithms=[ALGORITHM],
                audience=self.audience, issuer=self.issuer,
                options={"require": REQUIRED_CLAIMS, "verify_exp": now is None},
            )
            if now is not None and claims["exp"] <= now:
                raise TokenError("token expired")
            return AccessTokenClaims(
                iss=claims["iss"], aud=self.audience,
                user_id=int(claims["sub"]), organization_id=int(claims["org"]),
                scopes=frozenset(str(claims["scope"]).split()),
                grant_id=str(claims["sid"]), jti=str(claims["jti"]),
                iat=int(claims["iat"]), exp=int(claims["exp"]),
            )
        except TokenError:
            raise
        except (InvalidTokenError, ValueError, TypeError) as exc:
            raise TokenError("invalid token") from exc
