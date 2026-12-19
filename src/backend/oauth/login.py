"""Login, consent, and SSO hook of the authorization server (task 6.3).

Flow: ``/oauth/authorize`` validates the request and calls ``begin_login``.
The pending request is kept in a signed, ``HttpOnly``, ``SameSite=Lax`` cookie
together with a CSRF token. The user authenticates at ``/login`` (password or
SSO), then ``/oauth/consent`` shows the client and the scopes. Approval calls
``OAuthService.issue_authorization_code`` and redirects to the client.

The cookie holds no secret except the CSRF token. It is re-validated against
the client registry when the consent is posted.
"""
import base64
import dataclasses
import hashlib
import hmac
import html
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import parse_qsl, urlencode

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from . import identity, sso_state
from .routes import NO_STORE, PAGE_HEADERS, _form, _redirect_with, error_page, source_address
from .service import (
    AuthorizationPageError, AuthorizationRedirectError, AuthorizationRequest, OAuthError,
    OAuthService,
)
from .settings import SUPPORTED_SCOPES, SettingsError, parse_sso_mode, validate_sso_provider_url
from .throttle import LoginThrottle, ThrottleLimits

log = logging.getLogger(__name__)

COOKIE_NAME = "haccp_oauth_pending"
RESULT_COOKIE_NAME = "haccp_sso_result"
RESULT_TTL_SECONDS = 120
SSO_COMPLETE_PATH = "/login/sso/complete"
CALLBACK_HEADERS = {"Cache-Control": "no-store", "Pragma": "no-cache",
                    "Referrer-Policy": "no-referrer"}
PENDING_TTL_SECONDS = 600
MAX_FIELD = 1024

SCOPE_LABELS_FR = {
    "haccp.profile.read": "Consulter votre profil et la liste de vos établissements",
    "haccp.config.read": "Consulter la configuration (équipements, zones de nettoyage)",
    "haccp.config.write": "Modifier la configuration (établissements, équipements, zones de nettoyage)",
    "haccp.records.read": "Consulter les relevés de température et de nettoyage, et l'état du jour",
    "haccp.records.write": "Enregistrer des relevés de température et de nettoyage",
    "haccp.incidents.read": "Consulter les incidents",
    "haccp.incidents.write": "Déclarer des actions correctives et clôturer des incidents",
    "haccp.records.correct": "Corriger des relevés existants (l'original est conservé)",
    "haccp.export": "Exporter le registre",
    "haccp.audit.read": "Consulter l'historique d'audit",
}

AuditHook = Callable[[str, dict], None]


# ---- signed cookie -------------------------------------------------------

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


class CookieSigner:
    """HMAC-SHA256 over a JSON payload with an expiry. Not encrypted."""

    def __init__(self, secret: str, clock=time.time):
        if len(secret or "") < 32:
            raise SettingsError("OAUTH_COOKIE_SECRET must be at least 32 characters")
        self._key = secret.encode("utf-8")
        self._clock = clock

    def _mac(self, body: str) -> str:
        return _b64(hmac.new(self._key, body.encode(), hashlib.sha256).digest())

    def dumps(self, data: dict, ttl: int = PENDING_TTL_SECONDS) -> str:
        body = _b64(json.dumps({**data, "exp": int(self._clock()) + ttl},
                               separators=(",", ":")).encode())
        return f"{body}.{self._mac(body)}"

    def loads(self, value: Optional[str]) -> Optional[dict]:
        if not value or value.count(".") != 1:
            return None
        body, mac = value.split(".")
        if not hmac.compare_digest(self._mac(body), mac):
            return None
        try:
            data = json.loads(_unb64(body))
        except ValueError:
            return None
        if not isinstance(data, dict) or data.get("exp", 0) < self._clock():
            return None
        return data


@dataclass(frozen=True)
class LoginSettings:
    cookie_secret: str
    sso_provider_url: str = ""
    sso_mode: str = "legacy"
    sso_app_id: str = ""
    sso_app_secret: str = field(default="", repr=False)
    limits: ThrottleLimits = ThrottleLimits()

    @classmethod
    def from_env(cls, environ=None) -> "LoginSettings":
        env = environ if environ is not None else os.environ
        try:
            limits = ThrottleLimits.from_env(env)
        except ValueError as exc:
            raise SettingsError(str(exc)) from exc
        mode = parse_sso_mode(env.get("SSO_MODE"))
        provider = validate_sso_provider_url(env.get("SSO_PROVIDER_URL") or "")
        app_id = (env.get("SSO_APP_ID") or "").strip()
        app_secret = env.get("SSO_APP_SECRET") or ""
        if mode == "strict" and (not app_id or not app_secret.strip()):
            raise SettingsError("SSO_MODE=strict requires SSO_APP_ID and SSO_APP_SECRET")
        return cls(cookie_secret=env.get("OAUTH_COOKIE_SECRET", ""),
                   sso_provider_url=provider, sso_mode=mode,
                   sso_app_id=app_id, sso_app_secret=app_secret, limits=limits)


# ---- pages ---------------------------------------------------------------

_STYLE = ("body{font-family:sans-serif;max-width:34rem;margin:2rem auto;padding:0 1rem}"
          "label{display:block;margin:.8rem 0 .2rem}input[type=text],input[type=password]{width:100%;padding:.4rem}"
          "button{margin:1rem .5rem 0 0;padding:.5rem 1rem}.err{color:#a00}ul{padding-left:1.2rem}li{margin:.3rem 0}")


def _page(title: str, body: str, status: int = 200, headers: Optional[dict] = None) -> HTMLResponse:
    doc = ('<!doctype html><html lang="fr"><head><meta charset="utf-8">'
           '<meta name="viewport" content="width=device-width,initial-scale=1">'
           f"<title>{html.escape(title)}</title><style>{_STYLE}</style></head>"
           f"<body><h1>{html.escape(title)}</h1>{body}</body></html>")
    return HTMLResponse(doc, status_code=status, headers={**PAGE_HEADERS, **(headers or {})})


def render_login(csrf: str, client_name: str, *, error: str = "", sso: bool = False,
                 status: int = 200, headers: Optional[dict] = None, prefix: str = "") -> HTMLResponse:
    e = html.escape
    err = f'<p class="err" role="alert">{e(error)}</p>' if error else ""
    sso_link = (f'<p><a href="{e(prefix)}/login/sso">Se connecter avec le SSO</a></p>' if sso else "")
    body = (f"<p>L'application <strong>{e(client_name)}</strong> demande l'accès à votre compte.</p>{err}"
            f'<form method="post" action="{e(prefix)}/login">'
            f'<input type="hidden" name="csrf" value="{e(csrf)}">'
            '<label for="username">Adresse e-mail</label>'
            '<input id="username" name="username" type="text" inputmode="email" autocomplete="username" '
            'autocapitalize="none" autocorrect="off" spellcheck="false" required maxlength="255">'
            '<label for="password">Mot de passe</label>'
            '<input id="password" name="password" type="password" autocomplete="current-password" required maxlength="1024">'
            f'<button type="submit">Se connecter</button></form>{sso_link}')
    return _page("Connexion", body, status, headers)


def render_consent(csrf: str, request: AuthorizationRequest,
                   headers: Optional[dict] = None, prefix: str = "",
                   allowed: Optional[frozenset] = None) -> HTMLResponse:
    e = html.escape
    if allowed is not None:
        request = dataclasses.replace(
            request, scopes=tuple(s for s in request.scopes if s in allowed))
        if not request.scopes:
            return _page("Autorisation",
                         "<p>Votre administrateur ne vous a accordé aucune permission pour "
                         "l'accès par ChatGPT (MCP). Contactez-le pour obtenir l'accès.</p>",
                         403, headers)
    items = "".join(
        f'<li><label><input type="checkbox" name="scope" value="{e(s)}" checked> '
        f"{e(SCOPE_LABELS_FR[s])}</label></li>"
        for s in SUPPORTED_SCOPES if s in request.scopes)
    body = (f"<p>L'application <strong>{e(request.client_name)}</strong> demande l'autorisation d'agir "
            "en votre nom dans AI-HACCP. Décochez les droits que vous ne souhaitez pas accorder.</p>"
            f'<form method="post" action="{e(prefix)}/oauth/consent">'
            f'<input type="hidden" name="csrf" value="{e(csrf)}">'
            f"<ul>{items}</ul>"
            '<button type="submit" name="decision" value="approve">Autoriser</button>'
            '<button type="submit" name="decision" value="deny">Refuser</button></form>')
    return _page("Autorisation", body, 200, headers)


# ---- controller ----------------------------------------------------------

def request_params(req: AuthorizationRequest) -> dict:
    p = {"client_id": req.client_id, "redirect_uri": req.redirect_uri, "response_type": "code",
         "scope": " ".join(req.scopes), "code_challenge": req.code_challenge,
         "code_challenge_method": "S256"}
    if req.state is not None:
        p["state"] = req.state
    if req.resource is not None:
        p["resource"] = req.resource
    return p


class LoginController:
    def __init__(self, service: OAuthService, settings: LoginSettings,
                 sso_validator: Optional[identity.SsoValidator] = None,
                 audit: Optional[AuditHook] = None, throttle: Optional[LoginThrottle] = None,
                 clock=time.time):
        self.service = service
        self.settings = settings
        self.signer = CookieSigner(settings.cookie_secret, clock)
        self.throttle = throttle or LoginThrottle(service.engine, settings.limits)
        self.audit = audit
        if settings.sso_mode == "off":
            sso_validator = None
        elif sso_validator is None and settings.sso_provider_url:
            sso_validator = identity.http_sso_validator(
                settings.sso_provider_url, settings.sso_app_id, settings.sso_app_secret)
        self.sso_validator = sso_validator
        self.sso_enabled = sso_validator is not None
        self._secure = service.settings.public_base_url.startswith("https://")
        self.prefix = service.settings.path("")

    def _path(self, path: str) -> str:
        return self.prefix + path

    # -- helpers --

    def _record(self, action: str, **details) -> None:
        if self.audit is None:
            return
        try:
            self.audit(action, details)
        except Exception:
            log.exception("audit hook failed for %s", action)

    def _state(self, request: Request) -> Optional[dict]:
        state = self.signer.loads(request.cookies.get(COOKIE_NAME))
        if state is None or not isinstance(state.get("p"), dict) or not state.get("csrf"):
            return None
        return state

    def _cookie(self, response: Response, state: dict) -> Response:
        response.set_cookie(COOKIE_NAME, self.signer.dumps(state), max_age=PENDING_TTL_SECONDS,
                            path="/", httponly=True, samesite="lax", secure=self._secure)
        return response

    def _clear(self, response: Response) -> Response:
        response.delete_cookie(COOKIE_NAME, path="/", httponly=True, samesite="lax",
                               secure=self._secure)
        return response

    @staticmethod
    def _csrf_ok(state: dict, form: dict) -> bool:
        sent = form.get("csrf") or ""
        return bool(sent) and hmac.compare_digest(sent.encode(), str(state["csrf"]).encode())

    @staticmethod
    def _expired() -> HTMLResponse:
        return error_page("invalid_request")

    def _client_name(self, state: dict) -> str:
        try:
            return self.service.validate_authorization_request(state["p"]).client_name
        except Exception:
            return "l'application"

    def _redirect(self, request: Request, state: dict, location: str) -> Response:
        return self._cookie(RedirectResponse(location, status_code=303, headers=NO_STORE), state)

    # -- login (sync, run in a worker thread) --

    def check_password(self, username: str, password: str, ip: str):
        """Returns ('ok', UserIdentity), ('bad', None) or ('blocked', None)."""
        if self.throttle.is_blocked(username, ip):
            self._record("login_blocked", reason="throttled")
            return "blocked", None
        who = identity.authenticate_password(self.service.engine, username, password)
        if who is None:
            self.throttle.record_failure(username, ip)
            self._record("login_failed", method="password")
            return "bad", None
        self._record("login_succeeded", method="password", user_id=who.user_id,
                     organization_id=who.organization_id)
        return "ok", who

    def check_sso(self, sso_token: str, ip: str):
        if self.sso_validator is None:
            return "bad", None
        if self.throttle.is_blocked(None, ip):
            self._record("login_blocked", reason="throttled")
            return "blocked", None
        res = identity.resolve_sso(self.service.engine, sso_token, self.sso_validator,
                                   mode=self.settings.sso_mode)
        if res.identity is None:
            self.throttle.record_failure(None, ip)
            self._sso_refused(res.reason or "invalid", ip)
            return "bad", None
        who = res.identity
        self._record("sso_login_succeeded", user_id=who.user_id,
                     organization_id=who.organization_id, sub=res.sub, amr=list(res.amr),
                     source=ip[:64] if ip else None)
        return "ok", who

    def _sso_refused(self, reason: str, ip: str = "") -> None:
        self._record("sso_login_refused", reason=reason, source=ip[:64] if ip else None)

    # -- handlers --

    def begin_login(self, request: Request, auth_request: AuthorizationRequest) -> Response:
        """Start the browser login of a validated authorization request.

        The pending transaction is stored in the signed cookie first. With SSO enabled the
        browser goes to ``/login/sso``, which sends it to the centralized provider: an
        existing provider session is reused without asking for credentials, otherwise the
        provider shows its login page and returns to the callback. Without SSO the local
        login page is used. Both targets are GET pages under the public path prefix; the
        platform's POST-only ``/login`` API is never the target.
        """
        state = {"p": request_params(auth_request), "csrf": secrets.token_urlsafe(24)}
        use_sso = (self.sso_enabled and bool(self.settings.sso_provider_url)
                   and self.settings.sso_mode != "off")
        target = self._path("/login/sso" if use_sso else "/login")
        return self._cookie(
            RedirectResponse(target, status_code=302, headers=NO_STORE), state)

    def _login_done(self, request: Request, state: dict, who) -> Response:
        state = {"p": state["p"], "csrf": secrets.token_urlsafe(24),
                 "uid": who.user_id, "org": who.organization_id}
        return self._redirect(request, state, self._path("/oauth/consent"))

    async def login_get(self, request: Request) -> Response:
        state = self._state(request)
        if state is None:
            return self._expired()
        name = await run_in_threadpool(self._client_name, state)
        return render_login(state["csrf"], name, sso=self.sso_enabled, headers=NO_STORE,
                            prefix=self.prefix)

    async def login_post(self, request: Request) -> Response:
        state = self._state(request)
        if state is None:
            return self._expired()
        try:
            form = await _form(request)
        except OAuthError:
            return error_page("invalid_request")
        if not self._csrf_ok(state, form):
            return error_page("invalid_request", 403)
        # Mobile keyboards and autofill add leading/trailing spaces (also NBSP) to the e-mail.
        username = (form.get("username") or "").strip()[:MAX_FIELD]
        password = (form.get("password") or "")[:MAX_FIELD]
        name = await run_in_threadpool(self._client_name, state)
        if not username or not password:
            return render_login(state["csrf"], name, error="Identifiants incorrects.",
                                sso=self.sso_enabled, status=401, headers=NO_STORE,
                                prefix=self.prefix)
        outcome, who = await run_in_threadpool(
            self.check_password, username, password, source_address(request))
        if outcome == "ok":
            return self._login_done(request, state, who)
        if outcome == "blocked":
            return render_login(
                state["csrf"], name, sso=self.sso_enabled, status=429,
                error="Trop de tentatives échouées. Réessayez plus tard.",
                headers={**NO_STORE, "Retry-After": str(self.throttle.retry_after())},
                prefix=self.prefix)
        return render_login(state["csrf"], name, error="Identifiants incorrects.",
                            sso=self.sso_enabled, status=401, headers=NO_STORE,
                            prefix=self.prefix)

    async def sso_start(self, request: Request) -> Response:
        if self.settings.sso_mode == "off":
            return Response(status_code=404, headers=NO_STORE)
        state = self._state(request)
        if state is None:
            return self._expired()
        if not self.sso_enabled or not self.settings.sso_provider_url:
            return error_page("login_unavailable", 503)
        callback = self.service.settings.url("/login/sso/callback")
        if self.settings.sso_mode == "legacy":
            # Legacy: the callback (task 4.5 replaces it) still compares the raw nonce.
            nonce = secrets.token_urlsafe(24)
            sent_state = nonce
        else:
            sent_state, nonce = sso_state.issue_state(self.signer)
        params = {"redirect_uri": callback, "state": sent_state}
        if self.settings.sso_app_id:
            params["app_id"] = self.settings.sso_app_id
        target = (self.settings.sso_provider_url.rstrip("/") + "/sso/auth?" + urlencode(params))
        state = {**state, "sso": nonce}
        return self._cookie(RedirectResponse(target, status_code=302, headers=NO_STORE), state)

    def _consume_state(self, state: Optional[str]) -> Optional[str]:
        with self.service.engine.begin() as conn:
            return sso_state.consume_state(conn, self.signer, state)

    @staticmethod
    def _callback_error(status: int, extra: Optional[dict] = None) -> Response:
        response = error_page("invalid_request", status)
        response.headers.update({**CALLBACK_HEADERS, **(extra or {})})
        return response

    async def sso_callback_post(self, request: Request) -> Response:
        """POST callback: the provider auto-submits ``token`` and ``state`` in the body.

        The request is cross-site, so the Pending_Cookie (SameSite=Lax) is absent:
        the state is verified by signature and consumed once. On success the nonce
        and identity go into the short-lived ``haccp_sso_result`` cookie and the
        browser is sent to ``/login/sso/complete`` with a 303.
        """
        if self.settings.sso_mode == "off":
            return Response(status_code=404, headers=CALLBACK_HEADERS)
        if self.settings.sso_mode == "strict" and request.url.query:
            return self._callback_error(400)
        try:
            form = await _form(request)
        except OAuthError:
            return self._callback_error(400)
        token = (form.get("token") or "")[:4096]
        raw_state = form.get("state") or ""
        if not token or not raw_state:
            self._sso_refused("state" if token else "invalid", source_address(request))
            return self._callback_error(400)
        nonce = await run_in_threadpool(self._consume_state, raw_state[:4096])
        if nonce is None:
            self._sso_refused("state", source_address(request))
            return self._callback_error(403)
        outcome, who = await run_in_threadpool(self.check_sso, token, source_address(request))
        if outcome == "blocked":
            return self._callback_error(429, {"Retry-After": str(self.throttle.retry_after())})
        if outcome != "ok":
            return self._callback_error(401)
        response = RedirectResponse(self._path(SSO_COMPLETE_PATH), status_code=303, headers=CALLBACK_HEADERS)
        response.set_cookie(
            RESULT_COOKIE_NAME,
            self.signer.dumps({"nonce": nonce, "uid": who.user_id, "org": who.organization_id},
                              ttl=RESULT_TTL_SECONDS),
            max_age=RESULT_TTL_SECONDS, path="/", httponly=True, samesite="lax", secure=True)
        return response

    def _clear_result(self, response: Response) -> Response:
        response.delete_cookie(RESULT_COOKIE_NAME, path="/", httponly=True, samesite="lax",
                               secure=True)
        return response

    async def sso_complete(self, request: Request) -> Response:
        """Bind the callback result to the browser that started the login.

        Needs the Pending_Cookie (sent on this same-site GET under SameSite=Lax) and the
        result cookie, with equal nonces. Without the Pending_Cookie no code is issued.
        """
        if self.settings.sso_mode == "off":
            return Response(status_code=404, headers=CALLBACK_HEADERS)
        state = self._state(request)
        if state is None:
            return self._clear_result(self._expired())
        result = self.signer.loads(request.cookies.get(RESULT_COOKIE_NAME))
        nonce, expected = (result or {}).get("nonce"), state.get("sso")
        uid, org = (result or {}).get("uid"), (result or {}).get("org")
        if result is None or not isinstance(uid, int) or not isinstance(org, int):
            return self._clear_result(self._expired())
        if (not isinstance(nonce, str) or not isinstance(expected, str) or not expected
                or not hmac.compare_digest(nonce.encode(), expected.encode())):
            self._sso_refused("state", source_address(request))
            return self._clear_result(error_page("invalid_request", 403))
        response = self._login_done(request, state, identity.UserIdentity(uid, org))
        response.headers.update(CALLBACK_HEADERS)
        return self._clear_result(response)

    async def sso_callback(self, request: Request) -> Response:
        """GET callback. ``strict`` refuses it: tokens must not travel in URLs."""
        if self.settings.sso_mode == "off":
            return Response(status_code=404, headers=NO_STORE)
        if self.settings.sso_mode == "strict":
            return self._callback_error(400)
        state = self._state(request)
        if state is None:
            return self._expired()
        nonce = state.pop("sso", None)
        q = request.query_params
        returned_state = q.get("state")
        if not nonce or (returned_state is not None
                         and not hmac.compare_digest(returned_state.encode(), nonce.encode())):
            return error_page("invalid_request", 403)
        token = (q.get("token") or q.get("sso_token") or q.get("code") or "")[:4096]
        name = await run_in_threadpool(self._client_name, state)
        if not token:
            outcome, who = "bad", None
        else:
            outcome, who = await run_in_threadpool(self.check_sso, token, source_address(request))
        if outcome == "ok":
            return self._login_done(request, state, who)
        status, message = ((429, "Trop de tentatives échouées. Réessayez plus tard.")
                           if outcome == "blocked" else (401, "Connexion SSO refusée."))
        return self._cookie(
            render_login(state["csrf"], name, error=message, sso=self.sso_enabled,
                         status=status, headers=NO_STORE, prefix=self.prefix), state)

    def _authenticated(self, state: dict) -> bool:
        return isinstance(state.get("uid"), int) and isinstance(state.get("org"), int)

    async def consent_get(self, request: Request) -> Response:
        state = self._state(request)
        if state is None:
            return self._expired()
        if not self._authenticated(state):
            return RedirectResponse(self._path("/login"), status_code=303, headers=NO_STORE)
        try:
            auth_request = await run_in_threadpool(
                self.service.validate_authorization_request, state["p"])
        except (AuthorizationPageError, AuthorizationRedirectError):
            return error_page("invalid_request")
        allowed = await run_in_threadpool(self.service.allowed_scopes, state["uid"])
        return render_consent(state["csrf"], auth_request, headers=NO_STORE,
                              prefix=self.prefix, allowed=allowed)

    def decide(self, state: dict, approve: bool, chosen: list) -> tuple:
        """Re-validate the pending request, then deny or approve it.

        Returns the query parameters to send to the client's redirect URI, as
        ``(redirect_uri, params)``. Approval narrows the scopes to the user's
        choice and issues the code.
        """
        issuer = self.service.settings.issuer
        req = self.service.validate_authorization_request(state["p"])
        allowed = self.service.allowed_scopes(state["uid"])
        scopes = tuple(s for s in req.scopes
                       if s in set(chosen) and (allowed is None or s in allowed))
        if not approve or not scopes:
            self._record("authorization_denied", client_id=req.client_id,
                         user_id=state["uid"], organization_id=state["org"])
            return req.redirect_uri, {
                "error": "access_denied", "error_description": "the user denied the request",
                "state": req.state, "iss": issuer}
        code = self.service.issue_authorization_code(
            dataclasses.replace(req, scopes=scopes),
            user_id=state["uid"], organization_id=state["org"])
        self._record("authorization_granted", client_id=req.client_id,
                     scopes=list(scopes), user_id=state["uid"],
                     organization_id=state["org"])
        return req.redirect_uri, {"code": code, "state": req.state, "iss": issuer}

    async def consent_post(self, request: Request) -> Response:
        state = self._state(request)
        if state is None:
            return self._expired()
        if not self._authenticated(state):
            return error_page("invalid_request", 403)
        raw = (await request.body()).decode("utf-8", errors="replace")
        pairs = parse_qsl(raw, keep_blank_values=True)
        form = {}
        for k, v in pairs:
            if k != "scope":
                if k in form:
                    return error_page("invalid_request")
                form[k] = v
        if not self._csrf_ok(state, form):
            return error_page("invalid_request", 403)
        chosen = [v for k, v in pairs if k == "scope"]
        try:
            uri, params = await run_in_threadpool(
                self.decide, state, form.get("decision") == "approve", chosen)
            response = _redirect_with(uri, params)
        except AuthorizationRedirectError as exc:
            response = _redirect_with(exc.redirect_uri, {
                "error": exc.error, "error_description": exc.description,
                "state": exc.state, "iss": self.service.settings.issuer})
        except AuthorizationPageError as exc:
            response = error_page(str(exc))
        return self._clear(response)

    def router(self) -> APIRouter:
        r = APIRouter()
        r.add_api_route("/login", self.login_get, methods=["GET"], include_in_schema=False)
        r.add_api_route("/login", self.login_post, methods=["POST"], include_in_schema=False)
        r.add_api_route("/login/sso", self.sso_start, methods=["GET"], include_in_schema=False)
        r.add_api_route("/login/sso/callback", self.sso_callback, methods=["GET"],
                        include_in_schema=False)
        r.add_api_route("/login/sso/callback", self.sso_callback_post, methods=["POST"],
                        include_in_schema=False)
        r.add_api_route(SSO_COMPLETE_PATH, self.sso_complete, methods=["GET"],
                        include_in_schema=False)
        r.add_api_route("/oauth/consent", self.consent_get, methods=["GET"], include_in_schema=False)
        r.add_api_route("/oauth/consent", self.consent_post, methods=["POST"], include_in_schema=False)
        return r
