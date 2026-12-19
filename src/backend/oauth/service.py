"""OAuth 2.0 authorization server logic, independent of the web framework.

Every method works on SQLAlchemy Core statements against the ``haccp_auth``
engine. Codes and refresh tokens are stored only as SHA-256 digests.
"""
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

import sqlalchemy as sa

from . import hashing, pkce
from .clients import (
    MAX_NAME_LENGTH, MAX_REDIRECT_URIS, get_client, insert_client, valid_redirect_uri,
)
from .permissions import fetch_allowed_scopes
from .settings import SUPPORTED_SCOPES, OAuthSettings
from .store import oauth_codes, oauth_grants, oauth_refresh_tokens
from .tokens import (
    TokenError, TokenService, auth_code_ttl_seconds, refresh_token_ttl_days,
)


log = logging.getLogger(__name__)


class OAuthError(Exception):
    """Protocol error returned as JSON by the token, revoke, and register endpoints."""

    def __init__(self, error: str, description: str = "", status: int = 400):
        super().__init__(error)
        self.error = error
        self.description = description
        self.status = status

    def body(self) -> dict:
        out = {"error": self.error}
        if self.description:
            out["error_description"] = self.description
        return out


class AuthorizationPageError(Exception):
    """Unknown client or redirect URI mismatch: show a page, never redirect (Req 4.11)."""


class AuthorizationRedirectError(Exception):
    """Error that is reported to the client through its validated redirect URI."""

    def __init__(self, redirect_uri: str, error: str, description: str, state: Optional[str]):
        super().__init__(error)
        self.redirect_uri = redirect_uri
        self.error = error
        self.description = description
        self.state = state


@dataclass(frozen=True)
class AuthorizationRequest:
    client_id: str
    client_name: str
    redirect_uri: str
    scopes: tuple
    state: Optional[str]
    code_challenge: str
    resource: Optional[str]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class OAuthService:
    def __init__(self, engine, settings: OAuthSettings, tokens: TokenService, clock=_now,
                 audit: Optional[Callable[[str, dict], None]] = None):
        self.engine = engine
        self.settings = settings
        self.tokens = tokens
        self._clock = clock
        self.audit = audit

    def _record(self, action: str, **details) -> None:
        """Send an audit event to the hook. A failing hook never breaks the request."""
        if self.audit is None:
            return
        try:
            self.audit(action, details)
        except Exception:
            log.exception("audit hook failed for %s", action)

    # ---- metadata -------------------------------------------------------

    def metadata(self) -> dict:
        s = self.settings
        doc = {
            "issuer": s.issuer,
            "authorization_endpoint": s.url("/oauth/authorize"),
            "token_endpoint": s.url("/oauth/token"),
            "revocation_endpoint": s.url("/oauth/revoke"),
            "jwks_uri": s.url("/oauth/jwks.json"),
            "scopes_supported": list(SUPPORTED_SCOPES),
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "revocation_endpoint_auth_methods_supported": ["none"],
        }
        if s.dcr_enabled:
            doc["registration_endpoint"] = s.url("/oauth/register")
        return doc

    def jwks(self) -> dict:
        return self.tokens.jwks()

    # ---- authorization request -----------------------------------------

    def validate_authorization_request(self, params: dict) -> AuthorizationRequest:
        """Validate an /oauth/authorize request.

        Client and redirect URI are checked first. Until both are trusted the
        outcome is a page (AuthorizationPageError). After that every problem is
        reported through the registered redirect URI.
        """
        client_id = params.get("client_id") or ""
        redirect_uri = params.get("redirect_uri") or ""
        with self.engine.connect() as conn:
            client = get_client(conn, client_id)
        if client is None or not client.active:
            raise AuthorizationPageError("unknown_client")
        if redirect_uri not in client.redirect_uris:  # exact match only (Req 4.11)
            raise AuthorizationPageError("redirect_uri_mismatch")

        state = params.get("state") or None

        def fail(error: str, description: str):
            raise AuthorizationRedirectError(redirect_uri, error, description, state)

        if params.get("response_type") != "code":
            fail("unsupported_response_type", "response_type must be code")
        challenge = params.get("code_challenge") or ""
        if not challenge:
            fail("invalid_request", "code_challenge is required")
        if params.get("code_challenge_method") != "S256":
            fail("invalid_request", "code_challenge_method must be S256")
        if not pkce.is_valid_challenge(challenge):
            fail("invalid_request", "code_challenge is malformed")

        requested = tuple(dict.fromkeys((params.get("scope") or "").split()))
        scopes = requested or client.scopes
        if any(s not in SUPPORTED_SCOPES or s not in client.scopes for s in scopes):
            fail("invalid_scope", "unknown or not allowed scope")

        resource = params.get("resource") or None
        if resource is not None and resource != self.tokens.audience:
            fail("invalid_target", "unknown resource")

        return AuthorizationRequest(
            client_id=client.client_id, client_name=client.client_name,
            redirect_uri=redirect_uri, scopes=scopes, state=state,
            code_challenge=challenge, resource=resource,
        )

    def allowed_scopes(self, user_id: int, conn=None) -> Optional[frozenset]:
        """Scopes the administrator allows this user to grant, or None when unrestricted."""
        if conn is not None:
            return fetch_allowed_scopes(conn, user_id)
        with self.engine.connect() as own:
            return fetch_allowed_scopes(own, user_id)

    def issue_authorization_code(self, request: AuthorizationRequest, *,
                                 user_id: int, organization_id: int) -> str:
        """Create the grant and a single-use code after user approval. Returns the clear code.

        Called by the consent step once the user has authenticated and approved.
        """
        now = self._clock()
        code = hashing.generate_secret()
        with self.engine.begin() as conn:
            result = conn.execute(oauth_grants.insert().values(
                organization_id=organization_id, user_id=user_id, client_id=request.client_id,
                scopes=" ".join(request.scopes), created_at=now,
            ))
            grant_id = result.inserted_primary_key[0]
            conn.execute(oauth_codes.insert().values(
                code_hash=hashing.hash_secret(code), grant_id=grant_id,
                client_id=request.client_id, redirect_uri=request.redirect_uri,
                code_challenge=request.code_challenge, code_challenge_method="S256",
                resource=request.resource, created_at=now,
                expires_at=now + timedelta(seconds=auth_code_ttl_seconds()),
            ))
        return code

    # ---- token endpoint -------------------------------------------------

    def token(self, params: dict) -> dict:
        grant_type = params.get("grant_type")
        if grant_type == "authorization_code":
            action, fn = "oauth.token_exchange", self._exchange_code
        elif grant_type == "refresh_token":
            action, fn = "oauth.refresh", self._refresh
        else:
            raise OAuthError("unsupported_grant_type", "grant_type not supported")
        client_id = str(params.get("client_id") or "")[:255]
        try:
            result = self._run(fn, params)
        except OAuthError as exc:
            # Only the client id and the error code. Never the code or the token.
            self._record(action, result="failure", client_id=client_id or None,
                         error_code=exc.error)
            raise
        try:
            claims = self.tokens.verify_access_token(
                result["access_token"], now=self._clock().timestamp())
            who = {"grant_id": claims.grant_id, "user_id": claims.user_id,
                   "organization_id": claims.organization_id}
        except TokenError:
            who = {}
        self._record(action, result="success", client_id=client_id, **who)
        return result

    def _run(self, fn, params: dict) -> dict:
        """Run ``fn(conn, params)`` in one transaction.

        ``fn`` returns a result dict or an OAuthError. The error is returned
        (not raised) so that side effects such as consuming a code or revoking
        a grant on reuse are committed before the error reaches the client.
        """
        with self.engine.begin() as conn:
            outcome = fn(conn, params)
        if isinstance(outcome, OAuthError):
            raise outcome
        return outcome

    def _client_or_error(self, conn, client_id: str):
        client = get_client(conn, client_id or "")
        if client is None or not client.active:
            return OAuthError("invalid_client", "unknown client", 401)
        return client

    def _exchange_code(self, conn, p: dict):
        client_id, code = p.get("client_id"), p.get("code")
        verifier, redirect_uri = p.get("code_verifier"), p.get("redirect_uri")
        if not (client_id and code and verifier and redirect_uri):
            return OAuthError("invalid_request",
                              "client_id, code, code_verifier and redirect_uri are required")
        client = self._client_or_error(conn, client_id)
        if isinstance(client, OAuthError):
            return client
        now = self._clock()
        code_hash = hashing.hash_secret(code)

        # Single statement: only one caller can flip used_at from NULL.
        row = conn.execute(
            sa.update(oauth_codes)
            .where(oauth_codes.c.code_hash == code_hash, oauth_codes.c.used_at.is_(None))
            .values(used_at=now)
            .returning(oauth_codes.c.grant_id, oauth_codes.c.client_id,
                       oauth_codes.c.redirect_uri, oauth_codes.c.code_challenge,
                       oauth_codes.c.resource, oauth_codes.c.expires_at)
        ).first()
        if row is None:
            prior = conn.execute(
                sa.select(oauth_codes.c.grant_id, oauth_codes.c.used_at)
                .where(oauth_codes.c.code_hash == code_hash)
            ).first()
            if prior is not None and prior.used_at is not None:
                self._revoke_grant(conn, prior.grant_id, "code_reuse", now)  # Req 4.7
            return OAuthError("invalid_grant", "invalid or already used code")

        if (row.client_id != client_id or row.redirect_uri != redirect_uri
                or _aware(row.expires_at) <= now
                or not pkce.verify_s256(verifier, row.code_challenge)):
            return OAuthError("invalid_grant", "invalid code")
        resource = p.get("resource")
        if resource and resource != row.resource:
            return OAuthError("invalid_target", "resource does not match the request")

        grant = self._active_grant(conn, row.grant_id)
        if grant is None:
            return OAuthError("invalid_grant", "grant is revoked")
        return self._issue_tokens(conn, grant, grant.scopes.split(), uuid.uuid4(), now)

    def _refresh(self, conn, p: dict):
        client_id, token = p.get("client_id"), p.get("refresh_token")
        if not (client_id and token):
            return OAuthError("invalid_request", "client_id and refresh_token are required")
        client = self._client_or_error(conn, client_id)
        if isinstance(client, OAuthError):
            return client
        now = self._clock()
        token_hash = hashing.hash_secret(token)

        t = oauth_refresh_tokens
        row = conn.execute(
            sa.update(t)
            .where(t.c.token_hash == token_hash, t.c.used_at.is_(None), t.c.revoked_at.is_(None))
            .values(used_at=now)
            .returning(t.c.grant_id, t.c.family_id, t.c.expires_at)
        ).first()
        if row is None:
            prior = conn.execute(
                sa.select(t.c.grant_id, t.c.used_at).where(t.c.token_hash == token_hash)
            ).first()
            if prior is not None and prior.used_at is not None:
                self._revoke_grant(conn, prior.grant_id, "refresh_reuse", now)  # reuse detection
            return OAuthError("invalid_grant", "invalid refresh token")

        grant = self._active_grant(conn, row.grant_id)
        if grant is None or grant.client_id != client_id or _aware(row.expires_at) <= now:
            return OAuthError("invalid_grant", "invalid refresh token")

        granted = grant.scopes.split()
        allowed = self.allowed_scopes(grant.user_id, conn)
        if allowed is not None:  # an administrator may have narrowed the user's permissions
            granted = [s for s in granted if s in allowed]
        requested = (p.get("scope") or "").split()
        if requested:
            if any(s not in granted for s in requested):
                return OAuthError("invalid_scope", "scope exceeds the grant")
            granted = requested
        return self._issue_tokens(
            conn, grant, granted, uuid.UUID(str(row.family_id)), now, replaces=token_hash)

    def _issue_tokens(self, conn, grant, scopes, family_id, now, replaces: Optional[str] = None):
        refresh = hashing.generate_secret()
        new_hash = hashing.hash_secret(refresh)
        conn.execute(oauth_refresh_tokens.insert().values(
            token_hash=new_hash, grant_id=grant.id, family_id=str(family_id), created_at=now,
            expires_at=now + timedelta(days=refresh_token_ttl_days()),
        ))
        if replaces:
            conn.execute(
                sa.update(oauth_refresh_tokens)
                .where(oauth_refresh_tokens.c.token_hash == replaces)
                .values(replaced_by_hash=new_hash)
            )
        access = self.tokens.issue_access_token(
            user_id=grant.user_id, organization_id=grant.organization_id,
            scopes=scopes, grant_id=str(grant.id), now=now.timestamp(),
        )
        return {
            "access_token": access, "token_type": "Bearer",
            "expires_in": self.tokens.access_ttl_seconds,
            "refresh_token": refresh, "scope": " ".join(sorted(set(scopes))),
        }

    def _active_grant(self, conn, grant_id):
        g = oauth_grants
        grant = conn.execute(sa.select(g).where(g.c.id == grant_id)).first()
        if grant is None or grant.revoked_at is not None:
            return None
        if conn.dialect.name == "postgresql":
            # Also rejects a grant whose user became inactive.
            status = conn.execute(
                sa.text("SELECT active FROM auth_grant_status(:g)"), {"g": grant_id}
            ).first()
            if status is None or not status.active:
                return None
        return grant

    def _revoke_grant(self, conn, grant_id, reason: str, now: datetime) -> None:
        g, t = oauth_grants, oauth_refresh_tokens
        conn.execute(sa.update(g).where(g.c.id == grant_id, g.c.revoked_at.is_(None))
                     .values(revoked_at=now, revoke_reason=reason))
        conn.execute(sa.update(t).where(t.c.grant_id == grant_id, t.c.revoked_at.is_(None))
                     .values(revoked_at=now))

    def revoke_grant(self, grant_id: int, reason: str) -> None:
        with self.engine.begin() as conn:
            self._revoke_grant(conn, grant_id, reason, self._clock())

    # ---- revocation endpoint (RFC 7009) --------------------------------

    def revoke(self, params: dict) -> None:
        """Revoke the grant behind a refresh token or access token.

        Unknown tokens are accepted silently, as RFC 7009 requires. Access tokens
        are bound to their grant, so revoking the grant ends both token kinds.
        """
        token = params.get("token")
        if not token:
            raise OAuthError("invalid_request", "token is required")
        client_id = params.get("client_id")
        grant_id = None
        with self.engine.begin() as conn:
            row = conn.execute(
                sa.select(oauth_refresh_tokens.c.grant_id)
                .where(oauth_refresh_tokens.c.token_hash == hashing.hash_secret(token))
            ).first()
            if row is not None:
                grant_id = row.grant_id
            else:
                try:
                    claims = self.tokens.verify_access_token(token, now=self._clock().timestamp())
                    grant_id = int(claims.grant_id)
                except (TokenError, ValueError):
                    return
            grant = conn.execute(
                sa.select(oauth_grants.c.client_id, oauth_grants.c.user_id,
                          oauth_grants.c.organization_id).where(oauth_grants.c.id == grant_id)
            ).first()
            if grant is None or (client_id and client_id != grant.client_id):
                return
            self._revoke_grant(conn, grant_id, "token_revoked", self._clock())
        self._record("oauth.revoke", result="success", client_id=grant.client_id,
                     grant_id=str(grant_id), reason="token_revoked",
                     user_id=grant.user_id, organization_id=grant.organization_id)

    # ---- dynamic registration (RFC 7591) -------------------------------

    def register(self, metadata: dict, source: str) -> dict:
        if not self.settings.dcr_enabled:
            raise OAuthError("invalid_request", "dynamic registration is disabled", 404)
        if not isinstance(metadata, dict):
            raise OAuthError("invalid_client_metadata", "body must be a JSON object")
        if not self._within_dcr_limit(source):
            raise OAuthError("invalid_request", "too many registrations", 429)

        method = metadata.get("token_endpoint_auth_method", "none")
        if method != "none":
            raise OAuthError("invalid_client_metadata", "only public clients are supported")
        uris = metadata.get("redirect_uris")
        if (not isinstance(uris, list) or not uris or len(uris) > MAX_REDIRECT_URIS
                or not all(valid_redirect_uri(u) for u in uris)):
            raise OAuthError("invalid_redirect_uri", "redirect_uris must be HTTPS URIs")
        for key, allowed in (("grant_types", {"authorization_code", "refresh_token"}),
                             ("response_types", {"code"})):
            value = metadata.get(key)
            if value is not None and (not isinstance(value, list) or not set(value) <= allowed):
                raise OAuthError("invalid_client_metadata", f"unsupported {key}")
        name = metadata.get("client_name")
        name = name.strip()[:MAX_NAME_LENGTH] if isinstance(name, str) and name.strip() else "Client"
        scope = metadata.get("scope", "")
        scopes = scope.split() if isinstance(scope, str) else None
        if scopes is None or any(s not in SUPPORTED_SCOPES for s in scopes):
            raise OAuthError("invalid_client_metadata", "unknown scope")
        scopes = scopes or list(SUPPORTED_SCOPES)

        client_id = "dcr_" + secrets.token_urlsafe(24)
        with self.engine.begin() as conn:
            insert_client(conn, client_id=client_id, client_name=name, redirect_uris=uris,
                          scopes=scopes, registration="dynamic")
        return {
            "client_id": client_id, "client_name": name, "redirect_uris": uris,
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"], "scope": " ".join(scopes),
        }

    def _within_dcr_limit(self, source: str) -> bool:
        now = self._clock()
        window = now.replace(minute=0, second=0, microsecond=0)
        with self.engine.begin() as conn:
            count = conn.execute(sa.text(
                "INSERT INTO auth_attempts (subject_type, subject, window_start, count) "
                "VALUES ('ip', :s, :w, 1) "
                "ON CONFLICT (subject_type, subject, window_start) "
                "DO UPDATE SET count = auth_attempts.count + 1 RETURNING count"
            ), {"s": f"dcr:{source}"[:255], "w": window}).scalar()
        return count <= self.settings.dcr_max_per_hour
