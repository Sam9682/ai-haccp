# SSO browser check: POST, 303 and SameSite=Lax cookies

**Status: NOT RUN.** No browser check has been performed. The results table below is empty on purpose. A person must run this procedure in real Chrome and Safari and fill it in.

Spec: `sso-agentic-ai-integration`, task 9.3. Requirements: 9.1, 9.3 (see also 9.2, 9.4, 9.5).

## What this check proves

The SSO return is a cross-site POST from the Identity Provider (IdP) to `/login/sso/callback`. The service answers with a 303 to `/login/sso/complete` and sets `haccp_sso_result` (HttpOnly, Secure, SameSite=Lax, max 120 s). The earlier pending cookie `haccp_oauth_pending` (HttpOnly, SameSite=Lax, 600 s) is not sent on the cross-site POST, but must be sent on the same-site GET that follows the 303.

The design relies on these browser behaviours:

1. The cross-site POST reaches the callback **without** `haccp_oauth_pending`, and the callback still works (Req 9.1).
2. `Set-Cookie` with `SameSite=Lax` on the 303 response to a cross-site POST is **stored** by the browser.
3. The browser follows the 303 with a GET, and that GET sends **both** `haccp_sso_result` and `haccp_oauth_pending` (Req 9.3).

Behaviour 3 is the one most likely to differ between browsers. Some browsers treat a redirect chain that started from a cross-site POST as cross-site for cookie purposes.

Code references: `src/backend/oauth/login.py` (`COOKIE_NAME`, `RESULT_COOKIE_NAME`, `sso_callback_post`, `sso_complete`).

## Prerequisites

- A deployment reachable over **HTTPS** (the result cookie is `Secure`). Use staging or `docs/HTTPS_SETUP.md`. Plain `http://localhost` is not a valid test because of the `Secure` flag, and the IdP must be a different **site** (different registrable domain) from the HACCP service. Two subdomains of one domain are same-site and do **not** exercise this path.
- `SSO_MODE=strict` with `SSO_APP_ID` and `SSO_APP_SECRET` set, and the HACCP callback URL registered as the Return_URI at the IdP.
- A test user that can sign in at the IdP and is linked to a HACCP account.
- An OAuth client able to start `/oauth/authorize` (for example ChatGPT, or a manual authorize URL from `docs/chatgpt-setup.md`).
- Browsers: current desktop **Chrome** and **Safari** (macOS). Record exact versions. Optionally repeat on iOS Safari and Chrome Android.
- Clean state for each run: a new private/incognito window, with cookies cleared for both the HACCP and IdP sites.
- Safari: leave **Settings > Privacy > Prevent cross-site tracking** at its default (on) for the main run. Repeat once with it off if the main run fails.

## Procedure (repeat for each browser)

1. Open a new private window. Open DevTools:
   - Chrome: `F12`, Network tab, tick **Preserve log**.
   - Safari: Develop menu > Show Web Inspector, Network tab, enable **Preserve Log**. (Enable the Develop menu in Settings > Advanced first.)
2. Start an OAuth authorization at the HACCP service so that `haccp_oauth_pending` is set (visit the authorize URL; with SSO enabled you are sent to `<PUBLIC_BASE_URL path>/login/sso`, otherwise to `<PUBLIC_BASE_URL path>/login`, never to the platform root `/login`).
3. In Application (Chrome) or Storage (Safari) > Cookies for the HACCP host, confirm `haccp_oauth_pending` exists with HttpOnly, SameSite=Lax, and Secure when served over HTTPS. **Record: present Y/N.**
4. Click the SSO login button. The browser goes to `/login/sso`, then to the IdP `/sso/auth`. Sign in at the IdP (complete MFA if required).
5. In the Network tab find the request to `.../login/sso/callback`:
   - Method must be **POST** (not GET). The form body carries `token` and `state`; the URL has no token in its query string. **Record: method and whether the URL contains a token.**
   - Request Headers: `Cookie` must **not** contain `haccp_oauth_pending` (expected, because the POST is cross-site and the cookie is Lax). **Record: pending cookie sent Y/N.**
   - Response: status **303**, `Location: /login/sso/complete`, `Cache-Control: no-store`, `Referrer-Policy: no-referrer`, and a `Set-Cookie: haccp_sso_result=...; HttpOnly; Secure; SameSite=Lax; Max-Age=120` (Chrome/Safari may show `Expires` instead). **Record each header as seen.**
6. In the cookie panel, confirm `haccp_sso_result` was **stored** (check immediately; it expires in 2 minutes). **Record: stored Y/N.**
7. Find the next request, `GET /login/sso/complete`:
   - Request Headers `Cookie` must contain **both** `haccp_sso_result` and `haccp_oauth_pending`. **Record: each cookie sent Y/N.**
   - Response: a redirect/page to the consent screen (`/oauth/consent`), not the expired-request page.
8. Confirm the consent page renders and shows the signed-in user. Approve, and confirm the OAuth client receives an authorization code.
9. Confirm `haccp_sso_result` is deleted after step 7 (cookie panel). **Record: cleared Y/N.**

### Negative checks (each browser)

A. **Missing pending cookie (Req 9.5).** Repeat steps 1 to 6, then before step 7 would complete, delete `haccp_oauth_pending` in the cookie panel and reload `/login/sso/complete`. Expected: expired-request page, no authorization code.

B. **Replay.** After a successful run, press Back and resubmit, or re-request `/login/sso/complete`. Expected: rejected or expired page, no second code.

C. **Expiry.** Complete steps 1 to 6, wait over 2 minutes, then request `/login/sso/complete`. Expected: expired-request page.

## Pass criteria

A browser passes only if all of these hold:

- Step 5: POST, 303, expected headers, pending cookie absent from the POST.
- Step 6: `haccp_sso_result` stored.
- Step 7: both cookies sent on the GET after the 303, and consent page shown.
- Step 8: the authorization code is issued.
- Negative checks A, B and C behave as expected.

If the only failure is that `haccp_sso_result` or `haccp_oauth_pending` is missing on the post-303 GET (steps 6 or 7), the cause is the browser's cookie policy on the cross-site redirect chain. Go to the fallback.

## Results

Fill in one row per run. Leave **NOT RUN** until a person has actually executed the step.

| Browser (version, OS) | Date | Tester | Step 3 pending set | Step 5 POST + 303 + headers | Step 5 pending absent on POST | Step 6 result cookie stored | Step 7 both cookies on GET | Step 8 code issued | Neg A | Neg B | Neg C | Overall |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| Chrome (desktop) | | | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN |
| Safari (macOS) | | | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN |
| Safari, tracking prevention off (only if needed) | | | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN |
| Safari iOS (optional) | | | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN |
| Chrome Android (optional) | | | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN | NOT RUN |

Notes and screenshots / HAR file locations (HAR files contain cookies and tokens: store them privately and do not commit them):

- NOT RUN

## Fallback if the check fails

Use this only if a browser fails step 6 or step 7 because a cookie is not stored or not sent. Do not apply it for other failures, which are bugs to fix.

Introduce a **dedicated SSO cookie** for the cross-site hop only:

1. Add a cookie, for example `haccp_sso_x`, set on the 303 from the callback with `SameSite=None; Secure; HttpOnly; Path=/login/sso/complete; Max-Age<=120`. It carries only the signed result (state, identity, expiry), the same payload as `haccp_sso_result`.
2. `/login/sso/complete` reads `haccp_sso_x`, then immediately deletes it with the same attributes.
3. Keep `haccp_oauth_pending` at `SameSite=Lax` (Req 9.4). Do not weaken it. If the pending cookie is the one missing on the GET, treat that as a failure of the whole flow and re-assess with the design owner before changing it.
4. Keep every other check: signature, state match between result and pending cookie (403 on mismatch, Req 9.6), single use, 2-minute expiry, `Cache-Control: no-store`.
5. Update `design.md` and requirements 9.2 to 9.3 (they currently say SameSite=Lax), re-run this procedure, and update the table.

Trade-off: a `SameSite=None` cookie is sent on any cross-site request to its path, so keep the path narrow, the lifetime short, the value signed and single use. Nothing in it should be usable without the matching Lax pending cookie.

Rollback while this is unresolved: set `SSO_MODE=legacy` or `off` (see the rollout runbook).

## Optional local header sanity check (not a browser result)

This checks only what the server sends. It says nothing about what Chrome or Safari store or send. Replace the host and use a valid signed `token` and `state` from a real IdP return, otherwise the service rejects the request before it reaches the 303.

```sh
curl -si -X POST https://<haccp-host>/login/sso/callback \
  --data-urlencode "token=<token>" --data-urlencode "state=<state>" \
  | sed -n '1,/^\r\?$/p'
```

Expected response headers: `HTTP/... 303`, `location: /login/sso/complete`, `cache-control: no-store`, `referrer-policy: no-referrer`, and `set-cookie: haccp_sso_result=...; HttpOnly; Max-Age=120; Path=/; SameSite=lax; Secure`.
