"""Stub Identity_Provider for SSO tests (task 7.1, Requirement 12.1).

Implements docs/sso-provider-contract.md:
  GET  /sso/auth      auto-submit HTML form POSTing token+state to the exact
                      registered return URI
  POST /sso/validate  Bearer app credential, app_id binding, single use,
                      suspension check, `sub` and `amr` in the result

Three ways to use it in tests:
  * `StubIdentityProvider` directly (pure Python, injectable clock);
  * `create_stub_app(provider)` returns a FastAPI app (use with TestClient);
  * `StubAdapter(provider)` plugs into tests/provider_contract (ProviderAdapter).

The already-authenticated user is passed to /sso/auth with the headers
`X-Stub-User: <sub>` and optionally `X-Stub-Amr: pwd,mfa` (default `pwd`).
Not for use outside tests.
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import sys
import time
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parent / "provider_contract"))

from provider_api import AuthResult, ProviderAdapter  # noqa: E402

try:  # module level so handler annotations resolve under `from __future__ import annotations`
    from fastapi import FastAPI, Request
    from fastapi.responses import HTMLResponse, JSONResponse
except ImportError:  # usable without FastAPI except for create_stub_app
    FastAPI = Request = HTMLResponse = JSONResponse = None

TICKET_TTL_SECONDS = 300
INVALID = {"valid": False}
USER_HEADER = "X-Stub-User"
AMR_HEADER = "X-Stub-Amr"


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def build_auth_form(redirect_uri: str, token: str, state: str) -> str:
    """Auto-submitting form; token and state only in the POST body."""
    return (
        "<!doctype html><html><body onload=\"document.forms[0].submit()\">"
        f'<form method="POST" action="{escape(redirect_uri, quote=True)}">'
        f'<input type="hidden" name="token" value="{escape(token, quote=True)}">'
        f'<input type="hidden" name="state" value="{escape(state, quote=True)}">'
        "<noscript><button type=\"submit\">Continue</button></noscript>"
        "</form></body></html>"
    )


@dataclass
class _Ticket:
    app_id: str
    sub: str
    amr: list
    expires_at: float
    consumed: bool = False


@dataclass
class StubIdentityProvider:
    clock: Callable[[], float] = time.time
    apps: dict = field(default_factory=dict)  # app_id -> (secret_hash, uris)
    users: dict = field(default_factory=dict)  # sub -> profile dict (+ "active")
    tickets: dict = field(default_factory=dict)  # sha256(token) -> _Ticket
    events: list = field(default_factory=list)

    # provisioning
    def register_app(self, app_id: str, credential: str, return_uris: list[str]) -> None:
        self.apps[app_id] = (_sha256(credential), tuple(return_uris))

    def add_user(self, sub: str, email: str | None = None,
                 first_name: str = "Test", last_name: str = "User") -> None:
        self.users[sub] = {
            "active": True,
            "email": email or f"{sub}@example.com",
            "first_name": first_name,
            "last_name": last_name,
        }

    def suspend_user(self, sub: str) -> None:
        self.users[sub]["active"] = False

    def delete_user(self, sub: str) -> None:
        self.users.pop(sub, None)

    def sign_out(self, sub: str) -> None:
        """Revoke all of the user's tickets for all applications."""
        for ticket in self.tickets.values():
            if ticket.sub == sub:
                ticket.consumed = True

    # protocol
    def issue_ticket(self, app_id: str, sub: str, amr: list[str]) -> str:
        token = secrets.token_urlsafe(32)
        # Earlier tickets are deliberately left untouched.
        self.tickets[_sha256(token)] = _Ticket(
            app_id, sub, list(amr), self.clock() + TICKET_TTL_SECONDS
        )
        self._event("sso_ticket_created", app_id, sub)
        return token

    def authorize(self, app_id, redirect_uri, state, sub, amr=("pwd",)):
        """Return (status, html or None, token or None). 4xx pages never redirect."""
        app = self.apps.get(app_id) if app_id else None
        if app is None or redirect_uri not in app[1]:  # exact match only
            return 400, "<html><body>Invalid application or return URI</body></html>", None
        user = self.users.get(sub) if sub else None
        if not user or not user["active"]:
            return 403, "<html><body>Not authenticated</body></html>", None
        token = self.issue_ticket(app_id, sub, list(amr))
        return 200, build_auth_form(redirect_uri, token, state or ""), token

    def validate(self, token, app_id, credential) -> dict:
        ticket = self.tickets.get(_sha256(token or ""))
        app = self.apps.get(app_id) if app_id else None
        if ticket is None or app is None:
            return self._reject(app_id, "unknown")
        if not hmac.compare_digest(app[0], _sha256(credential or "")):
            return self._reject(app_id, "credential")
        if ticket.app_id != app_id:
            return self._reject(app_id, "app_mismatch")
        if ticket.consumed:
            return self._reject(app_id, "consumed")
        if ticket.expires_at <= self.clock():
            return self._reject(app_id, "expired")
        user = self.users.get(ticket.sub)
        if not user or not user["active"]:
            return self._reject(app_id, "suspended")
        ticket.consumed = True  # single use; no await between check and set
        self._event("sso_ticket_consumed", app_id, ticket.sub)
        return {
            "valid": True,
            "user": {
                "sub": ticket.sub,
                "email": user["email"],
                "first_name": user["first_name"],
                "last_name": user["last_name"],
                "amr": list(ticket.amr),
                "expires_at": time.strftime(
                    "%Y-%m-%dT%H:%M:%SZ", time.gmtime(ticket.expires_at)
                ),
            },
        }

    def _reject(self, app_id, reason):
        self._event("sso_ticket_rejected", app_id, None, reason)
        return dict(INVALID)  # the reason is never returned to the caller

    def _event(self, name, app_id, sub, reason=None):
        self.events.append(
            {"event": name, "app_id": app_id, "sub": sub, "reason": reason, "ts": self.clock()}
        )


def create_stub_app(provider: StubIdentityProvider):
    """FastAPI app exposing /sso/auth and /sso/validate for `provider`."""
    app = FastAPI()
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}

    @app.get("/sso/auth")
    def sso_auth(request: Request, app_id: str = "", redirect_uri: str = "", state: str = ""):
        amr = [a.strip() for a in request.headers.get(AMR_HEADER, "pwd").split(",") if a.strip()]
        status, html, _ = provider.authorize(
            app_id, redirect_uri, state, request.headers.get(USER_HEADER), amr
        )
        return HTMLResponse(html, status_code=status, headers=headers)

    @app.post("/sso/validate")
    async def sso_validate(request: Request):
        auth = request.headers.get("authorization", "")
        credential = auth[7:] if auth.lower().startswith("bearer ") else ""
        try:
            body = await request.json()
        except Exception:
            body = None
        if not isinstance(body, dict):
            body = {}
        token, app_id = body.get("token"), body.get("app_id")
        if not isinstance(token, str) or not isinstance(app_id, str):
            return JSONResponse(dict(INVALID), headers=headers)
        return JSONResponse(provider.validate(token, app_id, credential), headers=headers)

    return app


class StubAdapter(ProviderAdapter):
    """ProviderAdapter over the in-process stub (for tests/provider_contract)."""

    def __init__(self, provider: StubIdentityProvider | None = None, amr=("pwd",)):
        self.provider = provider or StubIdentityProvider()
        self.amr = tuple(amr)

    def register_app(self, app_id, credential, return_uris):
        self.provider.register_app(app_id, credential, return_uris)

    def add_user(self, sub):
        self.provider.add_user(sub)

    def suspend_user(self, sub):
        self.provider.suspend_user(sub)

    def authorize(self, app_id, redirect_uri, state, sub) -> AuthResult:
        status, _html, token = self.provider.authorize(app_id, redirect_uri, state, sub, self.amr)
        return AuthResult(status, token is not None, token, state if token else None)

    def validate(self, token, app_id, credential) -> dict:
        return self.provider.validate(token, app_id, credential)
