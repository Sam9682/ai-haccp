"""OAuth server configuration read from the environment."""
import json
import os
from dataclasses import dataclass
from urllib.parse import urlsplit

# The ten scopes of the design, one per tool group. No wildcard.
SUPPORTED_SCOPES = (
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
)

_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


class SettingsError(ValueError):
    """Invalid OAuth configuration. Never includes secret values."""


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


SSO_MODES = ("off", "legacy", "strict")


def parse_sso_mode(value) -> str:
    """Unset means ``legacy``, the behaviour before SSO_MODE existed."""
    mode = (value or "").strip().lower() or "legacy"
    if mode not in SSO_MODES:
        raise SettingsError("SSO_MODE must be one of: off, legacy, strict")
    return mode


def validate_sso_provider_url(value: str) -> str:
    """Empty is allowed. Otherwise HTTPS, or HTTP on a loopback host (Req 11.4)."""
    url = (value or "").strip()
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError as exc:
        raise SettingsError("SSO_PROVIDER_URL is not a valid URL") from exc
    if not host or parts.query or parts.fragment or parts.username or parts.password:
        raise SettingsError("SSO_PROVIDER_URL must be a plain base URL")
    if parts.scheme != "https" and not (parts.scheme == "http" and host in _LOOPBACK):
        raise SettingsError("SSO_PROVIDER_URL must be an HTTPS URL or a loopback address")
    return url


def normalize_base_url(value: str) -> str:
    base = (value or "").strip().rstrip("/")
    if not base:
        raise SettingsError("PUBLIC_BASE_URL is not set")
    parts = urlsplit(base)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in _LOOPBACK):
        raise SettingsError("PUBLIC_BASE_URL must be an HTTPS URL")
    if not parts.hostname or parts.query or parts.fragment:
        raise SettingsError("PUBLIC_BASE_URL must be a plain base URL")
    return base


@dataclass(frozen=True)
class OAuthSettings:
    public_base_url: str
    dcr_enabled: bool = False
    preregistered_clients: tuple = ()
    dcr_max_per_hour: int = 10

    @property
    def issuer(self) -> str:
        return self.public_base_url

    def url(self, path: str) -> str:
        """Every metadata URL is built here from PUBLIC_BASE_URL (Req 5.5)."""
        return self.public_base_url + path

    @classmethod
    def from_env(cls, environ=None) -> "OAuthSettings":
        env = environ if environ is not None else os.environ
        raw = (env.get("OAUTH_PREREGISTERED_CLIENTS") or "").strip()
        clients: tuple = ()
        if raw:
            try:
                parsed = json.loads(raw)
            except ValueError as exc:
                raise SettingsError("OAUTH_PREREGISTERED_CLIENTS is not valid JSON") from exc
            if isinstance(parsed, dict):
                parsed = [parsed]
            if not isinstance(parsed, list):
                raise SettingsError("OAUTH_PREREGISTERED_CLIENTS must be a JSON list")
            clients = tuple(parsed)
        try:
            per_hour = int(env.get("OAUTH_DCR_MAX_PER_HOUR") or 10)
        except ValueError as exc:
            raise SettingsError("OAUTH_DCR_MAX_PER_HOUR must be an integer") from exc
        return cls(
            public_base_url=normalize_base_url(env.get("PUBLIC_BASE_URL", "")),
            dcr_enabled=_truthy(env.get("OAUTH_DCR_ENABLED")),
            preregistered_clients=clients,
            dcr_max_per_hour=max(1, per_hour),
        )
