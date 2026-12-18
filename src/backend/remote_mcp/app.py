"""ASGI application of the remote MCP server (task 7.8).

Run with ``uvicorn remote_mcp.app:create_app --factory --port 8001`` from ``src/backend``.

Routes
  POST /mcp                                  stateless Streamable HTTP (official ``mcp`` SDK,
                                             decision of docs/feasibility/spike-mcp-sdk.md)
  GET  /.well-known/oauth-protected-resource RFC 9728 metadata (Req 5.2)
  GET  /health                               liveness, no database access
  GET  /ready                                database reachable and alembic_version at head,
                                             HTTP 503 otherwise (Req 24.3)
  GET  /metrics                              Prometheus, bearer METRICS_TOKEN (Req 24.4)
  GET  /exports/{token}                      single-use download (Req 17.6)

Design points
- The SDK is used as a transport only. ``tools/list`` and ``tools/call`` are registered as raw
  request handlers that call ``dispatch.Dispatcher``, so SDK argument validation and its error
  text are not on the path (spike mitigation 1). Protocol errors become JSON-RPC errors.
- ``stateless=True`` and ``json_response=True``: no session id, no SSE, no state kept between
  requests (Req 7.7). ``GET`` and ``DELETE`` on ``/mcp`` answer 405 so no stream stays open.
- ``AuthMiddleware`` guards ``/mcp`` and ``/exports``. It runs before the SDK sees a request.
- CORS is limited to ``CORS_ALLOWED_ORIGINS``. Empty means no cross-origin access (Req 23.7).
- The startup role guard (``services.uow.check_role_safety``) runs when the app is built. A
  failure stops the process.
- No other LLM API is called anywhere in this module.
"""
from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Callable, Optional

import sqlalchemy as sa
from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.shared.exceptions import McpError
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from oauth.settings import SUPPORTED_SCOPES, PublicUrls, SettingsError
from oauth.tokens import TokenService
from services import exports as _exports
from services import uow as _uow

from . import metrics
from .auth import Authenticator, AuthMiddleware, SqlAuthStore
from .dispatch import Dispatcher, JsonRpcError
from .registry import TOOL_REGISTRY

log = logging.getLogger(__name__)

SERVER_NAME = "ai-haccp"
SERVER_VERSION = "1.0.0"
EXPORT_SCOPE = "haccp.export"
MIGRATIONS_DIR = Path(__file__).resolve().parents[1] / "migrations"
NOT_FOUND_TEXT = "Fichier introuvable ou expiré."


class CorsConfigError(ValueError):
    """CORS_ALLOWED_ORIGINS is invalid (wildcard or malformed origin)."""


def parse_cors_origins(raw: Optional[str]) -> list:
    """Explicit origins only. A wildcard or a malformed origin is refused (Req 23.7)."""
    origins = []
    for item in (raw or "").split(","):
        origin = item.strip().rstrip("/")
        if not origin:
            continue
        if "*" in origin:
            raise CorsConfigError("CORS_ALLOWED_ORIGINS must list explicit origins, not a wildcard")
        if not origin.startswith(("https://", "http://")) or origin.count("/") != 2:
            raise CorsConfigError("CORS_ALLOWED_ORIGINS entries must look like https://host[:port]")
        origins.append(origin)
    return origins


def alembic_head(migrations_dir: Path = MIGRATIONS_DIR) -> str:
    """The single head revision of the migration scripts."""
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    cfg = Config()
    cfg.set_main_option("script_location", str(migrations_dir))
    head = ScriptDirectory.from_config(cfg).get_current_head()
    if not head:
        raise RuntimeError("no alembic head found")
    return head


def check_ready(engine, expected_head: Callable[[], str]) -> Optional[str]:
    """None when ready, else a fixed reason word. Never includes driver text."""
    try:
        with engine.connect() as conn:
            current = conn.execute(sa.text("SELECT version_num FROM alembic_version")).scalar()
            conn.rollback()
    except Exception:  # noqa: BLE001
        log.warning("readiness: database check failed", exc_info=True)
        return "database_unavailable"
    try:
        head = expected_head()
    except Exception:  # noqa: BLE001
        log.error("readiness: cannot determine the migration head", exc_info=True)
        return "migration_head_unknown"
    return None if current == head else "migration_not_at_head"


def protected_resource_metadata(urls: PublicUrls) -> dict:
    """RFC 9728 document. ``resource`` is the exact public MCP URL, equal to the token audience."""
    return {
        "resource": urls.resource,
        "authorization_servers": [urls.issuer],
        "scopes_supported": list(SUPPORTED_SCOPES),
        "bearer_methods_supported": ["header"],
    }


def build_mcp_server(dispatcher: Dispatcher) -> Server:
    """Low-level SDK server whose ``tools/*`` handlers delegate to the dispatcher."""
    server = Server(SERVER_NAME, version=SERVER_VERSION)

    def _context():
        request = server.request_context.request
        ctx = getattr(getattr(request, "state", None), "tenant_context", None)
        if ctx is None:  # the middleware always sets it; fail closed otherwise
            raise McpError(types.ErrorData(code=-32603, message="Erreur interne. Réessayez plus tard."))
        return ctx

    async def list_tools(_req: types.ListToolsRequest):
        ctx = _context()
        tools = await run_in_threadpool(dispatcher.list_tools, ctx.scopes)
        return types.ServerResult(types.ListToolsResult(tools=[types.Tool(**t) for t in tools]))

    async def call_tool(req: types.CallToolRequest):
        ctx = _context()
        try:
            result = await run_in_threadpool(
                dispatcher.call_tool, ctx, req.params.name, req.params.arguments
            )
        except JsonRpcError as exc:
            raise McpError(
                types.ErrorData(code=exc.code, message=exc.message, data=exc.data)
            ) from None
        return types.ServerResult(types.CallToolResult.model_validate(result))

    server.request_handlers[types.ListToolsRequest] = list_tools
    server.request_handlers[types.CallToolRequest] = call_tool
    return server


def create_app(
    environ=None,
    *,
    engine=None,
    tokens: Optional[TokenService] = None,
    authenticator: Optional[Authenticator] = None,
    dispatcher: Optional[Dispatcher] = None,
    expected_head: Optional[Callable[[], str]] = None,
    role_guard: Optional[Callable] = None,
) -> Starlette:
    env = environ if environ is not None else os.environ
    urls = PublicUrls.from_env(env)
    base = urls.base_url
    origins = parse_cors_origins(env.get("CORS_ALLOWED_ORIGINS"))

    engine = engine if engine is not None else _uow.get_engine()
    # Refuse to start with an unsafe database role (Req 2.4). Raises StartupGuardError.
    (role_guard or _uow.check_role_safety)(engine)

    tokens = tokens or TokenService.from_env(env)
    if tokens.audience != urls.resource or tokens.issuer != urls.issuer:
        raise SettingsError("token issuer/audience do not match OAUTH_ISSUER/MCP_PUBLIC_RESOURCE_URL")
    authenticator = authenticator or Authenticator(tokens, SqlAuthStore(engine))
    dispatcher = dispatcher or Dispatcher(engine=engine)
    head_fn = expected_head or alembic_head
    metrics.set_known_tools(TOOL_REGISTRY.keys())

    server = build_mcp_server(dispatcher)
    manager = StreamableHTTPSessionManager(app=server, json_response=True, stateless=True)

    class McpEndpoint:
        """Plain ASGI app (a class, so Starlette does not wrap it as a request handler)."""

        async def __call__(self, scope, receive, send):
            if scope["method"] not in ("POST", "OPTIONS"):
                response = Response(status_code=405, headers={"Allow": "POST, OPTIONS"})
                await response(scope, receive, send)
                return
            await manager.handle_request(scope, receive, send)

    metrics_token = env.get("METRICS_TOKEN", "")

    async def metrics_route(request: Request):
        if not metrics.check_metrics_auth(request.headers.get("authorization"), metrics_token):
            return Response("unauthorized", status_code=401,
                            headers={"WWW-Authenticate": 'Bearer realm="metrics"'})
        body, content_type = metrics.render_metrics()
        return Response(body, media_type=content_type)

    async def resource_metadata(_request: Request):
        return JSONResponse(protected_resource_metadata(urls), headers={"Cache-Control": "public, max-age=300"})

    async def health(_request: Request):
        return JSONResponse({"status": "ok"})

    async def ready(_request: Request):
        reason = await run_in_threadpool(check_ready, engine, head_fn)
        if reason is None:
            return JSONResponse({"status": "ready"})
        return JSONResponse({"status": "not_ready", "reason": reason}, status_code=503)

    def _download(ctx, token: str):
        with _uow.unit_of_work(ctx, engine=engine) as uow:
            found = _exports.consume_download(uow, token)
            uow.commit()
        return found

    async def download(request: Request):
        ctx = request.state.tenant_context
        if EXPORT_SCOPE not in ctx.scopes:
            return JSONResponse(
                {"error": {"code": "ACCESS_DENIED", "message": "Permission « haccp.export » requise."}},
                status_code=403,
            )
        try:
            found = await run_in_threadpool(_download, ctx, request.path_params["token"])
        except Exception:  # noqa: BLE001
            log.error("export download failed", exc_info=True)
            metrics.record_database_error("unavailable")
            return JSONResponse(
                {"error": {"code": "DATABASE_UNAVAILABLE", "message": "Service indisponible."}},
                status_code=503, headers={"Retry-After": "5"},
            )
        if found is None:
            return JSONResponse({"error": {"message": NOT_FOUND_TEXT}}, status_code=404)
        return Response(
            found["content"], media_type=found["media_type"],
            headers={"Cache-Control": "no-store", "Content-Disposition": "attachment",
                     "X-Content-Type-Options": "nosniff"},
        )

    @asynccontextmanager
    async def lifespan(_app):
        async with manager.run():
            yield

    routes = [
        Route("/mcp", endpoint=McpEndpoint()),
        # RFC 9728 section 3.1: the resource path is appended to the well-known segment,
        # e.g. /.well-known/oauth-protected-resource/admin/ai-haccp/mcp for a public MCP URL
        # behind a path prefix. The legacy short forms stay available.
        *[Route(path, resource_metadata, methods=["GET"]) for path in urls.metadata_paths],
        Route("/health", health, methods=["GET"]),
        Route("/ready", ready, methods=["GET"]),
        Route("/metrics", metrics_route, methods=["GET"]),
        Route("/exports/{token}", download, methods=["GET"]),
    ]
    middleware = [
        # Outermost, so 401 and 429 answers carry CORS headers for allowed origins.
        Middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "Accept", "Mcp-Protocol-Version"],
            expose_headers=["WWW-Authenticate", "Retry-After"],
            allow_credentials=False,
        ),
        Middleware(
            AuthMiddleware,
            authenticator=authenticator,
            public_base_url=base,
            resource_metadata_url=urls.resource_metadata_url,
            protected_prefixes=("/mcp", "/exports"),
        ),
    ]
    app = Starlette(routes=routes, middleware=middleware, lifespan=lifespan)
    app.state.dispatcher = dispatcher
    return app
