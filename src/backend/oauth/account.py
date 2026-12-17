"""Account pages of the authorization server: list and revoke grants (Req 4.12, 19.3).

``GET /account/grants`` lists the caller's active grants. A Client_Admin may pass
``?all=true`` to list every active grant of the tenant.
``POST /account/grants/{id}/revoke`` revokes a grant. A user revokes their own
grants. A Client_Admin revokes any grant of the tenant. The revocation sets
``revoked_at`` on the grant and on its refresh tokens. The resource server and
the token endpoint check the grant on every request, so access tokens issued
from it stop working with the next request.

The caller is identified by an access token of this server in the
``Authorization: Bearer`` header (scope ``haccp.profile.read``), so the endpoints
need no cookie and no CSRF token. A grant that was already revoked cannot
authenticate. An unknown grant, or a grant of another user or tenant, returns 404.
"""
import logging
from typing import Optional

import sqlalchemy as sa
from fastapi import APIRouter, Path, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from .routes import NO_STORE
from .service import OAuthService
from .store import oauth_clients, oauth_grants
from .tokens import AccessTokenClaims, TokenError

log = logging.getLogger(__name__)

REQUIRED_SCOPE = "haccp.profile.read"
CLIENT_ADMIN_ROLE = "client_admin"

_UNAUTHORIZED_HEADERS = {**NO_STORE, "WWW-Authenticate": 'Bearer error="invalid_token"'}


def _error(status: int, code: str, headers: Optional[dict] = None) -> JSONResponse:
    return JSONResponse({"error": code}, status_code=status, headers=headers or NO_STORE)


def _iso(value) -> Optional[str]:
    return value.isoformat() if value is not None else None


def is_client_admin(conn, user_id: int, organization_id: int) -> bool:
    """True when the user holds an active client_admin membership in the tenant."""
    if conn.dialect.name == "postgresql":
        # memberships is protected by row level security on the tenant.
        conn.execute(sa.text("SELECT set_config('app.tenant_id', :t, true)"),
                     {"t": str(int(organization_id))})
    row = conn.execute(sa.text(
        "SELECT 1 FROM memberships WHERE organization_id = :o AND user_id = :u "
        "AND role = :r AND active LIMIT 1"),
        {"o": organization_id, "u": user_id, "r": CLIENT_ADMIN_ROLE}).first()
    return row is not None


def build_account_router(service: OAuthService) -> APIRouter:
    router = APIRouter()

    def authenticate(request: Request) -> Optional[AccessTokenClaims]:
        header = request.headers.get("authorization", "")
        scheme, _, token = header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            return None
        try:
            claims = service.tokens.verify_access_token(
                token.strip(), now=service._clock().timestamp())
            grant_id = int(claims.grant_id)
        except (TokenError, ValueError):
            return None
        if REQUIRED_SCOPE not in claims.scopes:
            return None
        with service.engine.connect() as conn:
            grant = service._active_grant(conn, grant_id)
        if (grant is None or grant.user_id != claims.user_id
                or grant.organization_id != claims.organization_id):
            return None
        return claims

    def list_grants(claims: AccessTokenClaims, want_all: bool):
        g, c = oauth_grants, oauth_clients
        with service.engine.connect() as conn:
            if want_all and not is_client_admin(conn, claims.user_id, claims.organization_id):
                return None
            query = (sa.select(g.c.id, g.c.user_id, g.c.client_id, g.c.scopes, g.c.created_at,
                               c.c.client_name)
                     .select_from(g.outerjoin(c, c.c.client_id == g.c.client_id))
                     .where(g.c.organization_id == claims.organization_id,
                            g.c.revoked_at.is_(None))
                     .order_by(g.c.id))
            if not want_all:
                query = query.where(g.c.user_id == claims.user_id)
            rows = conn.execute(query).all()
        return [{"id": r.id, "user_id": r.user_id, "client_id": r.client_id,
                 "client_name": r.client_name, "scopes": r.scopes.split(),
                 "created_at": _iso(r.created_at)} for r in rows]

    def revoke(claims: AccessTokenClaims, grant_id: int) -> Optional[dict]:
        g = oauth_grants
        with service.engine.connect() as conn:
            grant = conn.execute(sa.select(g).where(
                g.c.id == grant_id, g.c.organization_id == claims.organization_id)).first()
            if grant is None:
                return None
            own = grant.user_id == claims.user_id
            if not own and not is_client_admin(conn, claims.user_id, claims.organization_id):
                return None  # same answer as an unknown grant
        reason = "user_revoked" if own else "admin_revoked"
        if grant.revoked_at is None:
            service.revoke_grant(grant_id, reason)
            service._record("oauth.revoke", result="success", client_id=grant.client_id,
                            grant_id=str(grant_id), reason=reason,
                            user_id=claims.user_id, organization_id=claims.organization_id)
        return {"id": grant_id, "revoked": True}

    @router.get("/account/grants")
    async def get_grants(request: Request):
        claims = await run_in_threadpool(authenticate, request)
        if claims is None:
            return _error(401, "invalid_token", _UNAUTHORIZED_HEADERS)
        want_all = request.query_params.get("all", "").lower() in {"1", "true", "yes"}
        grants = await run_in_threadpool(list_grants, claims, want_all)
        if grants is None:
            return _error(403, "forbidden")
        return JSONResponse({"grants": grants}, headers=NO_STORE)

    @router.post("/account/grants/{grant_id}/revoke")
    async def post_revoke(request: Request, grant_id: int = Path(ge=1, le=2**63 - 1)):
        claims = await run_in_threadpool(authenticate, request)
        if claims is None:
            return _error(401, "invalid_token", _UNAUTHORIZED_HEADERS)
        result = await run_in_threadpool(revoke, claims, grant_id)
        if result is None:
            return _error(404, "not_found")
        return JSONResponse(result, headers=NO_STORE)

    return router
