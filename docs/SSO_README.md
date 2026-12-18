# AI-HACCP SSO Integration with AI-SwAutoMorph

> **Current contract (Agentic AI Platform as Identity_Provider).** The first
> section below describes the hardened flow implemented by the spec
> `sso-agentic-ai-integration`. The sections after "Legacy flow" describe the
> older GET/token flow and are kept for reference. The HACCP login is the
> password step of the OAuth `/login` page; ChatGPT still talks OAuth/MCP to
> the AI-HACCP authorization server.

## Compatibility status (not confirmed)

ChatGPT Android and ChatGPT Plus-plan compatibility with custom MCP servers is
**not confirmed**. Nothing in this document claims it.
[`docs/feasibility/android-gate.md`](feasibility/android-gate.md) (status
NOT RUN) remains the gate. SSO work does not change that gate.

## Configuration variables

| Variable | Meaning |
|---|---|
| `SSO_PROVIDER_URL` | Base URL of the provider. Must be HTTPS, or HTTP on a loopback address. Startup fails otherwise. Empty disables SSO. |
| `SSO_MODE` | `off`: no SSO link, `/login/sso` and `/login/sso/callback` answer 404. `legacy` (default): e-mail matching, current behavior, for rollback. `strict`: all hardening applies. Password login works in every mode. |
| `SSO_APP_ID` | Application id registered at the provider. Required in `strict`; startup fails if missing. |
| `SSO_APP_SECRET` | Validation credential, sent as `Authorization: Bearer` to `POST /sso/validate`. Required in `strict`. Never log or commit it. |

See `.env.example` for the commented template. `OAUTH_COOKIE_SECRET` also
signs the SSO state and result cookie.

## POST flow (`strict` mode)

1. Browser opens `GET /login/sso`. AI-HACCP creates a signed SSO state
   (`nonce.mac`, at least 128 bits), stores the nonce in the pending cookie and
   redirects to `<provider>/sso/auth?app_id=…&redirect_uri=…&state=…`.
2. The provider checks `app_id` and the exact return URI, authenticates the user
   (with MFA) and answers with an auto-submitting form that POSTs `token` and
   `state` to `/login/sso/callback`.
3. `POST /login/sso/callback` verifies the signed state (no pending cookie
   needed: it is a cross-site POST), its age (max 10 minutes) and single use.
   It calls `POST <provider>/sso/validate` with `{"token", "app_id"}` and the
   Bearer credential.
4. AI-HACCP resolves the user by the provider's stable `sub` through an identity
   link, requires `mfa` in `amr`, and checks the user is active and has an
   organization. It stores a signed `haccp_sso_result` cookie (HttpOnly, Secure,
   SameSite=Lax, 2 minutes) and answers `303` to `/login/sso/complete`.
5. `GET /login/sso/complete` matches the state in both cookies and continues to
   the consent page. Without the pending cookie it shows the expired-request
   page and issues no code.

Tokens in the query string are rejected in `strict` mode. Callback responses
carry `Cache-Control: no-store` and `Referrer-Policy: no-referrer`. Refusals are
generic (no reason shown) and are audited without the token. Repeated failures
from one address return 429 with `Retry-After`.

## Linking users (`sub` to AI-HACCP user)

Accounts are never created from SSO. An administrator links the provider `sub`
to an existing AI-HACCP user. In `strict` mode a `sub` without a link is refused.

```bash
cd src/backend
python -m oauth.sso_links link   # create an identity link
python -m oauth.sso_links unlink # remove it; later SSO logins for that sub are refused
```

One `sub` maps to one user and one user has one link per provider. Both actions
are written to the audit log. Check the command's `--help` for exact arguments
(the CLI is delivered by task 2.2 of the spec).

## Rollout

1. Apply migration `0007` (adds `sso_identities` and `sso_state_used` only).
2. Run the provider contract tests in the Agentic AI Platform repository.
3. Create identity links for the users who need SSO.
4. Switch `SSO_MODE` from `legacy` to `strict`. To roll back, set `legacy` or `off`.
5. Manually check the POST + 303 + Lax cookie sequence on Chrome and Safari.

## Legacy flow

This demonstrates how AI-HACCP can use AI-SwAutoMorph as an SSO Identity Provider.

## How it Works

1. **User visits AI-HACCP** → Redirected to AI-SwAutoMorph for authentication
2. **User logs in** → AI-SwAutoMorph validates credentials
3. **Redirect back** → AI-HACCP receives valid token
4. **Token validation** → AI-HACCP validates token with AI-SwAutoMorph
5. **User authenticated** → Access granted to AI-HACCP

## SSO Flow

```
AI-HACCP                    AI-SwAutoMorph (SSO Provider)
    |                              |
    |---> /sso/auth?redirect_uri   |
    |                              |---> Login Page
    |                              |---> User Authentication
    |<--- redirect with token -----|
    |                              |
    |---> /sso/validate (token)    |
    |<--- user info --------------|
    |                              |
    User Authenticated
```

## API Endpoints

### AI-SwAutoMorph SSO Provider

- **`GET /sso/auth`** - Initiate SSO authentication
  - Parameters: `redirect_uri`, `client_id`
  - Redirects to login if not authenticated
  - Returns to redirect_uri with token if authenticated

- **`GET /sso/login`** - SSO login page
  - Shows login form for external applications

- **`POST /sso/authenticate`** - Process SSO login
  - Validates credentials and redirects with token

- **`POST /sso/validate`** - Validate SSO token
  - Body: `{"token": "token_value"}`
  - Returns: `{"valid": true, "user": {...}}`

## Usage Example

### 1. Start AI-SwAutoMorph (SSO Provider)
```bash
cd /home/ubuntu/ai-swautomorph
./deploy.sh
```

### 2. Start AI-HACCP (SSO Client)
```bash
cd /home/ubuntu/ai-haccp
python3 sso_integration.py
```

### 3. Test SSO Flow
1. Visit: http://localhost:3000
2. Click "Login with SSO"
3. Login with AI-SwAutoMorph credentials
4. Get redirected back to AI-HACCP with authentication

## Integration Code

```python
# Redirect to SSO provider
sso_url = f"{SSO_PROVIDER_URL}/sso/auth?redirect_uri={REDIRECT_URI}&client_id={CLIENT_ID}"
return redirect(sso_url)

# Validate token
response = requests.post(f"{SSO_PROVIDER_URL}/sso/validate", json={'token': token})
if response.json().get('valid'):
    user_info = response.json().get('user')
```

## Configuration

- **SSO Provider URL**: `https://www.swautomorph.com`
- **Client ID**: `ai-haccp`
- **Redirect URI**: `http://localhost:3000/sso/callback`

## Security Features

- ✅ Token-based authentication
- ✅ Token expiration (1 week)
- ✅ Secure token validation
- ✅ HTTPS encryption
- ✅ Session management