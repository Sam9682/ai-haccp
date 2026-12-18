"""Closed error set for the Business_Services layer (Req 22.1, 22.2, 8.10)."""
from __future__ import annotations

import enum
from typing import Any, Mapping


class ErrorCode(str, enum.Enum):
    AUTH_REQUIRED = "AUTH_REQUIRED"
    ACCESS_DENIED = "ACCESS_DENIED"
    EQUIPMENT_NOT_FOUND = "EQUIPMENT_NOT_FOUND"
    AMBIGUOUS_EQUIPMENT = "AMBIGUOUS_EQUIPMENT"
    INVALID_TEMPERATURE = "INVALID_TEMPERATURE"
    MISSING_CONFIGURATION = "MISSING_CONFIGURATION"
    CONFIRMATION_REQUIRED = "CONFIRMATION_REQUIRED"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    DATABASE_UNAVAILABLE = "DATABASE_UNAVAILABLE"
    PERSISTENCE_UNKNOWN = "PERSISTENCE_UNKNOWN"


# Keys a ServiceError may carry in `details`. Anything else is dropped so that
# SQL text, stack traces, or internal ids cannot leak by accident (Req 8.10).
ALLOWED_DETAIL_KEYS = frozenset(
    {
        "reason",             # machine-readable sub-reason, see design "Error model"
        "missing",            # list of missing prerequisites or fields
        "scope",              # missing OAuth scope name
        "required_scope",     # scope the tool needs (authorization errors)
        "request_id",         # correlation id, also written in the server log
        "fields",             # list of {path, problem}
        "permitted_establishments",  # list of {id, name} the caller may use
        "candidates",         # equipment candidates for AMBIGUOUS_EQUIPMENT
        "equipment",          # equipment name given by the user
        "effective_record_id",
        "threshold",          # name of the missing threshold
        "retry_after_seconds",
        "values",             # limits the caller must confirm (CONFIRMATION_REQUIRED)
    }
)

DEFAULT_MESSAGES: Mapping[ErrorCode, str] = {
    ErrorCode.AUTH_REQUIRED: "Authentification requise.",
    ErrorCode.ACCESS_DENIED: "Accès refusé.",
    ErrorCode.EQUIPMENT_NOT_FOUND: "Équipement introuvable.",
    ErrorCode.AMBIGUOUS_EQUIPMENT: "Plusieurs équipements correspondent. Précisez lequel.",
    ErrorCode.INVALID_TEMPERATURE: "Température invalide.",
    ErrorCode.MISSING_CONFIGURATION: "Configuration manquante.",
    ErrorCode.CONFIRMATION_REQUIRED: "Une confirmation est nécessaire.",
    ErrorCode.IDEMPOTENCY_CONFLICT: "Cette clé d'idempotence a déjà été utilisée avec un contenu différent.",
    ErrorCode.DATABASE_UNAVAILABLE: "La base de données est indisponible. Rien n'a été enregistré.",
    ErrorCode.PERSISTENCE_UNKNOWN: (
        "Le résultat de l'enregistrement est inconnu. "
        "Réessayez avec la même clé d'idempotence."
    ),
}


def filter_details(details: Mapping[str, Any] | None) -> dict[str, Any]:
    if not details:
        return {}
    return {k: v for k, v in details.items() if k in ALLOWED_DETAIL_KEYS}


class ServiceError(Exception):
    """A business failure with one of the ten codes, a French message and safe details."""

    code: ErrorCode
    message: str
    details: dict[str, Any]

    def __init__(
        self,
        code: ErrorCode,
        message: str | None = None,
        details: Mapping[str, Any] | None = None,
    ):
        if not isinstance(code, ErrorCode):
            code = ErrorCode(code)  # raises ValueError for anything outside the closed set
        self.code = code
        self.message = message or DEFAULT_MESSAGES[code]
        self.details = filter_details(details)
        super().__init__(f"{code.value}: {self.message}")

    def to_dict(self) -> dict[str, Any]:
        return {"error": {"code": self.code.value, "message": self.message, "details": self.details}}
