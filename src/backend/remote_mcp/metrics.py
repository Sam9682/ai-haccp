"""Prometheus metrics for the remote MCP server (Req 24.4, 24.9, 24.10, 26.1).

All label values come from closed sets. Anything outside a set is mapped to a
fixed fallback, so an operator id, tenant id, or other personal data can never
become a label value. Each container runs one worker, so the default
single-process registry is enough.
"""
from __future__ import annotations

import hmac
import os
from typing import Iterable, Optional

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)

REGISTRY = CollectorRegistry()

OUTCOMES = frozenset({"ok", "tool_error", "protocol_error", "denied"})
DB_ERROR_KINDS = frozenset({"unavailable", "persistence_unknown", "other"})
AUTH_FAILURE_REASONS = frozenset({
    "invalid_credentials", "invalid_token", "expired_token", "revoked_token",
    "wrong_audience", "invalid_signature", "missing_token", "locked",
    "rate_limited", "invalid_grant", "other",
})
REGISTER_TYPES = frozenset({
    "temperatures", "cleanings", "incidents", "corrective_actions",
    "modification_history",
})
EXPORT_FORMATS = frozenset({"csv", "json", "pdf"})
CLEANING_RESULTS = frozenset({"done", "not_done", "non_compliant", "other"})
RECORD_TYPES = frozenset({"temperature", "cleaning", "reception", "other"})

# Tool names are a closed set (the 22 registered tools). The registry calls
# set_known_tools() at startup; until then every tool maps to "unknown".
_known_tools: frozenset = frozenset()

# Includes 0.5 s so the 95th-percentile target can be read directly (Req 26.1).
DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)

mcp_requests = Counter(
    "haccp_mcp_requests_total", "MCP tool requests", ["tool", "outcome"],
    registry=REGISTRY,
)
mcp_request_duration = Histogram(
    "haccp_mcp_request_duration_seconds", "MCP tool request duration", ["tool"],
    buckets=DURATION_BUCKETS, registry=REGISTRY,
)
temperature_records = Counter(
    "haccp_temperature_records_total", "Temperature records written",
    ["compliant"], registry=REGISTRY,
)
cleaning_records = Counter(
    "haccp_cleaning_records_total", "Cleaning records written", ["result"],
    registry=REGISTRY,
)
non_compliance = Counter(
    "haccp_non_compliance_total", "Non-compliant records", ["record_type"],
    registry=REGISTRY,
)
open_incidents = Gauge(
    "haccp_open_incidents", "Open incidents (all tenants)", registry=REGISTRY,
)
database_errors = Counter(
    "haccp_database_errors_total", "Database errors", ["kind"], registry=REGISTRY,
)
authentication_failures = Counter(
    "haccp_authentication_failures_total", "Authentication failures", ["reason"],
    registry=REGISTRY,
)
export_requests = Counter(
    "haccp_export_requests_total", "Register export requests",
    ["register_type", "format"], registry=REGISTRY,
)
idempotency_hits = Counter(
    "haccp_idempotency_hits_total", "Idempotent replays served", registry=REGISTRY,
)


audit_anchor_failures = Counter(
    "haccp_audit_anchor_failures_total", "Failed audit anchor posts", registry=REGISTRY,
)
maintenance_failures = Counter(
    "haccp_maintenance_failures_total", "Failed maintenance jobs", ["job"], registry=REGISTRY,
)
MAINTENANCE_JOBS = frozenset({"idempotency_cleanup", "export_cleanup", "audit_anchor"})


def record_audit_anchor_failure() -> None:
    audit_anchor_failures.inc()


def record_maintenance_failure(job: str) -> None:
    maintenance_failures.labels(_pick(job, MAINTENANCE_JOBS, "idempotency_cleanup")).inc()


def set_known_tools(names: Iterable[str]) -> None:
    global _known_tools
    _known_tools = frozenset(names)


def _pick(value: object, allowed: frozenset, fallback: str) -> str:
    return value if isinstance(value, str) and value in allowed else fallback


def observe_request(tool: str, outcome: str, duration_seconds: Optional[float] = None) -> None:
    t = _pick(tool, _known_tools, "unknown")
    mcp_requests.labels(t, _pick(outcome, OUTCOMES, "protocol_error")).inc()
    if duration_seconds is not None:
        mcp_request_duration.labels(t).observe(max(0.0, duration_seconds))


def record_temperature(compliant: bool) -> None:
    temperature_records.labels("true" if compliant else "false").inc()


def record_cleaning(result: str) -> None:
    cleaning_records.labels(_pick(result, CLEANING_RESULTS, "other")).inc()


def record_non_compliance(record_type: str) -> None:
    non_compliance.labels(_pick(record_type, RECORD_TYPES, "other")).inc()


def record_database_error(kind: str) -> None:
    database_errors.labels(_pick(kind, DB_ERROR_KINDS, "other")).inc()


def record_auth_failure(reason: str) -> None:
    authentication_failures.labels(_pick(reason, AUTH_FAILURE_REASONS, "other")).inc()


def record_export(register_type: str, fmt: str) -> None:
    export_requests.labels(
        _pick(register_type, REGISTER_TYPES, "other"),
        _pick(fmt, EXPORT_FORMATS, "other"),
    ).inc()


def record_idempotency_hit() -> None:
    idempotency_hits.inc()


def set_open_incidents(count: int) -> None:
    open_incidents.set(max(0, int(count)))


def check_metrics_auth(authorization: Optional[str], token: Optional[str] = None) -> bool:
    """True only for `Authorization: Bearer <METRICS_TOKEN>`.

    Fails closed when METRICS_TOKEN is unset or empty. Constant-time compare.
    """
    expected = token if token is not None else os.environ.get("METRICS_TOKEN", "")
    if not expected or not authorization:
        return False
    scheme, _, presented = authorization.partition(" ")
    if scheme.lower() != "bearer" or not presented:
        return False
    return hmac.compare_digest(presented.strip().encode(), expected.encode())


def render_metrics() -> tuple[bytes, str]:
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST


async def metrics_endpoint(request):
    """Starlette handler for GET /metrics (401 without a valid bearer token)."""
    from starlette.responses import Response

    if not check_metrics_auth(request.headers.get("authorization")):
        return Response(
            "unauthorized", status_code=401,
            headers={"WWW-Authenticate": 'Bearer realm="metrics"'},
        )
    body, content_type = render_metrics()
    return Response(body, media_type=content_type)
