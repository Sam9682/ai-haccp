"""Audit events with a per-tenant SHA-256 hash chain (Req 19.1, 19.3, 19.4, 19.5, 19.6).

- `write_event` appends inside the caller's transaction (success path).
- `write_failure_event` appends in a second, independent transaction so a refused or
  failed write is still recorded after the first transaction rolled back.
- `details` is rebuilt from a per-action whitelist, so a password, code, or token cannot
  be copied in by accident.
- With AUDIT_HASH_CHAIN=true each tenant has a chain: appends are serialized by
  `pg_advisory_xact_lock`, `seq = last_seq + 1`, `prev_hash = last.hash`, and
  `hash = SHA256(prev_hash || canonical_json(event))`. This is tamper evidence, not
  tamper proof: only the external anchor reveals a rewrite of a whole chain (Req 19.7).
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Iterable, Mapping, Optional

from sqlalchemy import text

from .context import TenantContext
from .uow import UnitOfWork, unit_of_work

__all__ = [
    "ACTION_DETAIL_WHITELIST",
    "ChainVerification",
    "anchor_tenant",
    "build_details",
    "canonical_json",
    "chain_enabled",
    "compute_hash",
    "verify_chain",
    "verify_events",
    "write_event",
    "write_failure_event",
]

log = logging.getLogger(__name__)

# Keys allowed in `details`, per action. An unknown action stores no details.
# No key here may carry a credential (password, code, token, secret).
ACTION_DETAIL_WHITELIST: Mapping[str, frozenset] = {
    "record_temperatures": frozenset(
        {"count", "recorded_count", "skipped_count", "non_compliant_count", "measured_date",
         "incident_count", "error_code", "reason"}),
    "record_cleaning": frozenset({"result", "measured_date", "incident_created", "error_code", "reason"}),
    "correct_record": frozenset({"record_type", "reason_given", "error_code", "reason"}),
    "record_corrective_action": frozenset({"has_product_disposition", "error_code", "reason"}),
    "close_incident": frozenset({"missing", "error_code", "reason"}),
    "create_establishment": frozenset({"error_code", "reason"}),
    "configure_establishment": frozenset({"sections", "error_code", "reason"}),
    "register_equipment": frozenset({"error_code", "reason"}),
    "update_equipment": frozenset({"fields", "error_code", "reason"}),
    "configure_cleaning_zone": frozenset({"error_code", "reason"}),
    "confirm_legacy_ranges": frozenset({"categories", "error_code", "reason"}),
    "export_register": frozenset(
        {"register_type", "format", "period_from", "period_to", "row_count", "error_code", "reason"}),
    "get_audit_history": frozenset({"error_code", "reason"}),
    # OAuth and login events (Req 19.3). Never the code, token, or password itself.
    "oauth.authorize": frozenset({"client_id", "scopes", "error_code", "reason"}),
    "oauth.token_exchange": frozenset({"client_id", "grant_id", "error_code", "reason"}),
    "oauth.refresh": frozenset({"client_id", "grant_id", "error_code", "reason"}),
    "oauth.revoke": frozenset({"client_id", "grant_id", "error_code", "reason"}),
    "login.failed": frozenset({"reason", "source"}),
    "login.succeeded": frozenset({"source"}),
    "sso_login_succeeded": frozenset({"sub", "amr", "source"}),
    "sso_login_refused": frozenset({"reason", "source"}),
    "sso_link_created": frozenset({"linked_user_id", "provider"}),
    "sso_link_removed": frozenset({"linked_user_id", "provider"}),
}

_FORBIDDEN_FRAGMENTS = ("password", "passwd", "secret", "token", "code_verifier", "authorization")
_FORBIDDEN_EXACT = frozenset({"code"})


def _key_is_forbidden(key: str) -> bool:
    k = key.lower()
    return k in _FORBIDDEN_EXACT or any(f in k for f in _FORBIDDEN_FRAGMENTS)


def build_details(action: str, details: Optional[Mapping[str, Any]]) -> dict:
    """Keep only whitelisted keys for `action` (and never a credential-looking key)."""
    allowed = ACTION_DETAIL_WHITELIST.get(action, frozenset())
    if not details:
        return {}
    return {
        k: v for k, v in details.items()
        if k in allowed and not _key_is_forbidden(k)
    }


# --------------------------------------------------------------------------- hashing

_HASHED_FIELDS = (
    "organization_id", "establishment_id", "seq", "actor_user_id", "client_id", "action",
    "resource_type", "resource_id", "request_id", "result", "details", "occurred_at",
)


def _iso_utc(value: Any) -> Any:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc).isoformat(timespec="microseconds")
    return value


def canonical_json(event: Mapping[str, Any]) -> str:
    """Deterministic JSON of the hashed fields: sorted keys, no spaces, UTF-8 characters kept."""
    body = {name: _iso_utc(event.get(name)) for name in _HASHED_FIELDS}
    return json.dumps(body, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def compute_hash(prev_hash: Optional[str], event: Mapping[str, Any]) -> str:
    """SHA-256 over `prev_hash || canonical_json(event)` as lower-case hex."""
    data = (prev_hash or "") + canonical_json(event)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def chain_enabled(environ: Optional[Mapping[str, str]] = None) -> bool:
    env = os.environ if environ is None else environ
    return str(env.get("AUDIT_HASH_CHAIN", "true")).strip().lower() in {"1", "true", "yes", "on"}


def _lock_key(organization_id: int) -> int:
    """Signed 64-bit advisory lock key derived from (tenant, 'audit')."""
    digest = hashlib.sha256(f"{int(organization_id)}:audit".encode()).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


# --------------------------------------------------------------------------- writing

def write_event(
    uow: UnitOfWork,
    ctx: TenantContext,
    action: str,
    *,
    result: str,
    resource_type: Optional[str] = None,
    resource_id: Optional[Any] = None,
    establishment_id: Optional[int] = None,
    client_id: Optional[str] = None,
    details: Optional[Mapping[str, Any]] = None,
    chain: Optional[bool] = None,
    now: Optional[datetime] = None,
) -> dict:
    """Append one audit event inside `uow`'s transaction and return it as a dict."""
    org = ctx.organization_id
    use_chain = chain_enabled() if chain is None else chain
    occurred_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    event: dict[str, Any] = {
        "organization_id": org,
        "establishment_id": establishment_id,
        "seq": 0,
        "actor_user_id": ctx.user_id,
        "client_id": client_id,
        "action": action,
        "resource_type": resource_type,
        "resource_id": None if resource_id is None else str(resource_id),
        "request_id": ctx.request_id,
        "result": result,
        "details": build_details(action, details),
        "occurred_at": occurred_at,
        "prev_hash": None,
        "hash": None,
    }
    if org is not None:
        uow.execute("SELECT pg_advisory_xact_lock(:k)", {"k": _lock_key(org)})
        last = uow.execute(
            "SELECT seq, hash FROM audit_events WHERE organization_id = :o "
            "ORDER BY seq DESC LIMIT 1",
            {"o": org},
        ).first()
        event["seq"] = (last[0] if last else 0) + 1
        if use_chain:
            event["prev_hash"] = last[1] if last and last[1] else None
            event["hash"] = compute_hash(event["prev_hash"], event)
    uow.execute(
        text(
            "INSERT INTO audit_events (organization_id, establishment_id, seq, actor_user_id, "
            "client_id, action, resource_type, resource_id, request_id, result, details, "
            "occurred_at, prev_hash, hash) VALUES (:organization_id, :establishment_id, :seq, "
            ":actor_user_id, :client_id, :action, :resource_type, :resource_id, :request_id, "
            ":result, CAST(:details AS jsonb), :occurred_at, :prev_hash, :hash)"
        ),
        {**event, "details": json.dumps(event["details"], sort_keys=True, ensure_ascii=False)},
    )
    return event


def write_failure_event(ctx: TenantContext, action: str, **kwargs: Any) -> bool:
    """Record a refused or failed call in its own transaction (the caller's one rolled back).

    Never raises: an audit problem must not hide the original error. Returns True when
    the event was committed.
    """
    kwargs.setdefault("result", "failure")
    try:
        with unit_of_work(ctx) as uow:
            write_event(uow, ctx, action, **kwargs)
            uow.commit()
        return True
    except Exception:  # noqa: BLE001
        log.exception("audit failure-path write failed for action %s", action)
        return False


# --------------------------------------------------------------------------- verification

@dataclass(frozen=True)
class ChainVerification:
    ok: bool
    checked: int
    first_break_seq: Optional[int] = None
    reason: Optional[str] = None


def verify_events(events: Iterable[Mapping[str, Any]]) -> ChainVerification:
    """Recompute a chain given in `seq` order (starting at 1). Report the first break."""
    prev_hash: Optional[str] = None
    expected_seq = 1
    checked = 0
    for ev in events:
        seq = ev.get("seq")
        if seq != expected_seq:
            return ChainVerification(False, checked, seq if seq is not None else expected_seq,
                                     "seq_gap_or_reorder")
        if (ev.get("prev_hash") or None) != prev_hash:
            return ChainVerification(False, checked, seq, "prev_hash_mismatch")
        if compute_hash(prev_hash, ev) != ev.get("hash"):
            return ChainVerification(False, checked, seq, "hash_mismatch")
        prev_hash = ev["hash"]
        expected_seq += 1
        checked += 1
    return ChainVerification(True, checked)


def verify_chain(uow: UnitOfWork, organization_id: int) -> ChainVerification:
    """Recompute the tenant's chain from the database and report the first break."""
    rows = uow.execute(
        "SELECT organization_id, establishment_id, seq, actor_user_id, client_id, action, "
        "resource_type, resource_id, request_id, result, details, occurred_at, prev_hash, hash "
        "FROM audit_events WHERE organization_id = :o ORDER BY seq, id",
        {"o": organization_id},
    ).mappings()
    return verify_events(dict(r) for r in rows)


# --------------------------------------------------------------------------- external anchor

_last_anchored: dict[int, int] = {}


def _http_post_json(url: str, payload: dict, timeout: float = 5.0) -> None:
    import urllib.request

    req = urllib.request.Request(
        url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - operator-set URL
        if resp.status >= 300:
            raise RuntimeError(f"anchor endpoint answered {resp.status}")


def anchor_tenant(
    uow: UnitOfWork,
    organization_id: int,
    *,
    url: Optional[str] = None,
    poster: Callable[[str, dict], None] = _http_post_json,
    on_failure: Optional[Callable[[], None]] = None,
) -> bool:
    """Post the latest `(tenant, seq, hash)` to AUDIT_ANCHOR_URL. For a scheduled job.

    Returns True when a new anchor was posted. Does nothing when no URL is set or nothing
    is new. A failure calls `on_failure` (the metric) and returns False so the next run
    retries. It never raises and never blocks audit writes (Req 19.6).
    """
    url = url or os.getenv("AUDIT_ANCHOR_URL")
    if not url:
        return False
    try:
        row = uow.execute(
            "SELECT seq, hash FROM audit_events WHERE organization_id = :o AND hash IS NOT NULL "
            "ORDER BY seq DESC LIMIT 1",
            {"o": organization_id},
        ).first()
        if not row or _last_anchored.get(organization_id) == row[0]:
            return False
        poster(url, {"organization_id": organization_id, "seq": row[0], "hash": row[1]})
        _last_anchored[organization_id] = row[0]
        return True
    except Exception:  # noqa: BLE001
        log.warning("audit anchor post failed for tenant %s", organization_id, exc_info=True)
        if on_failure:
            try:
                on_failure()
            except Exception:  # noqa: BLE001
                pass
        return False
