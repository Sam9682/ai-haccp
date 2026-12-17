"""Mapping from the legacy free-string users.role to a membership Role.

Default (least privilege): admin -> client_admin, manager -> manager,
anything else -> operator.

Override with the environment variable HACCP_ROLE_MAPPING, a JSON object that
maps legacy role strings to one of client_admin, manager, operator, e.g.
    HACCP_ROLE_MAPPING='{"admin": "client_admin", "chef": "manager"}'
Entries are merged over the defaults. An optional "*" key replaces the
fallback for unmapped roles.

The module has no database or Alembic dependency, so it can be unit tested.
"""
import json
import os

ROLES = ("client_admin", "manager", "operator")
FALLBACK_KEY = "*"
ENV_VAR = "HACCP_ROLE_MAPPING"

DEFAULT_MAPPING = {
    "admin": "client_admin",
    "manager": "manager",
    FALLBACK_KEY: "operator",
}


def load_mapping(environ=None) -> dict:
    """Return the effective mapping (defaults plus environment overrides)."""
    environ = os.environ if environ is None else environ
    mapping = dict(DEFAULT_MAPPING)
    raw = environ.get(ENV_VAR)
    if raw:
        try:
            overrides = json.loads(raw)
        except ValueError as exc:
            raise RuntimeError(f"{ENV_VAR} is not valid JSON: {exc}") from exc
        if not isinstance(overrides, dict):
            raise RuntimeError(f"{ENV_VAR} must be a JSON object")
        for key, value in overrides.items():
            if not isinstance(key, str) or value not in ROLES:
                raise RuntimeError(
                    f"{ENV_VAR}: '{key}' -> '{value}' is invalid; roles are {', '.join(ROLES)}"
                )
            mapping[key.strip().lower() if key != FALLBACK_KEY else key] = value
    return mapping


def map_role(legacy_role, mapping=None) -> str:
    mapping = load_mapping() if mapping is None else mapping
    key = (legacy_role or "").strip().lower()
    return mapping.get(key, mapping[FALLBACK_KEY])


def _lit(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def role_case_sql(column: str, mapping=None) -> str:
    """SQL CASE expression equivalent to map_role(), for set-based backfill."""
    mapping = load_mapping() if mapping is None else mapping
    whens = "".join(
        f" WHEN {_lit(k)} THEN {_lit(v)}"
        for k, v in sorted(mapping.items())
        if k != FALLBACK_KEY
    )
    return (
        f"CASE lower(btrim(coalesce({column}, ''))){whens} "
        f"ELSE {_lit(mapping[FALLBACK_KEY])} END"
    )
