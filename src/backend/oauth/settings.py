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


PRM_WELL_KNOWN = "/.well-known/oauth-protected-resource"


def _public_url(name: str, value: str) -> str:
    """Validate an externally advertised URL: HTTPS on the default port 443.

    A non-default port is refused (except for loopback development) so a legacy
    published port can never be advertised to OAuth clients. Internal
    service URLs (``mcp-server:8001``, ``auth:8002``) are never read here.
    """
    url = (value or "").strip().rstrip("/")
    if not url:
        raise SettingsError(f"{name} is not set")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise SettingsError(f"{name} is not a valid URL") from exc
    loopback = parts.hostname in _LOOPBACK
    if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
        raise SettingsError(f"{name} must be an HTTPS URL")
    if not parts.hostname or parts.query or parts.fragment or parts.username or parts.password:
        raise SettingsError(f"{name} must be a plain URL")
    if port is not None and not loopback and not (parts.scheme == "https" and port == 443):
        raise SettingsError(f"{name} must use the default HTTPS port 443, not {port}")
    return url


@dataclass(frozen=True)
class PublicUrls:
    """Externally advertised identifiers, separate from internal service addresses.

    ``base_url``   where this application's OAuth endpoints and exports are reachable
                   (PUBLIC_BASE_URL, may carry the platform prefix /admin/ai-haccp).
    ``issuer``     OAuth issuer and authorization server identifier (OAUTH_ISSUER).
    ``resource``   public MCP URL, the RFC 9728 resource identifier (MCP_PUBLIC_RESOURCE_URL).
    ``resource_metadata_url``  URL put in the WWW-Authenticate challenge
                   (MCP_RESOURCE_METADATA_URL).
    ``audience``   ``aud`` of issued tokens, validated by the MCP server (OAUTH_TOKEN_AUDIENCE).
                   It must equal ``resource`` so the resource identifier, the OAuth ``resource``
                   parameter, the token audience and token validation never disagree.

    With only PUBLIC_BASE_URL set the values are the historical ones:
    issuer=base, resource=audience=base/mcp, metadata=base/.well-known/oauth-protected-resource.
    """
    base_url: str
    issuer: str
    resource: str
    resource_metadata_url: str
    audience: str

    @property
    def resource_path(self) -> str:
        return urlsplit(self.resource).path

    @property
    def metadata_paths(self) -> tuple:
        """Local paths that must answer with the protected resource metadata."""
        paths = [PRM_WELL_KNOWN, PRM_WELL_KNOWN + "/mcp"]
        for candidate in (PRM_WELL_KNOWN + self.resource_path,
                          urlsplit(self.resource_metadata_url).path):
            if candidate.startswith(PRM_WELL_KNOWN) and candidate not in paths:
                paths.append(candidate)
        return tuple(paths)

    @classmethod
    def from_env(cls, environ=None) -> "PublicUrls":
        env = environ if environ is not None else os.environ
        base = _public_url("PUBLIC_BASE_URL", env.get("PUBLIC_BASE_URL", ""))
        issuer = _public_url("OAUTH_ISSUER", env.get("OAUTH_ISSUER") or base)
        explicit_resource = (env.get("MCP_PUBLIC_RESOURCE_URL") or "").strip()
        resource = _public_url("MCP_PUBLIC_RESOURCE_URL", explicit_resource or base + "/mcp")
        metadata = (env.get("MCP_RESOURCE_METADATA_URL") or "").strip()
        if metadata:
            metadata = _public_url("MCP_RESOURCE_METADATA_URL", metadata)
        elif explicit_resource:
            rp = urlsplit(resource)  # RFC 9728 section 3.1: well-known segment before the path
            metadata = f"{rp.scheme}://{rp.netloc}{PRM_WELL_KNOWN}{rp.path}"
        else:
            metadata = base + PRM_WELL_KNOWN
        audience = _public_url("OAUTH_TOKEN_AUDIENCE", env.get("OAUTH_TOKEN_AUDIENCE") or resource)
        if audience != resource:
            raise SettingsError(
                "OAUTH_TOKEN_AUDIENCE must equal MCP_PUBLIC_RESOURCE_URL (the resource identifier)")
        return cls(base_url=base, issuer=issuer, resource=resource,
                   resource_metadata_url=metadata, audience=audience)


@dataclass(frozen=True)
class OAuthSettings:
    public_base_url: str
    dcr_enabled: bool = False
    preregistered_clients: tuple = ()
    dcr_max_per_hour: int = 10
    issuer_url: str = ""  # empty: the issuer is public_base_url

    @property
    def issuer(self) -> str:
        return self.issuer_url or self.public_base_url

    @property
    def issuer_metadata_paths(self) -> tuple:
        """RFC 8414 well-known paths of the authorization server metadata."""
        path = urlsplit(self.issuer).path
        paths = ["/.well-known/oauth-authorization-server"]
        if path:
            paths.append("/.well-known/oauth-authorization-server" + path)
        return tuple(paths)

    def url(self, path: str) -> str:
        """Every endpoint URL is built here from PUBLIC_BASE_URL (Req 5.5)."""
        return self.public_base_url + path

    def path(self, path: str) -> str:
        """Browser-facing path of an endpoint, including the platform prefix.

        PUBLIC_BASE_URL may carry a prefix (``/admin/ai-haccp``). A root-relative
        ``/login`` would leave it and reach another application on the same host.
        """
        return urlsplit(self.public_base_url).path + path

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
        urls = PublicUrls.from_env(env)
        return cls(
            public_base_url=urls.base_url,
            issuer_url=urls.issuer,
            dcr_enabled=_truthy(env.get("OAUTH_DCR_ENABLED")),
            preregistered_clients=clients,
            dcr_max_per_hour=max(1, per_hour),
        )
