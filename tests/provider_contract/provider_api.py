"""Adapter interface the contract tests use to talk to an Identity_Provider.

Implement `ProviderAdapter` for each provider under test. The tests only use
these methods, so the same tests run against the in-memory reference provider,
the stub (task 7.1) and the Agentic AI Platform.
"""
from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from html import unescape


class ProvisioningUnavailable(Exception):
    """The provider has no way to seed apps, users or suspensions."""


@dataclass
class AuthResult:
    status: int
    redirected: bool  # True when the provider returned the auto-submit form
    token: str | None
    state: str | None


class ProviderAdapter:
    def register_app(self, app_id: str, credential: str, return_uris: list[str]) -> None:
        raise NotImplementedError

    def add_user(self, sub: str) -> None:
        raise NotImplementedError

    def suspend_user(self, sub: str) -> None:
        raise NotImplementedError

    def authorize(self, app_id, redirect_uri, state, sub) -> AuthResult:
        """Run GET /sso/auth as the already-authenticated user `sub`."""
        raise NotImplementedError

    def validate(self, token: str, app_id: str, credential: str) -> dict:
        """Run POST /sso/validate and return the decoded JSON body."""
        raise NotImplementedError


_INPUT = re.compile(r'<input[^>]*name="(token|state)"[^>]*value="([^"]*)"', re.I)


class HttpProvider(ProviderAdapter):
    """Talks to a real provider at `base_url`.

    `/sso/auth` and `/sso/validate` are implemented per the contract. Seeding
    (apps, users, suspension) and logging in as `sub` are provider specific:
    subclass and override `login_headers` and the three provisioning methods
    for the target provider. Until then the tests that need them are skipped.
    """

    def __init__(self, base_url: str):
        self.base = base_url.rstrip("/")

    def login_headers(self, sub: str) -> dict:
        raise ProvisioningUnavailable("login_headers not implemented for this provider")

    def register_app(self, app_id, credential, return_uris):
        raise ProvisioningUnavailable("register_app not implemented")

    def add_user(self, sub):
        raise ProvisioningUnavailable("add_user not implemented")

    def suspend_user(self, sub):
        raise ProvisioningUnavailable("suspend_user not implemented")

    def authorize(self, app_id, redirect_uri, state, sub) -> AuthResult:
        query = {"redirect_uri": redirect_uri, "state": state}
        if app_id:
            query["app_id"] = app_id
        req = urllib.request.Request(
            f"{self.base}/sso/auth?{urllib.parse.urlencode(query)}",
            headers=self.login_headers(sub),
        )

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):  # a 3xx counts as a redirect
                return None

        opener = urllib.request.build_opener(_NoRedirect)
        try:
            resp = opener.open(req, timeout=10)
            status, body = resp.status, resp.read().decode()
        except urllib.error.HTTPError as err:
            return AuthResult(err.code, 300 <= err.code < 400, None, None)
        fields = {k.lower(): unescape(v) for k, v in _INPUT.findall(body)}
        return AuthResult(status, "token" in fields, fields.get("token"), fields.get("state"))

    def validate(self, token, app_id, credential) -> dict:
        req = urllib.request.Request(
            f"{self.base}/sso/validate",
            data=json.dumps({"token": token, "app_id": app_id}).encode(),
            headers={
                "Authorization": f"Bearer {credential}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as err:
            if err.code in (401, 403):
                return {"valid": False}
            raise
