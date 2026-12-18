"""Dispatch pipeline for `tools/call` and `tools/list` (Req 1.13, 2.1, 2.2, 2.8, 6.3, 6.4,
6.10, 7.3, 7.4, 7.5, 8.5, 8.7, 8.10, 19.8, 22.1, 22.2).

Order of the checks, each one stopping the call before any tool code runs:

1. tool lookup (unknown tool: JSON-RPC -32602),
2. scope check (ACCESS_DENIED naming the missing scope),
3. schema validation (JSON-RPC -32602 with `data.fields = [{path, problem}]`),
4. establishment resolution (argument, else the only permitted one, else
   ACCESS_DENIED / ESTABLISHMENT_REQUIRED listing the permitted establishments),
5. role check (`services.context.check_permission`),
6. handler run: read tools in a read-only `unit_of_work`, write tools through
   `run_idempotent`,
7. `structuredContent` plus a one-line French summary, usage logging, metrics.

Handler contract (tasks 7.5 to 7.7): `handler(uow, ctx, args, establishment_id) -> dict`.
`args` is the validated arguments with the resolved `establishment_id` filled in when the
tool takes one. Handlers are looked up through `ToolSpec.resolve_handler()`.

Failures:
- `ServiceError` becomes a tool result with `isError: true` and one of the ten codes.
- Connection failures (`DBAPIError`) become DATABASE_UNAVAILABLE.
- Anything else is logged on the server and returned as JSON-RPC -32603 with a fixed
  text. No stack trace, SQL, or internal id reaches the caller (Req 8.10).
- An id the caller cannot access and an id that does not exist give the same text
  (RESOURCE_NOT_ACCESSIBLE), so the response does not reveal which one it was (Req 2.8).
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import time
import uuid
from decimal import Decimal
from typing import Any, Callable, Optional

import jsonschema
from sqlalchemy.exc import DBAPIError

from services import idempotency as _idempotency
from services import uow as _uow
from services.context import ALL_ROLES, PERMISSIONS, TenantContext, check_permission
from services.errors import ErrorCode, ServiceError
from services.temperatures import mark_persisted

from . import metrics
from .registry import TOOL_REGISTRY, ToolSpec

log = logging.getLogger(__name__)

INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603
INTERNAL_ERROR_TEXT = "Erreur interne. Réessayez plus tard."
NOT_ACCESSIBLE = "RESOURCE_NOT_ACCESSIBLE"
ESTABLISHMENT_REQUIRED = "ESTABLISHMENT_REQUIRED"
NO_ESTABLISHMENT_MEMBERSHIP = "NO_ESTABLISHMENT_MEMBERSHIP"
# Denial reasons that describe the caller's own situation. They are safe to explain and
# get the correlation id and required scope. RESOURCE_NOT_ACCESSIBLE is deliberately absent:
# it must stay identical for "foreign" and "nonexistent" ids (Req 2.8).
_ACTIONABLE_REASONS = frozenset(
    {"SCOPE_MISSING", "ROLE_NOT_PERMITTED", NO_ESTABLISHMENT_MEMBERSHIP, ESTABLISHMENT_REQUIRED}
)


class JsonRpcError(Exception):
    """A protocol-level error (not a tool error). The transport turns it into a JSON-RPC error."""

    def __init__(self, code: int, message: str, data: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data

    def to_dict(self) -> dict:
        body: dict = {"code": self.code, "message": self.message}
        if self.data is not None:
            body["data"] = self.data
        return body


# --------------------------------------------------------------------------- schema validation

_PROBLEMS = {
    "type": "WRONG_TYPE",
    "enum": "INVALID_VALUE",
    "const": "INVALID_VALUE",
    "format": "INVALID_VALUE",
    "pattern": "INVALID_VALUE",
    "minLength": "TOO_SHORT",
    "maxLength": "TOO_LONG",
    "minimum": "TOO_SMALL",
    "maximum": "TOO_LARGE",
    "minItems": "TOO_FEW_ITEMS",
    "maxItems": "TOO_MANY_ITEMS",
}


def _path(parts) -> str:
    out = ""
    for p in parts:
        out += f"[{p}]" if isinstance(p, int) else (f".{p}" if out else str(p))
    return out


def validate_arguments(schema: dict, arguments: Any) -> list:
    """Return `[{path, problem}]` for every violation. Empty when valid.

    Problem codes are fixed words. The submitted values are never echoed.
    """
    fields: list = []
    validator = jsonschema.Draft202012Validator(schema)
    for err in sorted(validator.iter_errors(arguments), key=lambda e: [str(p) for p in e.absolute_path]):
        base = list(err.absolute_path)
        if err.validator == "required":
            for name in err.validator_value:
                if isinstance(err.instance, dict) and name not in err.instance:
                    fields.append({"path": _path(base + [name]), "problem": "REQUIRED"})
        elif err.validator == "additionalProperties":
            known = set((err.schema or {}).get("properties", {}))
            for name in sorted(k for k in err.instance if k not in known):
                fields.append({"path": _path(base + [name]), "problem": "UNKNOWN_FIELD"})
        else:
            fields.append(
                {"path": _path(base) or "(root)", "problem": _PROBLEMS.get(err.validator, "INVALID_VALUE")}
            )
    return fields


# --------------------------------------------------------------------------- helpers


def _json_default(value: Any) -> Any:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (_dt.datetime, _dt.date, _dt.time)):
        return value.isoformat()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (set, frozenset)):
        return sorted(value, key=str)
    raise TypeError(f"cannot serialise {type(value).__name__}")


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=_json_default, ensure_ascii=False))


def _accessible_error() -> ServiceError:
    return ServiceError(ErrorCode.ACCESS_DENIED, details={"reason": NOT_ACCESSIBLE})


def sanitize_error(err: ServiceError) -> ServiceError:
    """Make an inaccessible id and a nonexistent id indistinguishable (Req 2.8)."""
    if err.code is ErrorCode.ACCESS_DENIED and err.details.get("reason") == NOT_ACCESSIBLE:
        return _accessible_error()
    return err


def _error_result(err: ServiceError) -> dict:
    err = sanitize_error(err)
    return {
        "content": [{"type": "text", "text": err.message}],
        "structuredContent": _jsonable(err.to_dict()),
        "isError": True,
    }


def _db_error_kind(code: ErrorCode) -> Optional[str]:
    if code is ErrorCode.DATABASE_UNAVAILABLE:
        return "unavailable"
    if code is ErrorCode.PERSISTENCE_UNKNOWN:
        return "persistence_unknown"
    return None


def lookup_establishment_names(ctx: TenantContext, ids, engine=None) -> dict:
    """{id: name} for the given establishments. Empty on failure: names are optional."""
    wanted = sorted(int(i) for i in ids)
    if not wanted:
        return {}
    try:
        with _uow.unit_of_work(ctx, read_only=True, engine=engine) as uow:
            names: dict = {}
            for i in wanted:  # a few rows at most; avoids dialect-specific IN lists
                row = uow.execute(
                    "SELECT name FROM establishments WHERE id = :i AND organization_id = :o",
                    {"i": i, "o": ctx.organization_id},
                ).first()
                if row is not None:
                    names[i] = row[0]
            return names
    except Exception:  # noqa: BLE001
        log.warning("establishment name lookup failed", exc_info=True)
        return {}


def default_usage_logger(ctx: TenantContext, action_type: str, execution_time: float) -> None:
    """Write one `usage_logs` row through the existing `log_usage` (Req 19.8)."""
    from database import SessionLocal
    from pricing_utils import log_usage

    db = SessionLocal()
    try:
        log_usage(db, ctx.user_id, ctx.organization_id, action_type, execution_time=execution_time)
    finally:
        db.close()


# --------------------------------------------------------------------------- summaries


def summarize(spec: ToolSpec, result: dict) -> str:
    """One-line French summary (Req 7.5). Never includes ids or personal data."""
    title = spec.title
    if result.get("idempotent_replay"):
        return f"{title} : déjà enregistré, aucun effet supplémentaire."
    if result.get("status") == "not_recorded":
        return f"{title} : rien n'a été enregistré."
    if spec.name == "record_temperatures":
        n = len(result.get("records") or [])
        bad = sum(1 for r in result.get("records") or [] if r.get("compliant") is False)
        base = f"{n} relevé(s) de température enregistré(s)"
        return f"{base}, dont {bad} non conforme(s)." if bad else f"{base}."
    for key, value in result.items():
        if isinstance(value, list) and key not in ("warnings", "skipped"):
            return f"{title} : {len(value)} résultat(s)."
    if spec.mutates:
        return f"{title} : enregistré." if result.get("persisted") else f"{title} : terminé."
    return f"{title} : terminé."


# --------------------------------------------------------------------------- domain metrics


def _record_domain_metrics(spec: ToolSpec, result: dict) -> None:
    """Count new writes only. Replays and unsaved results are not counted."""
    if result.get("idempotent_replay") or not result.get("persisted"):
        return
    try:
        if spec.name == "record_temperatures":
            for r in result.get("records") or []:
                compliant = bool(r.get("compliant", True))
                metrics.record_temperature(compliant)
                if not compliant:
                    metrics.record_non_compliance("temperature")
        elif spec.name == "record_cleaning":
            outcome = str(result.get("result", "other"))
            metrics.record_cleaning({"compliant": "done"}.get(outcome, outcome))
            if outcome == "non_compliant":
                metrics.record_non_compliance("cleaning")
        elif spec.name == "export_register":
            metrics.record_export(str(result.get("register_type", "")), str(result.get("format", "")))
    except Exception:  # noqa: BLE001 - metrics never break a call
        log.warning("domain metrics update failed", exc_info=True)


# --------------------------------------------------------------------------- dispatcher


class Dispatcher:
    """Runs tool calls. Collaborators are injectable so tests need no PostgreSQL."""

    def __init__(
        self,
        registry: Optional[dict] = None,
        *,
        engine=None,
        unit_of_work: Optional[Callable] = None,
        run_idempotent: Optional[Callable] = None,
        usage_logger: Optional[Callable] = None,
        name_lookup: Optional[Callable] = None,
        clock: Callable[[], float] = time.perf_counter,
    ):
        self.registry = TOOL_REGISTRY if registry is None else registry
        self.engine = engine
        self._unit_of_work = unit_of_work or _uow.unit_of_work
        self._run_idempotent = run_idempotent or _idempotency.run_idempotent
        self._usage_logger = usage_logger or default_usage_logger
        self._name_lookup = name_lookup or (
            lambda ctx, ids: lookup_establishment_names(ctx, ids, self.engine)
        )
        self._clock = clock

    # ---- tools/list

    def list_tools(self, scopes) -> list:
        """Tools whose scope the token carries (Req 6.4)."""
        granted = set(scopes)
        return [s.to_mcp() for s in self.registry.values() if s.scope in granted]

    # ---- tools/call

    def call_tool(self, ctx: TenantContext, name: str, arguments: Optional[dict]) -> dict:
        """Return a CallToolResult dict, or raise JsonRpcError for protocol errors."""
        started = self._clock()
        spec = self.registry.get(name) if isinstance(name, str) else None
        if spec is None:
            metrics.observe_request("unknown", "protocol_error", self._clock() - started)
            raise JsonRpcError(INVALID_PARAMS, "Outil inconnu.")

        outcome = "protocol_error"
        try:
            result = self._pipeline(ctx, spec, {} if arguments is None else arguments)
            outcome = "ok"
            self._log_usage(ctx, spec, self._clock() - started)
            return result
        except ServiceError as err:
            err = self._annotate_denial(ctx, spec, sanitize_error(err))
            outcome = "denied" if err.code is ErrorCode.ACCESS_DENIED else "tool_error"
            kind = _db_error_kind(err.code)
            if kind:
                metrics.record_database_error(kind)
            return _error_result(err)
        except DBAPIError:
            log.error("database failure in tool %s (request %s)", spec.name, ctx.request_id, exc_info=True)
            outcome = "tool_error"
            metrics.record_database_error("unavailable")
            return _error_result(ServiceError(ErrorCode.DATABASE_UNAVAILABLE))
        except JsonRpcError:
            raise
        except Exception:  # noqa: BLE001 - logged here, hidden from the caller
            log.error("unexpected failure in tool %s (request %s)", spec.name, ctx.request_id, exc_info=True)
            metrics.record_database_error("other")
            raise JsonRpcError(INTERNAL_ERROR, INTERNAL_ERROR_TEXT) from None
        finally:
            metrics.observe_request(spec.name, outcome, self._clock() - started)

    # ---- steps

    def _annotate_denial(self, ctx: TenantContext, spec: ToolSpec, err: ServiceError) -> ServiceError:
        """Log a denial with its correlation id and add the id and scope to actionable ones.

        Never logs tokens, cookies or argument values. The internal reason goes to the log only
        when it is not one of the caller-visible ones.
        """
        if err.code is not ErrorCode.ACCESS_DENIED:
            return err
        reason = err.details.get("reason")
        log.warning(
            "mcp.authorization.denied %s",
            json.dumps(
                {
                    "event": "mcp.authorization.denied",
                    "tool": spec.name,
                    "request_id": ctx.request_id,
                    "user_id": ctx.user_id,
                    "organization_id": ctx.organization_id,
                    "required_scope": spec.scope,
                    "roles": sorted({m.role.value for m in ctx.memberships}),
                    "decision": "deny",
                    "reason": reason,
                }
            ),
        )
        if reason not in _ACTIONABLE_REASONS:
            return err
        return ServiceError(
            err.code,
            err.message,
            {**err.details, "required_scope": spec.scope, "request_id": ctx.request_id},
        )

    def _pipeline(self, ctx: TenantContext, spec: ToolSpec, arguments: Any) -> dict:
        self._check_scope(ctx, spec)
        self._validate(spec, arguments)
        establishment_id = self._resolve_establishment(ctx, spec, arguments)
        self._check_role(ctx, spec, arguments, establishment_id)

        handler = spec.resolve_handler()
        if handler is None:
            log.error("tool %s has no handler", spec.name)
            raise JsonRpcError(INTERNAL_ERROR, INTERNAL_ERROR_TEXT)

        args = dict(arguments)
        if establishment_id is not None:
            args["establishment_id"] = establishment_id

        if spec.mutates:
            data = self._run_write(ctx, spec, handler, args, establishment_id)
        else:
            with self._unit_of_work(ctx, read_only=True, engine=self.engine) as uow:
                data = handler(uow, ctx, args, establishment_id)
        if not isinstance(data, dict):
            log.error("tool %s returned %s instead of a dict", spec.name, type(data).__name__)
            raise JsonRpcError(INTERNAL_ERROR, INTERNAL_ERROR_TEXT)

        data = _jsonable(data)
        _record_domain_metrics(spec, data)
        return {
            "content": [{"type": "text", "text": summarize(spec, data)}],
            "structuredContent": data,
            "isError": False,
        }

    def _check_scope(self, ctx: TenantContext, spec: ToolSpec) -> None:
        if spec.scope not in ctx.scopes:
            raise ServiceError(
                ErrorCode.ACCESS_DENIED,
                f"Accès refusé : la permission « {spec.scope} » est requise.",
                {"reason": "SCOPE_MISSING", "scope": spec.scope},
            )

    def _validate(self, spec: ToolSpec, arguments: Any) -> None:
        fields = validate_arguments(spec.input_schema, arguments)
        if fields:
            raise JsonRpcError(INVALID_PARAMS, "Arguments invalides.", {"fields": fields})

    def _resolve_establishment(self, ctx: TenantContext, spec: ToolSpec, arguments: dict) -> Optional[int]:
        if "establishment_id" not in spec.input_schema.get("properties", {}):
            return None
        given = arguments.get("establishment_id")
        if given is not None:
            return int(given)
        permitted = sorted(ctx.establishment_ids())
        if len(permitted) == 1:
            return permitted[0]
        if not permitted:
            # Authenticated and in scope, but no establishment is reachable. Say so, instead of
            # the generic denial that made this look like a missing OAuth scope.
            if ctx.memberships:
                message = (
                    "Aucun établissement n'existe pour votre organisation. "
                    "Un administrateur doit en créer un avant de consulter des données."
                )
            else:
                message = (
                    "Aucune appartenance à un établissement n'est associée à votre compte. "
                    "Demandez à un administrateur de vous rattacher à un établissement."
                )
            raise ServiceError(
                ErrorCode.ACCESS_DENIED, message, {"reason": NO_ESTABLISHMENT_MEMBERSHIP}
            )
        names = self._name_lookup(ctx, permitted) or {}
        raise ServiceError(
            ErrorCode.ACCESS_DENIED,
            "Plusieurs établissements sont accessibles. Précisez establishment_id.",
            {
                "reason": ESTABLISHMENT_REQUIRED,
                "permitted_establishments": [{"id": i, "name": names.get(i)} for i in permitted],
            },
        )

    def _check_role(self, ctx: TenantContext, spec: ToolSpec, arguments: dict, establishment_id: Optional[int]) -> None:
        if establishment_id is not None:
            check_permission(ctx, spec.name, establishment_id, sections=arguments.keys())
            return
        # Tools without an establishment (profile tools, create_establishment): any membership
        # holding an allowed role is enough. Tools open to every role need no membership.
        perm = PERMISSIONS[spec.name]
        if perm.roles == ALL_ROLES:
            return
        if not any(m.role in perm.roles for m in ctx.memberships):
            raise ServiceError(
                ErrorCode.ACCESS_DENIED, details={"reason": "ROLE_NOT_PERMITTED"}
            )

    def _run_write(self, ctx, spec: ToolSpec, handler, args: dict, establishment_id) -> dict:
        key = args["idempotency_key"]  # required by the schema, already validated

        def work(uow):
            return handler(uow, ctx, args, establishment_id)

        result = self._run_idempotent(ctx, spec.name, key, args, work, engine=self.engine)
        if spec.name == "record_temperatures":
            # `persisted` is true only for a committed batch, never for not_recorded (Req 11.7).
            result = mark_persisted({k: v for k, v in result.items() if k != "persisted"})
        return result

    def _log_usage(self, ctx: TenantContext, spec: ToolSpec, elapsed: float) -> None:
        try:
            self._usage_logger(ctx, f"mcp_{spec.name}", elapsed)
        except Exception:  # noqa: BLE001 - usage logging never fails a tool call
            log.warning("usage logging failed for %s", spec.name, exc_info=True)


_default_dispatcher: Optional[Dispatcher] = None


def get_dispatcher() -> Dispatcher:
    global _default_dispatcher
    if _default_dispatcher is None:
        _default_dispatcher = Dispatcher()
    return _default_dispatcher


def call_tool(ctx: TenantContext, name: str, arguments: Optional[dict]) -> dict:
    return get_dispatcher().call_tool(ctx, name, arguments)


def list_tools(scopes) -> list:
    return get_dispatcher().list_tools(scopes)
