"""ASGI entry point of the ``auth`` service (task 6.4).

Run with ``uvicorn oauth.app:create_app --factory --port 8002`` from ``src/backend``.

Configuration (environment):
  DATABASE_URL_AUTH     connection string of the ``haccp_auth`` role (required)
  PUBLIC_BASE_URL, OAUTH_SIGNING_KEYS, OAUTH_COOKIE_SECRET, OAUTH_PREREGISTERED_CLIENTS,
  OAUTH_DCR_ENABLED, SSO_PROVIDER_URL, LOGIN_MAX_FAILURES_PER_*  (see .env.example)
  CORS_ALLOWED_ORIGINS  comma-separated origins. Empty means no cross-origin access.
                        A wildcard is refused (Req 23.7).
"""
import logging
import os
from typing import Optional

import sqlalchemy as sa
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from .account import build_account_router
from .audit import AuthAuditor
from .clients import seed_preregistered_clients
from .login import LoginController, LoginSettings
from .routes import build_router
from .service import OAuthService
from .settings import OAuthSettings, SettingsError
from .tokens import TokenService

log = logging.getLogger(__name__)

AUTH_DATABASE_ENV = "DATABASE_URL_AUTH"


def parse_cors_origins(raw: Optional[str]) -> list:
    """Origins from CORS_ALLOWED_ORIGINS. A wildcard or a malformed origin is refused."""
    origins = []
    for item in (raw or "").split(","):
        origin = item.strip().rstrip("/")
        if not origin:
            continue
        if "*" in origin:
            raise SettingsError("CORS_ALLOWED_ORIGINS must list explicit origins, not a wildcard")
        if not origin.startswith(("https://", "http://")) or origin.count("/") != 2:
            raise SettingsError("CORS_ALLOWED_ORIGINS entries must look like https://host[:port]")
        origins.append(origin)
    return origins


def auth_engine_from_env(environ=None):
    """Engine for the ``haccp_auth`` role. No fallback to another role's URL."""
    env = environ if environ is not None else os.environ
    url = (env.get(AUTH_DATABASE_ENV) or "").strip()
    if not url:
        raise SettingsError(f"{AUTH_DATABASE_ENV} is not set")
    return sa.create_engine(url, pool_pre_ping=True)


def create_app(environ=None, engine=None, tokens: Optional[TokenService] = None,
               sso_validator=None) -> FastAPI:
    env = environ if environ is not None else os.environ
    engine = engine if engine is not None else auth_engine_from_env(env)
    settings = OAuthSettings.from_env(env)
    tokens = tokens or TokenService.from_env(env)
    auditor = AuthAuditor(engine)
    service = OAuthService(engine, settings, tokens, audit=auditor)
    login = LoginController(service, LoginSettings.from_env(env),
                            sso_validator=sso_validator, audit=auditor)
    seed_preregistered_clients(engine, settings.preregistered_clients)

    app = FastAPI(title="AI-HACCP auth", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=parse_cors_origins(env.get("CORS_ALLOWED_ORIGINS")),
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type"],
        allow_credentials=False,
    )
    app.include_router(build_router(service, login.begin_login))
    app.include_router(login.router())
    app.include_router(build_account_router(service))

    @app.get("/healthz", include_in_schema=False)
    async def healthz():
        return {"status": "ok"}

    app.state.oauth_service = service
    return app
