"""Compliance evaluation and active temperature-policy resolution (Req 9, 11.8, 14.3, 14.5, 22.3).

No limit is hardcoded here. Limits come only from `temperature_policies` rows with
`status = 'confirmed'`. This module never reads `user_temperature_ranges` or `configuration`.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Iterable, Mapping, Optional

from sqlalchemy import text

from .errors import ErrorCode, ServiceError

__all__ = [
    "ACTIVE_POLICY_SQL",
    "ActivePolicy",
    "Evaluation",
    "evaluate_policy",
    "evaluate_range",
    "resolve_active_policy",
    "select_active_policy",
]

_TWO_PLACES = Decimal("0.01")


@dataclass(frozen=True)
class Evaluation:
    compliant: bool
    deviation: Decimal            # 0 when in range, else positive distance to the violated limit
    violated_limit: Optional[str]  # "min", "max" or None


@dataclass(frozen=True)
class ActivePolicy:
    id: Optional[int]
    equipment_id: Optional[int]
    version: int
    min_c: Optional[Decimal]
    max_c: Optional[Decimal]


def _dec(value: Any) -> Optional[Decimal]:
    if value is None:
        return None
    return value if isinstance(value, Decimal) else Decimal(str(value))


def evaluate_range(value: Decimal, lo: Optional[Decimal], hi: Optional[Decimal]) -> Evaluation:
    """Inclusive range check. A missing limit is unbounded. No limit at all is an error.

    An out-of-range value is a normal result, never an error (Req 11.8, 22.3).
    """
    lo, hi = _dec(lo), _dec(hi)
    if lo is None and hi is None:
        raise ServiceError(ErrorCode.MISSING_CONFIGURATION, details={"threshold": "temperature"})
    value = _dec(value)
    if lo is not None and value < lo:
        return Evaluation(False, (lo - value).quantize(_TWO_PLACES), "min")
    if hi is not None and value > hi:
        return Evaluation(False, (value - hi).quantize(_TWO_PLACES), "max")
    return Evaluation(True, Decimal("0"), None)


def evaluate_policy(value: Decimal, policy: ActivePolicy) -> Evaluation:
    return evaluate_range(value, policy.min_c, policy.max_c)


# Only confirmed versions count; the highest version is the active one (design: Data models).
ACTIVE_POLICY_SQL = text(
    "SELECT id, equipment_id, version, min_c, max_c "
    "FROM temperature_policies "
    "WHERE equipment_id = :equipment_id AND status = 'confirmed' "
    "ORDER BY version DESC LIMIT 1"
)


def select_active_policy(rows: Iterable[Mapping[str, Any]]) -> Optional[ActivePolicy]:
    """Pure resolution: highest version among rows whose status is 'confirmed'."""
    best = None
    for r in rows:
        if r.get("status") != "confirmed":
            continue
        if best is None or r["version"] > best["version"]:
            best = r
    if best is None:
        return None
    return ActivePolicy(
        id=best.get("id"),
        equipment_id=best.get("equipment_id"),
        version=int(best["version"]),
        min_c=_dec(best.get("min_c")),
        max_c=_dec(best.get("max_c")),
    )


def resolve_active_policy(uow, equipment_id: int) -> ActivePolicy:
    """Active confirmed policy of an equipment, or MISSING_CONFIGURATION (Req 9.2, 9.8)."""
    row = uow.execute(ACTIVE_POLICY_SQL, {"equipment_id": equipment_id}).mappings().first()
    if row is None:
        raise ServiceError(
            ErrorCode.MISSING_CONFIGURATION,
            details={"reason": "NO_CONFIRMED_POLICY", "threshold": "temperature"},
        )
    policy = select_active_policy([{**dict(row), "status": "confirmed"}])
    if policy.min_c is None and policy.max_c is None:
        raise ServiceError(ErrorCode.MISSING_CONFIGURATION, details={"threshold": "temperature"})
    return policy
