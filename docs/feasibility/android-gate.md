# ChatGPT Android feasibility gate

Status: **NOT RUN.** All result fields are blank until a person runs the gate (task 14.2).

## Scope

The gate checks that ChatGPT on Android can connect to a deployed instance of the remote MCP server, complete OAuth, and call tools. Run it against a deployed HTTPS instance, with ChatGPT Web and a real Android device.

- The gate **does not block MCP server development**. It blocks product validation only (Req 28.10).
- The product is not reported as validated until the gate passes or the user accepts the limitation in writing (Req 28.1, 28.9).
- Android compatibility is not claimed until a real end-to-end write has been tested on Android (G5, Req 28.8).
- Dictation followed by sending a message is the primary Android mode. Real-time voice mode is not assumed to support tools (Req 28.7).

## Run record

| Field | Value |
|-------|-------|
| Date | |
| Tester | |
| Deployed instance URL (HTTPS) | |
| ChatGPT app version (Android) | |
| Device model | |
| Android / OS version | |
| Connector mode (pre-registered / dynamic) | |
| Client id used | |
| ChatGPT plan (Business / Enterprise / Edu) | |
| ChatGPT redirect URI (from OpenAI connector docs, recorded for task 14.3) | |
| Overall outcome (pass / fail / accepted limitation) | |

## Steps

Outcome values: `pass`, `fail`, or `n/a`. Leave blank until run.

| Step | Check | Evidence to record | Outcome | Evidence | Notes |
|------|-------|--------------------|---------|----------|-------|
| G1 | A custom MCP connector is created in ChatGPT Web on a Business, Enterprise, or Edu plan with the needed permission | Screenshot, plan name | | | |
| G2 | Client registration mode works: pre-registered, else dynamic | Mode, client id | | | |
| G3 | OAuth sign-in and consent complete from the Android app, and the installed connector is accessible | App version, device and OS | | | |
| G4 | `tools/list` shows the permitted tools | Tool names shown | | | |
| G5 | One read tool (`get_user_context`) and one write tool (`record_temperatures`) succeed from Android. The record is found in the database. | Record id, audit event id | | | |
| G6 | Dictation followed by send triggers the tools (T22) | Spoken sentence, resulting call | | | |
| G7 | Distribution path through the ChatGPT Apps SDK is checked | Notes | | | |

## Procedure

1. **G1.** In ChatGPT Web, on a Business, Enterprise, or Edu account with permission to add custom connectors, create a custom MCP connector pointing at the deployed `/mcp` URL. Record the plan name and take a screenshot.
2. **G2.** Register the client using the pre-registered mode (`OAUTH_PREREGISTERED_CLIENTS`). If that fails, try dynamic registration (`OAUTH_DCR_ENABLED`). Record the mode that worked and the client id.
3. **G3.** On the Android app, confirm the connector is available, sign in, and approve the consent screen. Record the app version, device and OS version.
4. **G4.** Ask ChatGPT on Android to list the connector tools, or inspect the tool list. Record the tool names shown.
5. **G5.** On Android, run `get_user_context` (read) and `record_temperatures` (write). Query the database to find the new row, and find the matching audit event. Record the record id and audit event id.
6. **G6 (T22).** On Android, dictate a temperature entry with the keyboard microphone, then send the message. Confirm ChatGPT calls the tool and the record is created. Record the exact spoken sentence and the resulting tool call. Do not use real-time voice mode for this step.
7. **G7.** Check the distribution path through the ChatGPT Apps SDK. Record notes.

## Failures

For any failed step, record the failing check and the cause here (Req 28.9).

| Step | Failing check | Cause | Action taken |
|------|---------------|-------|--------------|
| | | | |

- If G2 or G3 fails, record the cause. Switch registration mode if that fixes it.
- If it does not, the product is not reported as validated until the user accepts the limitation in writing.

Written acceptance of limitation (who, date, reference): 

## After the run

Task 14.3 applies the result:

- Set the default registration mode in `.env.example` (`OAUTH_DCR_ENABLED`, `OAUTH_PREREGISTERED_CLIENTS`). Until the gate runs, the default is pre-registered.
- Record the ChatGPT redirect URI in the run record above.
- Update the Android section of `docs/chatgpt-setup.md` with the confirmed steps only.
