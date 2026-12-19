"""Tenant context, roles, and the role/scope permission matrix (Req 6, 2.9)."""
from __future__ import annotations

import enum
import uuid
from dataclasses import dataclass, field
from typing import Iterable, Optional

from .errors import ErrorCode, ServiceError


class Role(str, enum.Enum):
    OPERATOR = "operator"
    MANAGER = "manager"
    CLIENT_ADMIN = "client_admin"

    @property
    def rank(self) -> int:
        return _RANK[self]


_RANK = {Role.OPERATOR: 1, Role.MANAGER: 2, Role.CLIENT_ADMIN: 3}

ALL_ROLES = frozenset(Role)
MANAGERS = frozenset({Role.MANAGER, Role.CLIENT_ADMIN})
ADMINS = frozenset({Role.CLIENT_ADMIN})

SCOPES = frozenset(
    {
        "haccp.profile.read",
        "haccp.config.read",
        "haccp.config.write",
        "haccp.records.read",
        "haccp.records.write",
        "haccp.incidents.read",
        "haccp.incidents.write",
        "haccp.records.correct",
        "haccp.export",
        "haccp.audit.read",
    }
)


@dataclass(frozen=True)
class Membership:
    """Role of a user for one establishment, or tenant-wide when establishment_id is None."""

    role: Role
    establishment_id: Optional[int] = None
    can_export: bool = False


# Account role (users.role, set on the /admin/users page) -> HACCP role granted by default.
LEGACY_ROLE_TO_HACCP = {
    "admin": Role.CLIENT_ADMIN,
    "manager": Role.MANAGER,
    "user": Role.OPERATOR,
}


def default_memberships(legacy_role: Optional[str]) -> tuple:
    """Tenant-wide membership for a user who has no membership row at all.

    A user whose memberships were all revoked (rows exist, inactive) gets nothing here:
    only a user who was never given any falls back to the account role.
    """
    role = LEGACY_ROLE_TO_HACCP.get(legacy_role or "", Role.OPERATOR)
    return (Membership(role=role, establishment_id=None),)


@dataclass(frozen=True)
class Permission:
    scope: str
    roles: frozenset  # roles allowed without further conditions
    operator_needs_export: bool = False  # export_register rule (Req 6.8)


# Tool -> (scope, roles). Mirrors the table in the design, "Authorization: scope and role".
PERMISSIONS: dict[str, Permission] = {
    "get_user_context": Permission("haccp.profile.read", ALL_ROLES),
    "list_establishments": Permission("haccp.profile.read", ALL_ROLES),
    "create_establishment": Permission("haccp.config.write", ADMINS),
    "get_establishment_config": Permission("haccp.config.read", ALL_ROLES),
    "configure_establishment": Permission("haccp.config.write", MANAGERS),
    "list_equipment": Permission("haccp.config.read", ALL_ROLES),
    "register_equipment": Permission("haccp.config.write", MANAGERS),
    "update_equipment": Permission("haccp.config.write", MANAGERS),
    "list_cleaning_zones": Permission("haccp.config.read", ALL_ROLES),
    "configure_cleaning_zone": Permission("haccp.config.write", MANAGERS),
    "record_temperatures": Permission("haccp.records.write", ALL_ROLES),
    "record_cleaning": Permission("haccp.records.write", ALL_ROLES),
    "list_temperature_records": Permission("haccp.records.read", ALL_ROLES),
    "list_cleaning_records": Permission("haccp.records.read", ALL_ROLES),
    "list_incidents": Permission("haccp.incidents.read", ALL_ROLES),
    "record_corrective_action": Permission("haccp.incidents.write", ALL_ROLES),
    "close_incident": Permission("haccp.incidents.write", MANAGERS),
    "get_daily_status": Permission("haccp.records.read", ALL_ROLES),
    "get_missing_controls": Permission("haccp.records.read", ALL_ROLES),
    "correct_record": Permission("haccp.records.correct", MANAGERS),
    "export_register": Permission("haccp.export", ALL_ROLES, operator_needs_export=True),
    "get_audit_history": Permission("haccp.audit.read", MANAGERS),
}

# configure_establishment sections that need Client_Admin instead of Manager.
ADMIN_ONLY_SECTIONS = frozenset({"operators"})


def _new_request_id() -> str:
    return uuid.uuid4().hex


@dataclass(frozen=True)
class TenantContext:
    user_id: int
    organization_id: int
    memberships: tuple = ()
    scopes: frozenset = frozenset()
    grant_id: Optional[str] = None  # None for legacy REST sessions
    request_id: str = field(default_factory=_new_request_id)
    # All establishment ids of the tenant. Needed to expand tenant-wide memberships.
    tenant_establishment_ids: frozenset = frozenset()

    def establishment_ids(self) -> frozenset:
        """Establishments the caller may access (value of app.establishment_ids)."""
        ids: set = set()
        for m in self.memberships:
            if m.establishment_id is None:
                ids |= set(self.tenant_establishment_ids)
            elif m.establishment_id in self.tenant_establishment_ids:
                ids.add(m.establishment_id)
        return frozenset(ids)

    def memberships_for(self, establishment_id: int) -> list:
        return [
            m
            for m in self.memberships
            if m.establishment_id is None or m.establishment_id == establishment_id
        ]

    def role_for(self, establishment_id: int) -> Optional[Role]:
        """Highest role the caller holds for the establishment, or None."""
        if establishment_id not in self.establishment_ids():
            return None
        ms = self.memberships_for(establishment_id)
        return max((m.role for m in ms), key=lambda r: r.rank) if ms else None

    def can_export_for(self, establishment_id: int) -> bool:
        return any(m.can_export for m in self.memberships_for(establishment_id))


def _denied(reason: str, **details) -> ServiceError:
    return ServiceError(ErrorCode.ACCESS_DENIED, details={"reason": reason, **details})


def check_permission(
    ctx: TenantContext,
    tool: str,
    establishment_id: int,
    *,
    sections: Iterable[str] = (),
) -> Role:
    """Check scope, then establishment membership, then role. Return the effective role.

    Raises ACCESS_DENIED on any failure (Req 6.3, 6.10, 2.2).
    """
    perm = PERMISSIONS.get(tool)
    if perm is None:
        raise _denied("UNKNOWN_TOOL")
    if perm.scope not in ctx.scopes:
        raise ServiceError(
            ErrorCode.ACCESS_DENIED,
            f"Accès refusé : la permission « {perm.scope} » est requise.",
            {"reason": "SCOPE_MISSING", "scope": perm.scope},
        )
    role = ctx.role_for(establishment_id)
    if role is None:
        raise _denied("RESOURCE_NOT_ACCESSIBLE")

    allowed = role in perm.roles
    if perm.operator_needs_export and role is Role.OPERATOR:
        allowed = ctx.can_export_for(establishment_id)
    if tool == "configure_establishment" and set(sections) & ADMIN_ONLY_SECTIONS:
        allowed = allowed and role is Role.CLIENT_ADMIN
    if not allowed:
        raise _denied("ROLE_NOT_PERMITTED")
    return role
