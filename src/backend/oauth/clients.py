"""Client registry: pre-registered clients (seeded from the environment) and
dynamic registration helpers.

No redirect URI is hardcoded here. The ChatGPT redirect URI comes from
``OAUTH_PREREGISTERED_CLIENTS`` at deployment time.
"""
import logging
from dataclasses import dataclass
from typing import Optional
from urllib.parse import urlsplit

import sqlalchemy as sa

from .settings import SUPPORTED_SCOPES, SettingsError
from .store import oauth_clients

logger = logging.getLogger(__name__)

_LOOPBACK = {"localhost", "127.0.0.1", "::1"}
MAX_REDIRECT_URIS = 10
MAX_NAME_LENGTH = 255


@dataclass(frozen=True)
class Client:
    client_id: str
    client_name: str
    redirect_uris: tuple
    scopes: tuple  # allowed scopes; every supported scope when none are restricted
    active: bool = True


def valid_redirect_uri(uri, *, allow_loopback: bool = False) -> bool:
    """Absolute HTTPS URI without fragment or credentials."""
    if not isinstance(uri, str) or not uri or len(uri) > 2000:
        return False
    try:
        parts = urlsplit(uri)
        host = parts.hostname
    except ValueError:
        return False
    if parts.fragment or parts.username or parts.password or not host:
        return False
    if parts.scheme == "https":
        return True
    return allow_loopback and parts.scheme == "http" and host in _LOOPBACK


def _parse_scopes(raw: str) -> tuple:
    scopes = tuple(s for s in (raw or "").split() if s)
    return scopes or SUPPORTED_SCOPES


def get_client(conn, client_id: str) -> Optional[Client]:
    if not client_id:
        return None
    row = conn.execute(
        sa.select(oauth_clients).where(oauth_clients.c.client_id == client_id)
    ).first()
    if row is None:
        return None
    uris = row.redirect_uris
    if isinstance(uris, str):
        import json
        uris = json.loads(uris)
    return Client(
        client_id=row.client_id, client_name=row.client_name,
        redirect_uris=tuple(uris), scopes=_parse_scopes(row.scopes), active=bool(row.active),
    )


def insert_client(conn, *, client_id: str, client_name: str, redirect_uris, scopes,
                  registration: str) -> bool:
    """Insert a client. Returns False when the id already exists (haccp_auth cannot UPDATE)."""
    if get_client(conn, client_id) is not None:
        return False
    conn.execute(oauth_clients.insert().values(
        client_id=client_id, client_name=client_name, redirect_uris=list(redirect_uris),
        scopes=" ".join(scopes), token_endpoint_auth_method="none",
        registration=registration, active=True,
    ))
    return True


def _validate_preregistered(entry) -> dict:
    if not isinstance(entry, dict):
        raise SettingsError("Each pre-registered client must be a JSON object")
    client_id = entry.get("client_id")
    name = entry.get("client_name") or entry.get("name") or client_id
    uris = entry.get("redirect_uris")
    if not isinstance(client_id, str) or not client_id.strip():
        raise SettingsError("A pre-registered client has no client_id")
    if not isinstance(uris, list) or not uris or len(uris) > MAX_REDIRECT_URIS:
        raise SettingsError(f"Client {client_id}: redirect_uris must be a non-empty list")
    if not all(valid_redirect_uri(u, allow_loopback=True) for u in uris):
        raise SettingsError(f"Client {client_id}: redirect URIs must be HTTPS without fragment")
    scopes = entry.get("scopes", entry.get("scope", ""))
    if isinstance(scopes, str):
        scopes = scopes.split()
    unknown = [s for s in scopes if s not in SUPPORTED_SCOPES]
    if unknown:
        raise SettingsError(f"Client {client_id}: unknown scope {unknown[0]}")
    return {"client_id": client_id.strip(), "client_name": str(name)[:MAX_NAME_LENGTH],
            "redirect_uris": uris, "scopes": list(scopes)}


def seed_preregistered_clients(engine, entries) -> int:
    """Insert the configured clients that are missing. Returns the number inserted.

    An existing client is left as is. A difference in redirect URIs is logged,
    because the auth role has no UPDATE privilege on oauth_clients.
    """
    inserted = 0
    validated = [_validate_preregistered(e) for e in entries]
    with engine.begin() as conn:
        for entry in validated:
            if insert_client(conn, registration="preregistered", **entry):
                inserted += 1
                continue
            existing = get_client(conn, entry["client_id"])
            if existing is not None and set(existing.redirect_uris) != set(entry["redirect_uris"]):
                logger.warning(
                    "Pre-registered client %s exists with different redirect URIs; "
                    "update it with the owner role", entry["client_id"])
    return inserted
