"""Tool registry for the remote MCP server (Req 6.1, 6.2, 8.1 to 8.11, 9.11, 11.4).

One entry per tool, 22 in total. Scope and roles come from
`services.context.PERMISSIONS`, so the permission matrix has a single source.

Rules enforced here and checked by tests:
- Every input schema has `additionalProperties: false` and no tenant or
  operator field (Req 2.1, 11.4). The operator comes only from authentication.
- Every write tool requires `idempotency_key`.
- Descriptions state the purpose, the required arguments, and whether data
  changes. They contain no numeric limit (Req 9.11).
- No tool deletes or edits a record in place (Req 8.11). Corrections append.

Handlers are resolved lazily from a "module:function" reference, so the service
modules wired in later tasks are not imported until a tool is called.
"""
from __future__ import annotations

import importlib
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from services.context import PERMISSIONS, Role

from remote_mcp import metrics

# ---------------------------------------------------------------------------
# Schema helpers
# ---------------------------------------------------------------------------

_STR = {"type": "string"}
_INT = {"type": "integer"}
_BOOL = {"type": "boolean"}
_DATE = {"type": "string", "description": "Date ISO AAAA-MM-JJ."}
_TIME = {"type": "string", "description": "Heure locale HH:MM."}
_ESTAB = {
    "type": "integer",
    "description": "Identifiant de l'établissement. Facultatif si un seul est accessible.",
}
_IDEM = {
    "type": "string",
    "minLength": 1,
    "description": "Clé d'idempotence choisie par l'appelant. Rejouer la même clé ne crée aucun effet supplémentaire.",
}
_CURSOR = {"type": "string", "description": "Curseur de pagination renvoyé par l'appel précédent."}


def _obj(properties: dict, required: tuple = (), **extra: Any) -> dict:
    schema: dict = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = list(required)
    schema.update(extra)
    return schema


def _arr(items: dict, **extra: Any) -> dict:
    return {"type": "array", "items": items, **extra}


def _out(properties: dict, required: tuple = ()) -> dict:
    """Output shape. Open to extra keys so services can add fields without a schema break."""
    schema: dict = {"type": "object", "properties": properties}
    if required:
        schema["required"] = list(required)
    return schema


_PERIOD = {"from": _DATE, "to": _DATE}
_WARNINGS = {"warnings": _arr({"type": "object"})}
_ID_NAME = _obj({"id": _INT, "name": _STR})

# ---------------------------------------------------------------------------
# Input schemas
# ---------------------------------------------------------------------------

_NO_ARGS = _obj({})
_ESTAB_ONLY = _obj({"establishment_id": _ESTAB})

_CREATE_ESTABLISHMENT_IN = _obj(
    {
        "idempotency_key": _IDEM,
        "name": _STR,
        "address": _STR,
        "timezone": {"type": "string", "description": "Fuseau IANA, par exemple Europe/Paris."},
    },
    ("idempotency_key", "name"),
)

_THRESHOLD_ENTRY = _obj(
    {
        "equipment_id": _INT,
        "equipment_name": _STR,
        "min": {"type": ["number", "string", "null"]},
        "max": {"type": ["number", "string", "null"]},
    },
)

_SCHEDULE = _obj(
    {
        "working_days": _arr({"type": "integer"}, description="Jours ouvrés, 1 pour lundi à 7 pour dimanche."),
        "opening_time": _TIME,
        "closing_time": _TIME,
        "temperature_slots": _arr(_TIME),
        "tolerance_minutes": _INT,
        "exceptions": _arr(_obj({"date": _DATE, "open": _BOOL, "note": _STR}, ("date", "open"))),
    }
)

_CLEANING_POLICY = _obj(
    {
        "frequency_type": {
            "type": "string",
            "enum": [
                "daily", "working_days", "every_n_hours", "every_n_days",
                "weekly", "monthly", "custom_calendar",
            ],
        },
        "n": _INT,
        "anchor_date": _DATE,
        "weekday": _INT,
        "day_of_month": _INT,
        "dates": _arr(_DATE),
    },
    ("frequency_type",),
)

_CONFIGURE_ESTABLISHMENT_IN = _obj(
    {
        "establishment_id": _ESTAB,
        "idempotency_key": _IDEM,
        "thresholds": _arr(_THRESHOLD_ENTRY),
        "schedule": _SCHEDULE,
        "cleaning_policies": _arr(
            _obj({"zone_id": _INT, "zone_name": _STR, "policy": _CLEANING_POLICY}, ("policy",))
        ),
        "operators": _arr(
            _obj(
                {
                    "username_or_email": _STR,
                    "role": {"type": "string", "enum": [r.value for r in Role]},
                    "can_export": _BOOL,
                },
                ("username_or_email", "role"),
            )
        ),
        "confirm_legacy_ranges": _arr(
            {"type": "string", "enum": ["refrigerated", "frozen", "ambient"]}
        ),
        "confirmed": _BOOL,
    },
    ("idempotency_key",),
)

_REGISTER_EQUIPMENT_IN = _obj(
    {
        "establishment_id": _ESTAB,
        "idempotency_key": _IDEM,
        "name": _STR,
        "equipment_type": {"type": "string", "description": "Par exemple réfrigéré, congelé ou ambiant."},
        "aliases": _arr(_STR),
    },
    ("idempotency_key", "name", "equipment_type"),
)

_UPDATE_EQUIPMENT_IN = _obj(
    {
        "establishment_id": _ESTAB,
        "idempotency_key": _IDEM,
        "equipment_id": _INT,
        "name": _STR,
        "active": _BOOL,
        "add_aliases": _arr(_STR),
    },
    ("idempotency_key", "equipment_id"),
)

_CONFIGURE_ZONE_IN = _obj(
    {
        "establishment_id": _ESTAB,
        "idempotency_key": _IDEM,
        "zone_id": _INT,
        "name": _STR,
        "policy": _CLEANING_POLICY,
    },
    ("idempotency_key", "name"),
)

_RECORD_TEMPERATURES_IN = _obj(
    {
        "establishment_id": _ESTAB,
        "idempotency_key": _IDEM,
        "records": _arr(
            _obj(
                {
                    "equipment_id": _INT,
                    "equipment_name": _STR,
                    "temperature": {
                        "type": ["number", "string", "null"],
                        "description": "Valeur mesurée, nombre ou texte numérique. Absente: l'entrée est ignorée.",
                    },
                    "unit": {"type": "string", "description": "Unité, C pour Celsius."},
                    "measured_date": {
                        "type": "string",
                        "description": "Date ISO, today ou yesterday, dans le fuseau de l'établissement.",
                    },
                    "measured_time": _TIME,
                    "observations": _STR,
                }
            ),
            minItems=1,
        ),
    },
    ("idempotency_key", "records"),
)

_RECORD_CLEANING_IN = _obj(
    {
        "establishment_id": _ESTAB,
        "idempotency_key": _IDEM,
        "zone_id": _INT,
        "zone_name": _STR,
        "measured_date": _DATE,
        "measured_time": _TIME,
        "result": {"type": "string", "enum": ["compliant", "non_compliant"]},
        "observations": _STR,
    },
    ("idempotency_key", "measured_date", "result"),
)

_LIST_TEMPS_IN = _obj(
    {
        "establishment_id": _ESTAB,
        "equipment_id": _INT,
        **_PERIOD,
        "cursor": _CURSOR,
        "include_history": {"type": "boolean", "description": "Inclure les lignes remplacées par une correction."},
    }
)

_LIST_CLEANINGS_IN = _obj(
    {"establishment_id": _ESTAB, "zone_id": _INT, **_PERIOD, "cursor": _CURSOR, "include_history": _BOOL}
)

_LIST_INCIDENTS_IN = _obj(
    {
        "establishment_id": _ESTAB,
        "status": {"type": "string", "enum": ["open", "closed"]},
        **_PERIOD,
        "cursor": _CURSOR,
    }
)

_CORRECTIVE_ACTION_IN = _obj(
    {
        "establishment_id": _ESTAB,
        "idempotency_key": _IDEM,
        "incident_id": _INT,
        "description": _STR,
        "product_disposition": {
            "type": "string",
            "description": "Devenir du produit, texte libre. Exemples: TRANSFERRED, DISCARDED, KEPT_AFTER_CHECK.",
        },
        "performed_at": {"type": "string", "description": "Date et heure ISO de l'action."},
        "verification_record_id": _INT,
    },
    ("idempotency_key", "incident_id", "description", "product_disposition", "performed_at"),
)

_CLOSE_INCIDENT_IN = _obj(
    {
        "establishment_id": _ESTAB,
        "idempotency_key": _IDEM,
        "incident_id": _INT,
        "verification_record_id": _INT,
        "closure_treatment": _STR,
    },
    ("idempotency_key", "incident_id", "verification_record_id"),
)

_DAILY_STATUS_IN = _obj({"establishment_id": _ESTAB, "date": {"type": "string", "description": "Date ISO ou today."}})
_MISSING_IN = _obj({"establishment_id": _ESTAB, **_PERIOD}, ("from", "to"))

_CORRECT_RECORD_IN = _obj(
    {
        "establishment_id": _ESTAB,
        "idempotency_key": _IDEM,
        "record_type": {"type": "string", "enum": ["temperature", "cleaning"]},
        "record_id": _INT,
        "reason": {"type": "string", "minLength": 1},
        "corrected_values": _obj(
            {
                "temperature": {"type": ["number", "string"]},
                "unit": _STR,
                "measured_date": _STR,
                "measured_time": _TIME,
                "result": {"type": "string", "enum": ["compliant", "non_compliant"]},
                "observations": _STR,
            }
        ),
    },
    ("idempotency_key", "record_type", "record_id", "reason", "corrected_values"),
)

_EXPORT_IN = _obj(
    {
        "establishment_id": _ESTAB,
        "register_type": {
            "type": "string",
            "enum": ["temperatures", "cleanings", "incidents", "corrective_actions", "modification_history"],
        },
        "start_date": _DATE,
        "end_date": _DATE,
        "format": {"type": "string", "enum": ["csv", "json", "pdf"]},
    },
    ("register_type", "start_date", "end_date", "format"),
)

_AUDIT_IN = _obj(
    {"establishment_id": _ESTAB, "resource": _STR, **_PERIOD, "cursor": _CURSOR},
)

# ---------------------------------------------------------------------------
# Output shapes
# ---------------------------------------------------------------------------

_PAGE = {"next_cursor": {"type": ["string", "null"]}}

_O_USER_CONTEXT = _out(
    {
        "user_id": _INT,
        "organization_id": _INT,
        "establishments": _arr(_obj({"id": _INT, "name": _STR, "role": _STR, "can_export": _BOOL})),
        "scopes": _arr(_STR),
    },
    ("user_id", "establishments"),
)
_O_LIST_ESTABS = _out({"establishments": _arr(_ID_NAME)}, ("establishments",))
_O_CREATE_ESTAB = _out({"establishment_id": _INT, "membership_id": _INT, "name": _STR}, ("establishment_id",))
_O_CONFIG = _out(
    {
        "establishment": _obj({"id": _INT, "name": _STR, "timezone": _STR}),
        "equipment": _arr({"type": "object"}),
        "cleaning_zones": _arr({"type": "object"}),
        "schedule": {"type": ["object", "null"]},
        "memberships": _arr({"type": "object"}),
        "legacy_ranges_pending_confirmation": _arr({"type": "object"}),
    },
    ("establishment",),
)
_O_CONFIGURE = _out(
    {
        "establishment_id": _INT,
        "policy_version_ids": _arr(_INT),
        "schedule_id": {"type": ["integer", "null"]},
        "cleaning_policy_ids": _arr(_INT),
        "membership_ids": _arr(_INT),
        "configuration": {"type": "object"},
    },
    ("establishment_id",),
)
_O_LIST_EQUIPMENT = _out({"equipment": _arr({"type": "object"})}, ("equipment",))
_O_EQUIPMENT_WRITE = _out({"equipment_id": _INT, "name": _STR, "aliases": _arr(_STR), "active": _BOOL}, ("equipment_id",))
_O_LIST_ZONES = _out({"cleaning_zones": _arr({"type": "object"})}, ("cleaning_zones",))
_O_ZONE_WRITE = _out({"zone_id": _INT, "policy_version_id": {"type": ["integer", "null"]}}, ("zone_id",))
_O_RECORD_TEMPS = _out(
    {
        "status": {"type": "string", "enum": ["committed", "not_recorded"]},
        "persisted": _BOOL,
        "establishment_id": _INT,
        "operator_id": _INT,
        "records": _arr(
            _obj(
                {
                    "record_id": _INT,
                    "equipment": _ID_NAME,
                    "temperature": {"type": "number"},
                    "threshold_min": {"type": ["number", "null"]},
                    "threshold_max": {"type": ["number", "null"]},
                    "policy_version": _INT,
                    "compliant": _BOOL,
                    "deviation": {"type": "number"},
                    "violated_limit": {"type": ["string", "null"], "enum": ["min", "max", None]},
                    "incident_id": {"type": ["integer", "null"]},
                    "corrective_action_required": _BOOL,
                }
            )
        ),
        "skipped": _arr(_obj({"index": _INT, "reason": _STR})),
        **_WARNINGS,
    },
    ("status", "persisted", "records", "skipped"),
)
_O_RECORD_CLEANING = _out(
    {
        "status": _STR,
        "persisted": _BOOL,
        "record_id": _INT,
        "zone": _ID_NAME,
        "result": _STR,
        "incident_id": {"type": ["integer", "null"]},
        **_WARNINGS,
    },
    ("persisted", "record_id"),
)
_O_LIST_TEMPS = _out({"records": _arr({"type": "object"}), **_PAGE}, ("records",))
_O_LIST_CLEANINGS = _out({"records": _arr({"type": "object"}), **_PAGE}, ("records",))
_O_LIST_INCIDENTS = _out({"incidents": _arr({"type": "object"}), **_PAGE}, ("incidents",))
_O_CORRECTIVE = _out({"corrective_action_id": _INT, "incident_id": _INT}, ("corrective_action_id", "incident_id"))
_O_CLOSE = _out(
    {"incident_id": _INT, "status": _STR, "closed_by": _INT, "closed_at": _STR, "closure_treatment": _STR},
    ("incident_id", "status"),
)
_O_DAILY = _out(
    {
        "date": _STR,
        "establishment_id": _INT,
        "timezone": _STR,
        "temperature_controls": {"type": "object"},
        "cleaning_controls": {"type": "object"},
        "open_incidents": _arr({"type": "object"}),
        "missing_controls": _arr({"type": "object"}),
        **_WARNINGS,
    },
    ("date", "establishment_id", "temperature_controls", "cleaning_controls"),
)
_O_MISSING = _out({"missing_controls": _arr({"type": "object"}), **_WARNINGS}, ("missing_controls",))
_O_CORRECT = _out(
    {
        "original_record_id": _INT,
        "new_record_id": _INT,
        "correction_id": _INT,
        "compliant": {"type": ["boolean", "null"]},
        "incident_id": {"type": ["integer", "null"]},
    },
    ("original_record_id", "new_record_id"),
)
_O_EXPORT = _out(
    {
        "delivery": {"type": "string", "enum": ["inline", "url"]},
        "format": _STR,
        "row_count": _INT,
        "content": _STR,
        "url": _STR,
        "expires_at": _STR,
    },
    ("delivery", "format"),
)
_O_AUDIT = _out({"events": _arr({"type": "object"}), **_PAGE}, ("events",))

# ---------------------------------------------------------------------------
# ToolSpec and registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ToolSpec:
    name: str
    title: str
    description: str
    scope: str
    roles: frozenset
    mutates: bool
    idempotent_hint: bool
    input_schema: dict
    output_schema: dict
    handler_ref: Optional[str] = None  # "module:function", wired in tasks 7.5 to 7.7
    handler: Optional[Callable] = field(default=None, compare=False)
    operator_needs_export: bool = False

    @property
    def annotations(self) -> dict:
        """MCP tool annotations (Req 8.2, 8.8, 8.9)."""
        return {
            "title": self.title,
            "readOnlyHint": not self.mutates,
            "destructiveHint": False,
            "idempotentHint": self.idempotent_hint,
            "openWorldHint": False,
        }

    def resolve_handler(self) -> Optional[Callable]:
        """Return the handler, importing its module on first use. None while not wired."""
        if self.handler is not None:
            return self.handler
        if not self.handler_ref:
            return None
        module_name, _, func = self.handler_ref.partition(":")
        return getattr(importlib.import_module(module_name), func)

    def to_mcp(self) -> dict:
        """Entry for tools/list."""
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": self.input_schema,
            "outputSchema": self.output_schema,
            "annotations": self.annotations,
        }


def _spec(
    name: str,
    title: str,
    description: str,
    input_schema: dict,
    output_schema: dict,
    *,
    mutates: bool,
    idempotent: Optional[bool] = None,
    handler_ref: Optional[str] = None,
) -> ToolSpec:
    perm = PERMISSIONS[name]
    if idempotent is None:
        idempotent = True  # read tools and keyed writes (same key, no extra effect)
    if mutates and "idempotency_key" not in input_schema.get("required", []):
        raise ValueError(f"write tool {name} must require idempotency_key")
    return ToolSpec(
        name=name,
        title=title,
        description=description,
        scope=perm.scope,
        roles=frozenset(perm.roles),
        mutates=mutates,
        idempotent_hint=idempotent,
        input_schema=input_schema,
        output_schema=output_schema,
        handler_ref=handler_ref,
        operator_needs_export=perm.operator_needs_export,
    )


_READ = "Lecture seule: ne modifie aucune donnée."
_WRITE = "Modifie des données."
_KEYED = " Rejouer la même idempotency_key ne produit aucun effet supplémentaire."

_SPECS = [
    _spec("get_user_context", "Contexte utilisateur",
          f"Renvoie l'identité de l'utilisateur, ses établissements, ses rôles et ses permissions. Aucun argument requis. {_READ}",
          _NO_ARGS, _O_USER_CONTEXT, mutates=False,
          handler_ref="remote_mcp.handlers_config:get_user_context"),
    _spec("list_establishments", "Lister les établissements",
          f"Liste les établissements accessibles à l'utilisateur. Aucun argument requis. {_READ}",
          _NO_ARGS, _O_LIST_ESTABS, mutates=False,
          handler_ref="remote_mcp.handlers_config:list_establishments"),
    _spec("create_establishment", "Créer un établissement",
          "Crée un établissement et le rattache à l'administrateur client. Arguments requis: idempotency_key, name. "
          f"{_WRITE}{_KEYED}",
          _CREATE_ESTABLISHMENT_IN, _O_CREATE_ESTAB, mutates=True,
          handler_ref="remote_mcp.handlers_config:create_establishment"),
    _spec("get_establishment_config", "Configuration d'un établissement",
          "Renvoie la configuration d'un établissement: fuseau, équipements et alias, zones, planning, "
          f"seuils confirmés et plages historiques à confirmer. Argument requis: aucun (establishment_id si plusieurs sites). {_READ}",
          _ESTAB_ONLY, _O_CONFIG, mutates=False,
          handler_ref="remote_mcp.handlers_config:get_establishment_config"),
    _spec("configure_establishment", "Configurer un établissement",
          "Applique les sections fournies: seuils de température, planning, politiques de nettoyage, opérateurs, "
          "confirmation des plages historiques. Chaque seuil crée une nouvelle version, l'ancienne reste. "
          "Les seuils viennent de l'utilisateur, jamais du serveur. Arguments requis: idempotency_key. "
          f"{_WRITE}{_KEYED}",
          _CONFIGURE_ESTABLISHMENT_IN, _O_CONFIGURE, mutates=True,
          handler_ref="remote_mcp.handlers_config:configure_establishment"),
    _spec("list_equipment", "Lister les équipements",
          f"Liste les équipements d'un établissement avec leurs alias et leur politique active. Argument requis: aucun. {_READ}",
          _ESTAB_ONLY, _O_LIST_EQUIPMENT, mutates=False,
          handler_ref="remote_mcp.handlers_config:list_equipment"),
    _spec("register_equipment", "Enregistrer un équipement",
          "Ajoute un équipement avec ses alias. Un nom ou alias déjà utilisé par un autre équipement est refusé. "
          f"Arguments requis: idempotency_key, name, equipment_type. {_WRITE}{_KEYED}",
          _REGISTER_EQUIPMENT_IN, _O_EQUIPMENT_WRITE, mutates=True,
          handler_ref="remote_mcp.handlers_config:register_equipment"),
    _spec("update_equipment", "Modifier un équipement",
          "Renomme, désactive ou ajoute des alias à un équipement. Ne supprime rien. "
          f"Arguments requis: idempotency_key, equipment_id. {_WRITE}{_KEYED}",
          _UPDATE_EQUIPMENT_IN, _O_EQUIPMENT_WRITE, mutates=True,
          handler_ref="remote_mcp.handlers_config:update_equipment"),
    _spec("list_cleaning_zones", "Lister les zones de nettoyage",
          f"Liste les zones de nettoyage d'un établissement et leur politique active. Argument requis: aucun. {_READ}",
          _ESTAB_ONLY, _O_LIST_ZONES, mutates=False,
          handler_ref="remote_mcp.handlers_config:list_cleaning_zones"),
    _spec("configure_cleaning_zone", "Configurer une zone de nettoyage",
          "Crée ou met à jour une zone de nettoyage et, si fournie, ajoute une nouvelle version de sa fréquence. "
          f"Arguments requis: idempotency_key, name. {_WRITE}{_KEYED}",
          _CONFIGURE_ZONE_IN, _O_ZONE_WRITE, mutates=True,
          handler_ref="remote_mcp.handlers_config:configure_cleaning_zone"),
    _spec("record_temperatures", "Enregistrer des températures",
          "Enregistre une ou plusieurs mesures de température, évalue chacune contre le seuil confirmé de l'équipement "
          "et ouvre un incident pour chaque mesure non conforme. Une valeur hors seuil est un résultat normal. "
          "Le tout est enregistré ou rien. L'opérateur est l'utilisateur authentifié. "
          f"Arguments requis: idempotency_key, records. {_WRITE}{_KEYED}",
          _RECORD_TEMPERATURES_IN, _O_RECORD_TEMPS, mutates=True,
          handler_ref="remote_mcp.handlers_records:record_temperatures"),
    _spec("record_cleaning", "Enregistrer un nettoyage",
          "Enregistre un contrôle de nettoyage pour une zone configurée. Un résultat non conforme ouvre un incident. "
          f"Arguments requis: idempotency_key, measured_date, result, et zone_id ou zone_name. {_WRITE}{_KEYED}",
          _RECORD_CLEANING_IN, _O_RECORD_CLEANING, mutates=True,
          handler_ref="remote_mcp.handlers_records:record_cleaning"),
    _spec("list_temperature_records", "Lister les relevés de température",
          f"Liste les relevés de température d'un établissement sur une période, valeur effective par défaut. Argument requis: aucun. {_READ}",
          _LIST_TEMPS_IN, _O_LIST_TEMPS, mutates=False,
          handler_ref="remote_mcp.handlers_records:list_temperature_records"),
    _spec("list_cleaning_records", "Lister les relevés de nettoyage",
          f"Liste les relevés de nettoyage d'un établissement sur une période, valeur effective par défaut. Argument requis: aucun. {_READ}",
          _LIST_CLEANINGS_IN, _O_LIST_CLEANINGS, mutates=False,
          handler_ref="remote_mcp.handlers_records:list_cleaning_records"),
    _spec("list_incidents", "Lister les incidents",
          f"Liste les incidents d'un établissement, filtrables par statut et période. Argument requis: aucun. {_READ}",
          _LIST_INCIDENTS_IN, _O_LIST_INCIDENTS, mutates=False,
          handler_ref="remote_mcp.handlers_incidents:list_incidents"),
    _spec("record_corrective_action", "Enregistrer une action corrective",
          "Ajoute une action corrective à un incident, avec le devenir du produit en texte libre. N'est pas une clôture. "
          f"Arguments requis: idempotency_key, incident_id, description, product_disposition, performed_at. {_WRITE}{_KEYED}",
          _CORRECTIVE_ACTION_IN, _O_CORRECTIVE, mutates=True,
          handler_ref="remote_mcp.handlers_incidents:record_corrective_action"),
    _spec("close_incident", "Clôturer un incident",
          "Clôture un incident ouvert s'il a une action corrective avec devenir du produit et un relevé de vérification "
          "postérieur. Sinon l'incident reste ouvert et la réponse liste les éléments manquants. "
          "Réservé aux responsables. Arguments requis: idempotency_key, incident_id, verification_record_id. "
          "Modifie des données. Un deuxième appel n'est pas équivalent au premier.",
          _CLOSE_INCIDENT_IN, _O_CLOSE, mutates=True, idempotent=False,
          handler_ref="remote_mcp.handlers_incidents:close_incident"),
    _spec("get_daily_status", "Situation du jour",
          "Résume les contrôles attendus, réalisés et manquants d'une journée, avec les incidents ouverts. "
          f"Argument requis: aucun (date par défaut: aujourd'hui). {_READ}",
          _DAILY_STATUS_IN, _O_DAILY, mutates=False,
          handler_ref="remote_mcp.handlers_incidents:get_daily_status"),
    _spec("get_missing_controls", "Contrôles manquants",
          f"Liste les contrôles en retard, manqués ou au planning inconnu sur une période. Arguments requis: from, to. {_READ}",
          _MISSING_IN, _O_MISSING, mutates=False,
          handler_ref="remote_mcp.handlers_incidents:get_missing_controls"),
    _spec("correct_record", "Corriger un relevé",
          "Corrige un relevé en ajoutant une nouvelle ligne liée à l'original, qui reste intact. Un motif est obligatoire. "
          "Réservé aux responsables. Arguments requis: idempotency_key, record_type, record_id, reason, corrected_values. "
          "Modifie des données. Un deuxième appel n'est pas équivalent au premier.",
          _CORRECT_RECORD_IN, _O_CORRECT, mutates=True, idempotent=False,
          handler_ref="remote_mcp.handlers_incidents:correct_record"),
    _spec("export_register", "Exporter un registre",
          "Exporte un registre (températures, nettoyages, incidents, actions correctives, historique des modifications) "
          "en csv, json ou pdf, en ligne ou par lien à usage unique. "
          f"Arguments requis: register_type, start_date, end_date, format. {_READ}",
          _EXPORT_IN, _O_EXPORT, mutates=False,
          handler_ref="remote_mcp.handlers_incidents:export_register"),
    _spec("get_audit_history", "Historique d'audit",
          f"Liste les événements d'audit d'un établissement, avec pagination. Réservé aux responsables. Argument requis: aucun. {_READ}",
          _AUDIT_IN, _O_AUDIT, mutates=False,
          handler_ref="remote_mcp.handlers_incidents:get_audit_history"),
]

TOOL_REGISTRY: dict = {s.name: s for s in _SPECS}

if len(TOOL_REGISTRY) != len(_SPECS) or set(TOOL_REGISTRY) != set(PERMISSIONS):
    raise RuntimeError("tool registry does not match the 22 permitted tools")


def register_known_tools() -> None:
    """Tell metrics which tool names are valid label values (call at startup)."""
    metrics.set_known_tools(TOOL_REGISTRY.keys())


register_known_tools()


def tools_for_scopes(scopes) -> list:
    """Specs whose scope is in the token (Req 6.4). Role is checked at call time."""
    granted = set(scopes)
    return [s for s in TOOL_REGISTRY.values() if s.scope in granted]
