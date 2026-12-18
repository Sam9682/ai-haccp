"""Minimal in-memory reference Identity_Provider. NOT the stub of task 7.1.

It exists only so the contract tests run in this repository before the real
stub or the Agentic AI Platform is available. It implements the behavior of
docs/sso-provider-contract.md and nothing else. Do not import it from
application code.
"""
from __future__ import annotations

import hashlib
import secrets
import time
from dataclasses import dataclass, field

from provider_api import AuthResult, ProviderAdapter

TICKET_TTL_SECONDS = 300


@dataclass
class _Ticket:
    app_id: str
    sub: str
    expires_at: float
    consumed: bool = False


@dataclass
class ReferenceProvider(ProviderAdapter):
    apps: dict = field(default_factory=dict)  # app_id -> (secret_hash, uris)
    users: dict = field(default_factory=dict)  # sub -> active
    tickets: dict = field(default_factory=dict)  # sha256(token) -> _Ticket

    @staticmethod
    def _hash(value: str) -> str:
        return hashlib.sha256(value.encode()).hexdigest()

    # provisioning
    def register_app(self, app_id, credential, return_uris):
        self.apps[app_id] = (self._hash(credential), tuple(return_uris))

    def add_user(self, sub):
        self.users[sub] = True

    def suspend_user(self, sub):
        self.users[sub] = False

    # protocol
    def authorize(self, app_id, redirect_uri, state, sub) -> AuthResult:
        app = self.apps.get(app_id) if app_id else None
        if app is None or redirect_uri not in app[1]:
            return AuthResult(status=400, redirected=False, token=None, state=None)
        if not self.users.get(sub):
            return AuthResult(status=403, redirected=False, token=None, state=None)
        token = secrets.token_urlsafe(32)
        # Earlier tickets are deliberately left untouched (Req 5.1, 5.2).
        self.tickets[self._hash(token)] = _Ticket(
            app_id, sub, time.time() + TICKET_TTL_SECONDS
        )
        return AuthResult(status=200, redirected=True, token=token, state=state)

    def validate(self, token, app_id, credential) -> dict:
        invalid = {"valid": False}
        ticket = self.tickets.get(self._hash(token))
        app = self.apps.get(app_id)
        if ticket is None or app is None:
            return invalid
        if ticket.app_id != app_id or app[0] != self._hash(credential):
            return invalid
        if ticket.consumed or ticket.expires_at <= time.time():
            return invalid
        if not self.users.get(ticket.sub):
            return invalid
        ticket.consumed = True
        return {
            "valid": True,
            "user": {"sub": ticket.sub, "amr": ["pwd"]},
        }
