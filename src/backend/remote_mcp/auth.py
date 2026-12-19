"""Authentication middleware for the remote MCP server (Req 4.12-4.16, 5.3, 23.5).

Pure ASGI middleware. For every protected path it:

1. reads the bearer token (no static token is accepted, Req 4.16),
2. validates signature, ``iss``, ``aud`` and ``exp`` through ``oauth.tokens``,
3. checks the grant through ``auth_grant_status`` (revocation and user status),
4. loads the memberships and builds the ``TenantContext``,
5. applies the per-user rate limit through ``rate_limits``.

Steps 1 to 3 failing return HTTP 401 with ``WWW-Authenticate`` and AUTH_REQUIRED.
Step 5 failing returns HTTP 429 with ``Retry-After``. Nothing downstream runs
before all steps pass, so a rejected call never reaches tool code or changes data.

A database failure while checking the grant or the limit returns HTTP 503
(DATABASE_UNAVAILABLE). The request is still rejected before any tool code runs.
"""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional

import jwt
import sqlalchemy as sa
from sqlalchemy.engine import Engine

from oauth.tokens import AccessTokenClaims, TokenError, TokenService
from services.context import Membership, Role, TenantContext, default_memberships
from services.errors import ErrorCode, ServiceError

from . import metrics

log = logging.getLogger(__name__)

DEFAULT_RATE_LIMIT_PER_MINUTE = 120
RATE_WINDOW_SECONDS = 60


class AuthFailure(Exception):
    """Credentials rejected. `reason` is a value of metrics.AUTH_FAILURE_REASONS."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class RateLimited(Exception):
    def __init__(self, retry_after: int):
        super().__init__("rate limited")
        self.retry_after = max(1, int(retry_after))


def rate_limit_per_minute(environ=None) -> int:
    raw = (environ if environ is not None else os.environ).get("MCP_RATE_LIMIT_PER_MINUTE")
    if raw is None or raw.strip() == "":
        return DEFAULT_RATE_LIMIT_PER_MINUTE
    value = int(raw)
    if value <= 0:
        raise ValueError("MCP_RATE_LIMIT_PER_MINUTE must be positive")
    return value


def protected_resource_metadata_url(public_base_url: str) -> str:
    return public_base_url.rstrip("/") + "/.well-known/oauth-protected-resource"


def www_authenticate(public_base_url: str, resource_metadata_url: Optional[str] = None) -> str:
    """Challenge naming the PUBLIC metadata URL, never an internal or legacy-port address."""
    url = resource_metadata_url or protected_resource_metadata_url(public_base_url)
    return f'Bearer resource_metadata="{url}"'


# --------------------------------------------------------------------------- database access


class SqlAuthStore:
    """Grant status, memberships and rate-limit counters over a SQLAlchemy engine.

    Runs as ``haccp_app`` on PostgreSQL (tenant settings are set before reading
    tenant tables) and on SQLite in tests.
    """

    def __init__(self, engine: Engine):
        self.engine = engine

    def grant_status(self, grant_id: int) -> Optional[dict]:
        """Return {'active', 'user_id', 'organization_id'} or None if the grant is unknown."""
        with self.engine.connect() as conn:
            if conn.dialect.name == "postgresql":
                row = conn.execute(
                    sa.text("SELECT active, user_id, organization_id FROM auth_grant_status(:g)"),
                    {"g": grant_id},
                ).first()
            else:
                row = conn.execute(
                    sa.text(
                        "SELECT (g.revoked_at IS NULL AND COALESCE(u.is_active, 1)) AS active, "
                        "g.user_id AS user_id, g.organization_id AS organization_id "
                        "FROM oauth_grants g JOIN users u "
                        "ON u.organization_id = g.organization_id AND u.id = g.user_id "
                        "WHERE g.id = :g"
                    ),
                    {"g": grant_id},
                ).first()
        if row is None:
            return None
        return {
            "active": bool(row.active),
            "user_id": int(row.user_id),
            "organization_id": int(row.organization_id),
        }

    def allowed_scopes(self, user_id: int):
        """MCP scopes an administrator allows the user, or None when unrestricted."""
        from oauth.permissions import fetch_allowed_scopes
        with self.engine.connect() as conn:
            return fetch_allowed_scopes(conn, user_id)

    def load_access(self, organization_id: int, user_id: int):
        """Return (memberships, tenant establishment ids) for the user."""
        with self.engine.connect() as conn:
            with conn.begin():
                if conn.dialect.name == "postgresql":
                    conn.execute(
                        sa.text("SELECT set_config('app.tenant_id', :t, true)"),
                        {"t": str(int(organization_id))},
                    )
                    conn.execute(
                        sa.text("SELECT set_config('app.establishment_ids', '', true)")
                    )
                rows = conn.execute(
                    sa.text(
                        "SELECT establishment_id, role, can_export, active FROM memberships "
                        "WHERE organization_id = :o AND user_id = :u"
                    ),
                    {"o": organization_id, "u": user_id},
                ).all()
                legacy = conn.execute(
                    sa.text("SELECT role FROM users WHERE organization_id = :o AND id = :u"),
                    {"o": organization_id, "u": user_id},
                ).first()
                est = conn.execute(
                    sa.text("SELECT id FROM establishments WHERE organization_id = :o"),
                    {"o": organization_id},
                ).all()
        if not rows:
            # Never given any membership: fall back to the account role (default access).
            return default_memberships(legacy[0] if legacy else None), frozenset(
                int(e.id) for e in est
            )
        memberships = []
        for r in rows:
            if not r.active:
                continue
            try:
                role = Role(r.role)
            except ValueError:
                continue  # unknown role value grants nothing
            memberships.append(
                Membership(
                    role=role,
                    establishment_id=None if r.establishment_id is None else int(r.establishment_id),
                    can_export=bool(r.can_export),
                )
            )
        return tuple(memberships), frozenset(int(e.id) for e in est)

    def hit_rate_limit(self, user_id: int, window_start: datetime) -> int:
        """Count one call in the window and return the new count (atomic upsert)."""
        with self.engine.begin() as conn:
            row = conn.execute(
                sa.text(
                    "INSERT INTO rate_limits (user_id, window_start, count) "
                    "VALUES (:u, :w, 1) "
                    "ON CONFLICT (user_id, window_start) "
                    "DO UPDATE SET count = rate_limits.count + 1 RETURNING count"
                ),
                {"u": user_id, "w": window_start.isoformat()},
            ).first()
        return int(row[0])


# --------------------------------------------------------------------------- authenticator


def _classify_token_error(exc: TokenError) -> str:
    cause = exc.__cause__
    if isinstance(cause, jwt.ExpiredSignatureError) or "expired" in str(exc):
        return "expired_token"
    if isinstance(cause, jwt.InvalidAudienceError):
        return "wrong_audience"
    if isinstance(cause, jwt.InvalidSignatureError):
        return "invalid_signature"
    return "invalid_token"


class Authenticator:
    def __init__(
        self,
        tokens: TokenService,
        store,
        *,
        rate_limit: Optional[int] = None,
        clock: Callable[[], float] = time.time,
    ):
        self.tokens = tokens
        self.store = store
        self.rate_limit = rate_limit if rate_limit is not None else rate_limit_per_minute()
        self._clock = clock

    def authenticate(self, authorization: Optional[str]) -> TenantContext:
        """Return the TenantContext, or raise AuthFailure, RateLimited, or ServiceError."""
        if not authorization:
            raise AuthFailure("missing_token")
        scheme, _, token = authorization.partition(" ")
        token = token.strip()
        if scheme.lower() != "bearer" or not token:
            raise AuthFailure("missing_token")

        now = self._clock()
        try:
            claims: AccessTokenClaims = self.tokens.verify_access_token(token, now=now)
        except TokenError as exc:
            raise AuthFailure(_classify_token_error(exc)) from exc

        try:
            grant_id = int(claims.grant_id)
        except ValueError as exc:
            raise AuthFailure("invalid_token") from exc

        try:
            status = self.store.grant_status(grant_id)
            if (
                status is None
                or not status["active"]
                or status["user_id"] != claims.user_id
                or status["organization_id"] != claims.organization_id
            ):
                raise AuthFailure("revoked_token")
            # Permissions the administrator removed take effect on the next call,
            # even for tokens issued before the change.
            allowed_lookup = getattr(self.store, "allowed_scopes", None)
            allowed = allowed_lookup(claims.user_id) if allowed_lookup else None
            memberships, establishments = self.store.load_access(
                claims.organization_id, claims.user_id
            )
            window = int(now) // RATE_WINDOW_SECONDS * RATE_WINDOW_SECONDS
            count = self.store.hit_rate_limit(
                claims.user_id, datetime.fromtimestamp(window, tz=timezone.utc)
            )
        except AuthFailure:
            raise
        except Exception as exc:  # noqa: BLE001 - fail closed, never run the tool
            metrics.record_database_error("unavailable")
            raise ServiceError(ErrorCode.DATABASE_UNAVAILABLE) from exc

        if count > self.rate_limit:
            raise RateLimited(window + RATE_WINDOW_SECONDS - int(now))

        return TenantContext(
            user_id=claims.user_id,
            organization_id=claims.organization_id,
            memberships=memberships,
            scopes=claims.scopes if allowed is None else frozenset(claims.scopes) & allowed,
            grant_id=claims.grant_id,
            tenant_establishment_ids=establishments,
        )


# --------------------------------------------------------------------------- ASGI middleware


class AuthMiddleware:
    """Guards the MCP endpoint. Other paths (health, metadata, metrics) pass through."""

    def __init__(
        self,
        app,
        authenticator: Authenticator,
        public_base_url: str,
        protected_prefixes: Iterable[str] = ("/mcp",),
        resource_metadata_url: Optional[str] = None,
    ):
        self.app = app
        self.authenticator = authenticator
        self.challenge = www_authenticate(public_base_url, resource_metadata_url)
        self.prefixes = tuple(protected_prefixes)

    def _is_protected(self, path: str) -> bool:
        return any(path == p or path.startswith(p.rstrip("/") + "/") for p in self.prefixes)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self._is_protected(scope.get("path", "")):
            await self.app(scope, receive, send)
            return
        if scope.get("method") == "OPTIONS":  # CORS preflight carries no credentials
            await self.app(scope, receive, send)
            return

        from starlette.concurrency import run_in_threadpool

        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope["headers"]}
        try:
            ctx = await run_in_threadpool(self.authenticator.authenticate, headers.get("authorization"))
        except AuthFailure as exc:
            metrics.record_auth_failure(exc.reason)
            await self._reject(send, 401, ErrorCode.AUTH_REQUIRED, {"WWW-Authenticate": self.challenge})
            return
        except RateLimited as exc:
            metrics.record_auth_failure("rate_limited")
            # The error code set is closed (ten codes), so a 429 carries no code.
            await self._reject(
                send, 429, None, {"Retry-After": str(exc.retry_after)},
                message="Trop de requêtes. Réessayez plus tard.",
            )
            return
        except ServiceError as exc:
            await self._reject(send, 503, exc.code, {"Retry-After": "5"})
            return

        scope.setdefault("state", {})["tenant_context"] = ctx
        await self.app(scope, receive, send)

    @staticmethod
    async def _reject(send, status: int, code, extra_headers: dict, message: Optional[str] = None):
        error = {"message": message or ServiceError(code).message}
        if code is not None:
            error = {"code": code.value, **error}
        body = json.dumps({"error": error}, ensure_ascii=False).encode()
        headers = [
            (b"content-type", b"application/json; charset=utf-8"),
            (b"content-length", str(len(body)).encode()),
            (b"cache-control", b"no-store"),
        ] + [(k.lower().encode(), v.encode()) for k, v in extra_headers.items()]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})
