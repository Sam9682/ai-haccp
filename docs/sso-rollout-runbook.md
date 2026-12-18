# SSO rollout and rollback runbook

Applies to the SSO integration between AI-HACCP (consumer) and Agentic AI Platform (provider). Related documents: `docs/sso-provider-contract.md`, `docs/SSO_README.md`, `docs/feasibility/android-gate.md`.

ChatGPT Android and Plus-plan compatibility with custom MCP servers is not confirmed. `docs/feasibility/android-gate.md` remains the gate and this runbook does not change it.

## Modes

| `SSO_MODE` | Behavior |
|---|---|
| `off` | SSO link hidden. `/login/sso` and `/login/sso/callback` answer 404. |
| `legacy` | Current behavior. Users are matched by e-mail. This is the default when the variable is unset. |
| `strict` | Matching by `sub` through an Identity_Link, `mfa` required in `amr`, state binding, POST callback. Requires `SSO_APP_ID` and `SSO_APP_SECRET`. |

Password login stays available in every mode (Req 11.5). `SSO_PROVIDER_URL` must be HTTPS or a loopback address, otherwise the service refuses to start.

## Rollout

Run the steps in this order. Do not start a step before the previous one is checked.

### 1. Back up and apply the migration

1. Take a database backup (`scripts/backup/backup-scheduler.sh`, or `pg_dump` of the AI-HACCP database).
2. Apply the migration as `haccp_owner`:
   ```bash
   DATABASE_URL_OWNER=... HACCP_APP_PASSWORD=... HACCP_AUTH_PASSWORD=... scripts/db/migrate.sh
   ```
   This runs `alembic upgrade head`, which includes `0007_sso_identities`.
3. Check: `alembic current` shows `0007_sso_identities`. Tables `sso_identities` and `sso_state_used` exist, and function `auth_find_user_by_sso(text)` exists. Existing users and OAuth grants are unchanged (Req 11.6). Only `haccp_auth` has access to the two new tables.

The migration is additive. Deploying it with `SSO_MODE=off` or `legacy` changes no login behavior.

### 2. Apply the provider contract

Done in the Agentic AI Platform repository, following `docs/sso-provider-contract.md`:

1. Register the application in the Application_Registry: `app_id`, validation credential (stored hashed), and the exact Return_URI (`https://<haccp-host>/login/sso/callback`, HTTPS only).
2. Deploy the provider changes: POST form delivery on `/sso/auth`, application-bound single-use login tickets (5 minutes at most), `sub` and `amr` in the validation response, suspended-user check, independent tickets.
3. Run the provider contract tests (`tests/provider_contract/`) against the provider. Do not continue until they all pass.

### 3. Deploy AI-HACCP with `SSO_MODE=off`

Set in the environment of the HACCP_Auth_Service:

```
SSO_MODE=off
SSO_PROVIDER_URL=https://<provider-host>
SSO_APP_ID=<app_id>
SSO_APP_SECRET=<validation credential>
```

Keep `SSO_APP_SECRET` in the secret store, not in the repository or logs. Restart the service.

Check: the service starts, password login and the consent flow work, `/login/sso` answers 404 and the login page shows no SSO link.

### 4. Check `legacy` mode

1. Set `SSO_MODE=legacy` and restart.
2. With a test user whose provider e-mail matches an AI-HACCP user, run a full login from the SSO link through to the consent page.
3. Confirm password login still works.

`legacy` matches by e-mail, so enable it only for this check, on a test environment or with a short window. Set the mode back to `off` if the check does not pass.

### 5. Create the Identity_Links

For each user who will use SSO, an administrator runs, from `src/backend`:

```bash
python -m oauth.sso_links link --admin ADMIN_EMAIL --user USER_EMAIL --sub PROVIDER_SUB
```

Get `PROVIDER_SUB` from the provider's user record, not from an e-mail address. One `sub` maps to one user and one user has one link. Each creation writes an `sso_link_created` audit entry.

Check: list the rows of `sso_identities` and compare them with the expected user list. To remove a wrong link:

```bash
python -m oauth.sso_links unlink --admin ADMIN_EMAIL (--user USER_EMAIL | --sub PROVIDER_SUB)
```

### 6. Browser check (task 9.3)

Before `strict` goes to real users, confirm the POST, 303 and Lax cookie sequence on Chrome and Safari (see the section below). Do not enable `strict` if either browser lands on the expired-request page.

### 7. Switch to `strict`

1. Set `SSO_MODE=strict` and restart. The service refuses to start if `SSO_APP_ID` or `SSO_APP_SECRET` is missing, or if the provider URL is not HTTPS or loopback.
2. Run a full login as a linked user with MFA, from ChatGPT Web.
3. Check the audit log: an `sso_login_succeeded` entry with user, organization, `sub` and `amr`. Check that no entry or log line contains a token or the application credential.
4. Check the refusals: a user without a link and a user without `mfa` both get the generic "Connexion SSO refusée" page, with `sso_login_refused` entries (`no_link`, `mfa_required`).
5. Watch the refusal rate and 429 responses for the first day.

## Rollback

Rollback needs no database change. Change the variable and restart the HACCP_Auth_Service.

| Situation | Action |
|---|---|
| `strict` blocks legitimate users (provider problem, missing links, MFA not asserted) | Set `SSO_MODE=legacy`. E-mail matching returns. Password login is unaffected. |
| SSO must stop entirely (security concern, provider outage) | Set `SSO_MODE=off`. The SSO link disappears and the SSO endpoints answer 404. |
| Wrong link created | Run `oauth.sso_links unlink`. Later SSO logins for that `sub` are refused. |

Notes:

- `legacy` restores the weaker e-mail matching. Use it only as a short step back, and prefer `off` when the cause is a suspected compromise.
- Sessions and OAuth grants already issued stay valid. To cut them, use the existing token revocation procedure.
- Identity_Links are kept when the mode changes, so a later return to `strict` needs no re-linking.

### Migration downgrade

Downgrade only when the tables must be removed, and only after setting `SSO_MODE=off` (or `legacy`, which does not read links).

```bash
alembic downgrade 0006_roles_grants_rls
```

Scope (Req 11.7): the downgrade drops the function `auth_find_user_by_sso(text)`, the table `sso_state_used` and the table `sso_identities`. It changes nothing else. Users, OAuth grants, audit entries and the grants of other tables stay as they are.

Consequences:

- All Identity_Links are lost. Back up `sso_identities` first (`pg_dump -t sso_identities`) if they will be needed again. Audit entries `sso_link_created` stay as a record of who was linked.
- `strict` cannot run without the tables. Never downgrade while `SSO_MODE=strict`.
- After a downgrade, running `scripts/db/migrate.sh` again recreates empty tables.

## Browser check record (task 9.3)

Procedure, on a test environment with a linked MFA user and `SSO_MODE=strict`:

1. Start an OAuth authorization from ChatGPT Web (or the test client) to reach `/login`.
2. Click the SSO link and authenticate at the provider.
3. Observe: the provider returns a form POST to `/login/sso/callback`, the service answers 303 to `/login/sso/complete`, and the browser reaches `/oauth/consent` without the expired-request page.
4. In developer tools, confirm `haccp_oauth_pending` and `haccp_sso_result` are `SameSite=Lax`, and that no URL in the sequence contains the token.

If the Lax cookie is not sent after the cross-site POST and 303, the fallback in the design is `SameSite=None; Secure` on a dedicated SSO pending cookie only. Do not apply it without a design update.

| Browser | Version | Date | Result | Tester |
|---|---|---|---|---|
| Chrome | | | NOT RUN | |
| Safari | | | NOT RUN | |
