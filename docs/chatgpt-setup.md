# ChatGPT connector setup

This guide explains how to add the AI-HACCP remote MCP server to ChatGPT as a custom connector, sign in, approve scopes, and revoke access.

> **Android status: not confirmed.** Android compatibility is **not claimed**. The Android feasibility gate (`docs/feasibility/android-gate.md`, steps G1 to G7) has not passed. Nothing in the Android section below is a verified procedure. See [Android](#android-not-yet-confirmed).

Related documents: [`chatgpt-instructions.md`](chatgpt-instructions.md) (behavioral instructions for ChatGPT, in French), [`mcp-tools.md`](mcp-tools.md) (tool reference), [`deployment.md`](deployment.md) (server deployment), [`architecture.md`](architecture.md) (OAuth flow and design).

## Before you start

You need:

- A deployed AI-HACCP instance reachable over HTTPS. Its public address is the value of `PUBLIC_BASE_URL` on the server. The MCP endpoint is `<PUBLIC_BASE_URL>/mcp`.
- A HACCP account on that instance, with a Role (Operator, Manager or Client_Admin) in at least one establishment.
- A ChatGPT plan and permission that allow custom MCP connectors. The feasibility gate targets Business, Enterprise and Edu plans (G1). Availability on other plans is not verified here. Check OpenAI's current connector documentation, because the menu names and plan rules change.
- Client registration set up on the server. By default the ChatGPT client is pre-registered through `OAUTH_PREREGISTERED_CLIENTS`. Dynamic registration is available only when `OAUTH_DCR_ENABLED` is set. The server administrator tells you which applies. The ChatGPT redirect URI comes from OpenAI's documentation at deployment time and is recorded by the administrator. It is not fixed in this repository.

## Add the connector (ChatGPT Web)

The exact labels depend on the current ChatGPT interface. Follow OpenAI's documentation if they differ from the steps below.

1. Open ChatGPT in a web browser and go to the connector settings where custom MCP connectors are created. Developer mode or an administrator permission may be required.
2. Create a custom MCP connector.
3. Enter the MCP server URL: `<PUBLIC_BASE_URL>/mcp`. The server publishes its OAuth metadata at `<PUBLIC_BASE_URL>/.well-known/oauth-protected-resource` and `<PUBLIC_BASE_URL>/.well-known/oauth-authorization-server`, so ChatGPT discovers the sign-in endpoints from the URL alone.
4. Choose OAuth as the authentication method. If the interface asks for a client ID, use the one your administrator gives you (pre-registered mode). Leave it empty if the interface registers the client automatically (dynamic mode).
5. Save the connector. ChatGPT starts the sign-in flow.

## Sign in

1. ChatGPT opens the AI-HACCP sign-in page on your server.
2. Enter your existing HACCP username and password. No separate credential is created for ChatGPT.
3. The consent page appears (see below).

If sign-in fails repeatedly, the account or the source address may be temporarily locked by the server's login limits. Wait, then retry, or ask your administrator.

## Approve scopes

The consent page lists ten scopes in French, with one line each. ChatGPT requests all ten by default. You may untick any of them, in particular the write scopes.

| Scope | Allows |
|-------|--------|
| `haccp.profile.read` | See your profile and your establishments |
| `haccp.config.read` | Read establishment, equipment and cleaning zone configuration |
| `haccp.config.write` | Create or change establishments, equipment and cleaning zones |
| `haccp.records.read` | Read temperature and cleaning records, daily status and missing controls |
| `haccp.records.write` | Record temperatures and cleanings |
| `haccp.incidents.read` | Read incidents |
| `haccp.incidents.write` | Record corrective actions and close incidents |
| `haccp.records.correct` | Correct a record (the original is kept) |
| `haccp.export` | Export registers |
| `haccp.audit.read` | Read the audit history |

Notes:

- ChatGPT only sees the tools whose scope you approved. A tool called without its scope fails with `ACCESS_DENIED` naming the missing scope.
- Scopes are not roles. Even with a scope, the server refuses an action your Role does not permit, and it returns `ACCESS_DENIED`.
- To change the approved scopes, revoke the access and connect again.

After you approve, ChatGPT stores the connection. Access tokens are short-lived and renewed automatically. Start a conversation and ask ChatGPT to identify you to confirm the connection works. If the answer is a tool error, see [Common problems](#common-problems).

## Provide the behavioral instructions

Paste or attach the content of `docs/chatgpt-instructions.md` in the ChatGPT instructions that apply to the connector's conversations. These instructions help ChatGPT behave consistently. They are a behavioral aid only. The guarantees (validation, permissions, compliance evaluation, audit) are enforced by the server.

## Quick start prompt (paste once, French)

To configure ChatGPT on a smartphone (for example Android) without editing project instructions, paste the ready-made start prompt once at the beginning of a new conversation. It checks the connector, guides sign-in, loads your establishment and lists today's controls. See [`chatgpt-prompt-demarrage.md`](chatgpt-prompt-demarrage.md).

## Revoke access

Either of these ends ChatGPT's access. The server checks the grant on every request, so revocation applies on the next call.

- **By the user:** open `<PUBLIC_BASE_URL>/account/grants`, sign in, and revoke the ChatGPT grant.
- **By a Client_Admin:** a Client_Admin can revoke any grant of the tenant from the server's administration function. A user who leaves the organization or is deactivated also loses access immediately.

You can also remove the connector in ChatGPT, but that does not by itself revoke the grant on the server. Revoke it on the server as well. After revocation, ChatGPT calls fail with `AUTH_REQUIRED` until you connect again.

## Common problems

| Symptom | Cause | Remedy |
|---------|-------|--------|
| `AUTH_REQUIRED` or a sign-in prompt appears again | Sign-in expired or the grant was revoked | Reconnect the connector and sign in again, then repeat the request. Nothing was recorded by the refused call. |
| `ACCESS_DENIED` naming a scope | The scope was not approved | Revoke the access, connect again, and tick the scope. |
| `ACCESS_DENIED` with a Role reason | Your Role does not allow the action in that establishment | Ask a Manager or Client_Admin, or request a different Role. |
| `ACCESS_DENIED` with `ESTABLISHMENT_REQUIRED` | You belong to several establishments and none was named | Name the establishment in your request. |
| `ACCESS_DENIED` with `NO_ESTABLISHMENT_MEMBERSHIP` | Your account has no reachable establishment, or the organization has none yet | Ask a Client_Admin to attach you to an establishment, or to create one (`create_establishment`). |
| `MISSING_CONFIGURATION` | The establishment lacks equipment, thresholds or other configuration | Complete the configuration through the first-use onboarding. |
| Connector cannot be created or the sign-in page shows a redirect error | The client or redirect URI is not registered on the server | Ask the administrator to check `OAUTH_PREREGISTERED_CLIENTS` or `OAUTH_DCR_ENABLED`. |
| Server unavailable | Network or server failure | The recording is not confirmed. Retry later and check the daily status before assuming anything was saved. |

## Android (not yet confirmed)

**Android compatibility is not claimed.** The feasibility gate has not been run. This project does not state that ChatGPT on Android can connect to this server until a real end-to-end write has been tested on an Android device (gate step G5).

What is and is not established:

- Not confirmed: that the custom connector is available in the Android app, that OAuth sign-in and consent complete there, that the permitted tools are listed, that a read tool and a write tool run, and that dictation followed by sending a message triggers the tools (gate steps G3 to G6).
- Not assumed: real-time voice mode is not assumed to support tools. The intended interaction is dictation into the text field, then sending the message.
- Not confirmed: the distribution path through the ChatGPT Apps SDK (G7).

What you can try, as an experiment only:

- Connectors are normally created in ChatGPT Web. A connector added there may or may not appear in the Android app with the same account. This is the point the gate must check. Do not rely on it for real food-safety records until the gate passes.
- If you test it, record your results in `docs/feasibility/android-gate.md`: date, app version, device and OS version, connector mode (pre-registered or dynamic), plan, and the outcome of each step.

Until the gate passes, use ChatGPT Web for any recording that matters. When the gate passes on a real device, this section will be replaced by the steps that were confirmed, with the app version and device they were confirmed on.

If the gate fails at registration or sign-in (G2 or G3), the cause will be recorded in the gate file. The product is then not reported as validated until the project owner accepts the limitation in writing.

## Regulatory note

Technical operation of the connector does not establish regulatory compliance. Compliance must be validated independently.
