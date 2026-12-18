"""Audit events of the authorization server (Req 19.3, 19.4).

``AuthAuditor`` is the ``audit(action, details)`` callback of ``LoginController``
and ``OAuthService``. It maps the action to a name known to the whitelist of
``services.audit`` and stores only the whitelisted ``details`` (client id, scopes,
reason, error code). Passwords, codes, and tokens cannot reach the table, even
when a caller passes them by mistake.

``user_id`` and ``organization_id`` in ``details`` become the actor and tenant
columns. They are not stored in ``details``.

On PostgreSQL an event of a known tenant is appended by ``write_event`` (advisory
lock, ``seq``, hash chain) in its own transaction. An event without a tenant, such
as a failed login for an unknown user, is a plain insert with ``seq = 0``.
Other dialects (the SQLite test database) always use the plain insert.
"""
import logging
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

import sqlalchemy as sa

from services.audit import build_details

from .store import audit_events

log = logging.getLogger(__name__)

# Action names used by LoginController, mapped to (audited action, result, reason).
_LOGIN_ACTIONS = {
    "login_failed": ("login.failed", "failure", None),
    "login_blocked": ("login.failed", "failure", "throttled"),
    "login_succeeded": ("login.succeeded", "success", None),
    "sso_login_succeeded": ("sso_login_succeeded", "success", None),
    "sso_login_refused": ("sso_login_refused", "failure", None),
    "authorization_granted": ("oauth.authorize", "success", None),
    "authorization_denied": ("oauth.authorize", "failure", "access_denied"),
}

_RESOURCE_TYPE = {"oauth.authorize": "oauth_grant", "oauth.token_exchange": "oauth_grant",
                  "oauth.refresh": "oauth_grant", "oauth.revoke": "oauth_grant"}


class AuthAuditor:
    def __init__(self, engine, clock=lambda: datetime.now(timezone.utc)):
        self.engine = engine
        self._clock = clock

    def __call__(self, action: str, details: Optional[Mapping[str, Any]] = None) -> None:
        details = dict(details or {})
        result = details.pop("result", None)
        if action in _LOGIN_ACTIONS:
            action, default_result, reason = _LOGIN_ACTIONS[action]
            result = result or default_result
            if reason and "reason" not in details:
                details["reason"] = reason
            if action == "login.failed" and "reason" not in details:
                details["reason"] = f"invalid_credentials_{details.get('method', 'password')}"
        result = result or "success"
        user_id = details.pop("user_id", None)
        organization_id = details.pop("organization_id", None)
        client_id = details.get("client_id")
        grant_id = details.get("grant_id")
        if "scopes" in details and isinstance(details["scopes"], (list, tuple)):
            details["scopes"] = list(details["scopes"])
        event = {
            "organization_id": organization_id,
            "actor_user_id": user_id,
            "client_id": str(client_id)[:255] if client_id else None,
            "action": action,
            "resource_type": _RESOURCE_TYPE.get(action),
            "resource_id": str(grant_id)[:100] if grant_id is not None else None,
            "result": result,
            "details": build_details(action, details),
        }
        if organization_id is not None and user_id is not None and self._is_postgres():
            self._write_chained(event)
        else:
            self._insert(event)

    def _is_postgres(self) -> bool:
        return self.engine.dialect.name == "postgresql"

    def _write_chained(self, event: dict) -> None:
        from services.audit import write_event
        from services.context import TenantContext
        from services.uow import unit_of_work

        ctx = TenantContext(user_id=event["actor_user_id"],
                            organization_id=event["organization_id"])
        with unit_of_work(ctx, engine=self.engine) as uow:
            write_event(
                uow, ctx, event["action"], result=event["result"],
                resource_type=event["resource_type"], resource_id=event["resource_id"],
                client_id=event["client_id"], details=event["details"], now=self._clock())
            uow.commit()

    def _insert(self, event: dict) -> None:
        with self.engine.begin() as conn:
            seq = 0
            if event["organization_id"] is not None and not self._is_postgres():
                seq = (conn.execute(
                    sa.select(sa.func.coalesce(sa.func.max(audit_events.c.seq), 0))
                    .where(audit_events.c.organization_id == event["organization_id"])
                ).scalar() or 0) + 1
            conn.execute(audit_events.insert().values(
                **event, seq=seq, occurred_at=self._clock()))
