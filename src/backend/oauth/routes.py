"""FastAPI routes of the authorization server (task 6.2).

Login, consent, and the account pages come in task 6.3 and 6.4. The route
``/oauth/authorize`` validates the request and then hands the validated request
to ``begin_login``, which 6.3 provides.
"""
import html
import json
from typing import Callable, Optional
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from .service import (
    AuthorizationPageError, AuthorizationRedirectError, AuthorizationRequest, OAuthError,
    OAuthService,
)

NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}
PAGE_HEADERS = {
    **NO_STORE,
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}

_PAGE_MESSAGES = {
    "unknown_client": "Application inconnue. La demande d'autorisation est refusée.",
    "redirect_uri_mismatch": "L'adresse de retour ne correspond pas à celle enregistrée pour cette application.",
    "login_unavailable": "La connexion n'est pas disponible pour le moment.",
    "invalid_request": "Demande d'autorisation invalide.",
}

BeginLogin = Callable[[Request, AuthorizationRequest], Response]


def error_page(code: str, status: int = 400) -> HTMLResponse:
    message = html.escape(_PAGE_MESSAGES.get(code, _PAGE_MESSAGES["invalid_request"]))
    body = (
        '<!doctype html><html lang="fr"><head><meta charset="utf-8">'
        "<title>Autorisation impossible</title></head>"
        f"<body><h1>Autorisation impossible</h1><p>{message}</p></body></html>"
    )
    return HTMLResponse(body, status_code=status, headers=PAGE_HEADERS)


def _redirect_with(uri: str, params: dict) -> RedirectResponse:
    parts = urlsplit(uri)
    query = parse_qsl(parts.query, keep_blank_values=True)
    query += [(k, v) for k, v in params.items() if v is not None]
    target = urlunsplit(parts._replace(query=urlencode(query)))
    return RedirectResponse(target, status_code=302, headers=NO_STORE)


def source_address(request: Request) -> str:
    """Address seen by nginx: the last X-Forwarded-For entry, else the socket peer."""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        last = forwarded.split(",")[-1].strip()
        if last:
            return last
    return request.client.host if request.client else "unknown"


def _json_error(exc: OAuthError) -> JSONResponse:
    return JSONResponse(exc.body(), status_code=exc.status, headers=NO_STORE)


async def _form(request: Request) -> dict:
    """Parse an application/x-www-form-urlencoded body. A repeated key is refused."""
    raw = (await request.body()).decode("utf-8", errors="replace")
    pairs = parse_qsl(raw, keep_blank_values=True)
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise OAuthError("invalid_request", "repeated parameter")
    return dict(pairs)


def build_router(service: OAuthService, begin_login: Optional[BeginLogin] = None) -> APIRouter:
    router = APIRouter()

    @router.get("/.well-known/oauth-authorization-server")
    async def metadata():
        return JSONResponse(service.metadata(), headers={"Cache-Control": "public, max-age=300"})

    # RFC 8414: an issuer with a path component is discovered at the well-known path plus
    # that path. Same document, so both discovery forms work behind the platform proxy.
    for extra in service.settings.issuer_metadata_paths[1:]:
        router.add_api_route(extra, metadata, methods=["GET"])

    @router.get("/oauth/jwks.json")
    async def jwks():
        return JSONResponse(service.jwks(), headers={"Cache-Control": "public, max-age=300"})

    @router.get("/oauth/authorize")
    async def authorize(request: Request):
        items = request.query_params.multi_items()
        keys = [k for k, _ in items]
        if len(keys) != len(set(keys)):
            return error_page("invalid_request")
        try:
            auth_request = await run_in_threadpool(
                service.validate_authorization_request, dict(items))
        except AuthorizationPageError as exc:
            return error_page(str(exc))
        except AuthorizationRedirectError as exc:
            return _redirect_with(exc.redirect_uri, {
                "error": exc.error, "error_description": exc.description,
                "state": exc.state, "iss": service.settings.issuer,
            })
        if begin_login is None:
            return error_page("login_unavailable", 503)
        return begin_login(request, auth_request)

    @router.post("/oauth/token")
    async def token(request: Request):
        try:
            params = await _form(request)
            result = await run_in_threadpool(service.token, params)
        except OAuthError as exc:
            return _json_error(exc)
        return JSONResponse(result, headers=NO_STORE)

    @router.post("/oauth/revoke")
    async def revoke(request: Request):
        try:
            params = await _form(request)
            await run_in_threadpool(service.revoke, params)
        except OAuthError as exc:
            return _json_error(exc)
        return Response(status_code=200, headers=NO_STORE)

    @router.post("/oauth/register")
    async def register(request: Request):
        if not service.settings.dcr_enabled:
            return JSONResponse({"error": "not_found"}, status_code=404)
        try:
            try:
                metadata_in = json.loads((await request.body()) or b"{}")
            except ValueError:
                raise OAuthError("invalid_client_metadata", "body is not valid JSON")
            result = await run_in_threadpool(service.register, metadata_in, source_address(request))
        except OAuthError as exc:
            return _json_error(exc)
        return JSONResponse(result, status_code=201, headers=NO_STORE)

    return router
