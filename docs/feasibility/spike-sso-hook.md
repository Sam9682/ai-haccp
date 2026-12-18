# Spike: SSO and password hook for the OAuth login page

Task 1.2, requirement 4.3. Proof of concept: `src/backend/oauth/spike_identity_hook.py` (7 checks pass, run with the backend dependencies installed: `python src/backend/oauth/spike_identity_hook.py` from the repository root).

## What exists today

Both logins live inline in `src/backend/main.py` and end by issuing the legacy HS256 JWT (`SECRET_KEY` from `JWT_SECRET`, default `"your-secret-key"`, 30 minutes). There is no reusable function and no server-side session or cookie. The only state is the JWT kept by the React app.

| Flow | Location | Behavior |
|------|----------|----------|
| Password | `login()`, `POST /auth/login` | Looks up `User.email`, checks the hash with `pwd_context.verify` (bcrypt), falls back to unsalted `sha256` hex (used by the demo/admin user), then issues the JWT. |
| SSO | `sso_login()`, `POST /auth/sso` | Takes `sso_token` or `token` from the body, **does not validate it**, and always logs in as `sso_user@demo.com` (auto-created in org "SSO Users", role `user`, `password_hash="sso_user"`). |
| SSO redirect | `Login.js` `redirectToSso()` | Browser goes to `https://agentic-ai-plateform.com:8081/sso/auth?redirect_uri=...`. The provider returns `?token=`/`?sso_token=`/`?code=`, and the frontend posts it to `/auth/sso`. |
| Intended validation | `docs/SSO_README.md`, `docs/SSO_INTEGRATION_FIX.md` | `POST {SSO provider}/sso/validate` with `{"token": ...}` returns `{"valid": true, "user": {"email", "username", ...}}`. Not implemented in the backend. |

## Findings that affect the OAuth server

1. **`/auth/sso` cannot be reused.** Any string logs in as one shared demo user. Calling it from the OAuth login page would let anyone obtain a grant for that account. The hook must validate the token with the provider's `/sso/validate`.
2. **No `is_active` check** in `/auth/login` or `/auth/sso`. Requirement 4.13 needs one, and the hook must add it.
3. **Admin alias bug.** `(User.email == "admin@..." and credentials.email.lower() == "admin")` uses Python `and` on a SQL expression, so the `admin` shortcut never matches. Only the full email works. The hook uses plain email lookup. The spec calls the identifier "username"; in this schema it is the email.
4. **Unsalted sha256 fallback** is the stored hash for the demo/admin users. The hook keeps it for compatibility (compared in constant time) and the finding is for the audit (task 1.3).
5. **Auto-creating SSO users** puts users in an organization with no membership. The hook looks users up only, and a first SSO login for an unknown email returns no user. Whether to provision accounts is a product decision.
6. **SSO provider URL is inconsistent**: `https://agentic-ai-plateform.com:8081` (frontend), `https://www.swautomorph.com` (SSO_README), `http://ai-swautomorph.swautomorph.com:5002` (SSO_INTEGRATION_FIX). The hook needs a single `SSO_PROVIDER_URL` setting, and the real endpoint must be confirmed with the provider's owner.
7. The `redirect_uri` the provider accepts is the frontend root, not an `auth`-service URL. A new redirect URI (`{PUBLIC_BASE_URL}/login/sso/callback`) must be registered with the provider for client id `ai-haccp`.

## Hook to implement in `oauth/` (task 6.3)

```python
def authenticate_password(db, email, password) -> int | None
def authenticate_sso(db, sso_token, validate: Callable[[str], dict | None]) -> int | None
```

Both return the user id or `None`, and neither issues a JWT. The proof of concept shows the exact logic: active user lookup by email, `verify_password` (bcrypt then sha256), SSO token validated through an injectable `validate`.

## Calling it from the separate `auth` process

- **Do not import `main.py`.** It creates the FastAPI app, registers startup hooks that create the admin user, and reads `JWT_SECRET`. Import only `models`, plus a small `oauth/identity.py` holding the two functions above. `main.py`'s `/auth/login` can later call the same `verify_password`.
- `database.py` builds the engine from `DATABASE_URL` at import and defaults to SQLite. The `auth` service needs its own engine from the `haccp_auth` role URL, so it should not import `database.py` as is.
- With RLS (task 2.7) the user lookup runs before any tenant is known, so it must go through the `auth_find_user` security-definer function. The sketch above queries `users` directly, which only works before RLS.
- `passlib[bcrypt]` is pinned in the backend requirements. The `auth` image shares the code base, so no new dependency. Pin `bcrypt<4.1` or upgrade passlib if the installed pair warns, as I needed in this spike.
- SSO flow on the login page: `/login` stores the pending authorize request in a signed cookie, redirects to the provider with the callback URI, and `/login/sso/callback` validates the token server-side (`requests.post(.../sso/validate)`), calls `authenticate_sso`, then continues to the consent page. The browser never carries the legacy JWT.
- The legacy frontend keeps working unchanged.

## Decision

Feasible. The password hook is a direct extraction of existing logic. The SSO hook needs the provider's validation endpoint, which the current backend does not call, so task 6.3 depends on confirming the provider URL and registering the callback URI. If the provider cannot be confirmed, ship password login only and keep SSO disabled behind a setting.
