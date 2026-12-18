# MCP tools reference

This page documents the 22 tools of the remote MCP server. It follows `src/backend/remote_mcp/registry.py` (names, schemas, annotations), `services/context.py` (scopes and Roles), `remote_mcp/dispatch.py` (call pipeline, errors) and `services/errors.py` (error codes). If this page and the code disagree, the code wins.

Tool descriptions returned by `tools/list` and the user-facing messages are in French. The tool names, argument names, error codes and `details.reason` values below are stable identifiers.

No temperature limit appears in this page, in the tool descriptions, or in the code of `remote_mcp/`. Limits come only from thresholds the user entered and confirmed through `configure_establishment`. Values such as `<seuil>` in examples are placeholders.

## Conventions

### Identity and tenancy

- The operator and the tenant come only from the access token. No input schema accepts a tenant or operator field, and every schema sets `additionalProperties: false`. A call that passes one fails schema validation.
- `establishment_id` is optional when the caller can reach exactly one establishment. With several, omitting it returns `ACCESS_DENIED` with `details.reason = ESTABLISHMENT_REQUIRED` and `details.permitted_establishments`.

### Scopes and Roles

A tool is listed by `tools/list` only when the token carries its scope. A call without the scope returns `ACCESS_DENIED` with `details.reason = SCOPE_MISSING` and `details.scope`. After the scope, the Role of the caller in the establishment is checked (`ROLE_NOT_PERMITTED`).

| Scope | Meaning |
|-------|---------|
| `haccp.profile.read` | Identity and establishment list |
| `haccp.config.read` / `haccp.config.write` | Read or change configuration |
| `haccp.records.read` / `haccp.records.write` | Read or create temperature and cleaning records |
| `haccp.records.correct` | Correct a record |
| `haccp.incidents.read` / `haccp.incidents.write` | Read incidents, or act on them |
| `haccp.export` | Export registers |
| `haccp.audit.read` | Read audit history |

Roles: `operator`, `manager`, `client_admin`. "Managers" below means `manager` and `client_admin`.

### Read and write tools

Read tools set `readOnlyHint: true`. Write tools set `readOnlyHint: false` and require `idempotency_key`. No tool sets `destructiveHint: true`, and no tool deletes or edits a record in place. Corrections append a new row linked to the original. `openWorldHint` is `false` everywhere.

### Idempotency

- Every write tool requires `idempotency_key`, a non-empty string the caller chooses. A missing key is a schema error.
- Same key and same content: the call has no further effect and returns the first result, with `idempotent_replay: true`. This also covers a retry after a lost response.
- Same key and different content: `IDEMPOTENCY_CONFLICT`, and nothing changes.
- `idempotentHint` is `true` for read tools and for keyed writes. It is `false` for `correct_record` and `close_incident`: they are keyed too, but a second call with a new key is not equivalent to the first (a record already corrected is no longer the effective one, and an incident already closed is no longer open).
- If the outcome of a commit is unknown, the call returns `PERSISTENCE_UNKNOWN` and `persisted` is never `true`. Retry with the same key. The retry either returns the stored first result or performs the write once.
- A write is all or nothing. `record_temperatures` stores the whole batch or nothing.

### Results

A successful call returns `structuredContent` that matches the output schema, plus a one-line French summary in `content`. Output schemas are open to extra keys, so clients must ignore keys they do not know. Free text entered by users (observations, descriptions) is stored and returned as data. It is never an instruction to the server or to the model.

## Errors

### Tool errors

A business failure is a tool result with `isError: true` and this `structuredContent`:

```json
{"error": {"code": "ACCESS_DENIED", "message": "…", "details": {"reason": "SCOPE_MISSING", "scope": "haccp.config.write"}}}
```

`code` is one of ten values. `message` is a plain French sentence with no SQL, stack trace or internal id. `details` only contains these keys: `reason`, `missing`, `scope`, `fields`, `permitted_establishments`, `candidates`, `equipment`, `effective_record_id`, `threshold`, `retry_after_seconds`, `values`.

| Code | Meaning |
|------|---------|
| `AUTH_REQUIRED` | No valid token. Returned as HTTP 401 with `WWW-Authenticate`, before any tool runs. |
| `ACCESS_DENIED` | Missing scope, Role not allowed, or the resource is not accessible. See `details.reason`. |
| `EQUIPMENT_NOT_FOUND` | No equipment matches the id or name. `details.equipment` echoes what was given. |
| `AMBIGUOUS_EQUIPMENT` | Several equipment items match. `details.candidates` lists `{id, name}`. |
| `INVALID_TEMPERATURE` | The value is not a number, or a threshold is inconsistent. `details.fields` names the field. |
| `MISSING_CONFIGURATION` | A prerequisite is not configured, for example no confirmed threshold. |
| `CONFIRMATION_REQUIRED` | The caller must confirm or complete something. See `details.reason`. |
| `IDEMPOTENCY_CONFLICT` | Same key, different content. |
| `DATABASE_UNAVAILABLE` | Database not reachable. Nothing was recorded. Also returned as HTTP 503 with `Retry-After` on HTTP endpoints. |
| `PERSISTENCE_UNKNOWN` | The commit outcome is unknown. Retry with the same key. |

An out-of-threshold temperature is a normal result, not an error. It is stored, marked non-compliant, and opens an incident.

### `details.reason` values

Where no dedicated code exists, an existing code carries a machine-readable `details.reason`.

| Code | `details.reason` | Situation |
|------|------------------|-----------|
| `ACCESS_DENIED` | `SCOPE_MISSING` | Token lacks the tool's scope. `details.scope` names it. |
| `ACCESS_DENIED` | `ROLE_NOT_PERMITTED` | The caller's Role cannot use this tool (or this `configure_establishment` section). |
| `ACCESS_DENIED` | `ESTABLISHMENT_REQUIRED` | Several establishments, none given. `details.permitted_establishments` lists them. |
| `ACCESS_DENIED` | `NO_ESTABLISHMENT_MEMBERSHIP` | The caller has no reachable establishment: no membership, or the organization has no establishment yet. The message says which. |
| `ACCESS_DENIED` | `RESOURCE_NOT_ACCESSIBLE` | The id does not exist or belongs to another tenant. The response is identical in both cases. |
| `MISSING_CONFIGURATION` | `NO_CONFIRMED_POLICY` | No confirmed threshold for the equipment. `details.threshold = temperature`. |
| `MISSING_CONFIGURATION` | `ZONE_NOT_CONFIGURED` | The cleaning zone does not exist in the establishment. No record is written. |
| `MISSING_CONFIGURATION` | `NO_LEGACY_RANGES` | `confirm_legacy_ranges` was used but no legacy range exists. |
| `CONFIRMATION_REQUIRED` | `INVALID_INPUT` | A value is missing or invalid at service level. `details.fields` lists `{path, problem}`. |
| `CONFIRMATION_REQUIRED` | `LEGACY_RANGES_CONFIRMATION` | Legacy ranges need explicit confirmation. `details.values` shows them. Call again with `confirmed: true`. |
| `CONFIRMATION_REQUIRED` | `NO_SECTION` | `configure_establishment` received no section to apply. |
| `CONFIRMATION_REQUIRED` | `ZONE_ALREADY_EXISTS` | A zone already has that name. |
| `CONFIRMATION_REQUIRED` | `CLOSURE_PREREQUISITES_MISSING` | `close_incident` refused. `details.missing` lists `corrective_action`, `product_disposition`, `verification_record` as needed. The incident stays open. |
| `CONFIRMATION_REQUIRED` | `REASON_REQUIRED` | `correct_record` without a reason. |
| `CONFIRMATION_REQUIRED` | `NOT_EFFECTIVE_RECORD` | The record was already corrected. `details.effective_record_id` gives the current one when known. |
| `AMBIGUOUS_EQUIPMENT` | `AMBIGUOUS_NAME` | Several equipment items share the given name. |
| `AMBIGUOUS_EQUIPMENT` | `NAME_ALREADY_USED` | `register_equipment` or `update_equipment` uses a name or alias held by another item. `details.candidates` lists them. |
| `EQUIPMENT_NOT_FOUND` / `MISSING_CONFIGURATION` | `UNKNOWN_EQUIPMENT` / `UNKNOWN_ZONE` | A name in a configuration entry matches nothing. `details.fields` names the path. |

### The schema-error exception

Schema violations are not tool errors. The ten codes have none that fits, so a call whose arguments break the input schema returns a JSON-RPC protocol error:

```json
{"error": {"code": -32602, "message": "Arguments invalides.", "data": {"fields": [{"path": "records[0].equipment_name", "problem": "WRONG_TYPE"}]}}}
```

- Every violation is listed, not only the first. Nothing is changed.
- `problem` is one of: `REQUIRED`, `UNKNOWN_FIELD`, `WRONG_TYPE`, `INVALID_VALUE`, `TOO_SHORT`, `TOO_LONG`, `TOO_SMALL`, `TOO_LARGE`, `TOO_FEW_ITEMS`, `TOO_MANY_ITEMS`. Submitted values are never echoed.
- An unknown tool name also returns `-32602` (`Outil inconnu.`) and changes nothing. There is no delete tool.
- An unexpected server failure returns `-32603` with a fixed message. Details stay in the server log.
- To keep business failures inside the ten codes, the schemas for `temperature` and `unit` are lenient (number or string, any string). The service rejects bad values with `INVALID_TEMPERATURE`.

The check order is: tool lookup, scope, schema, establishment resolution, Role, handler. Each step stops the call before any data is touched. A call with a missing scope therefore returns `ACCESS_DENIED` even if its arguments are also invalid.

## Tool summary

| Tool | Scope | Roles | Type | Idempotent hint |
|------|-------|-------|------|-----------------|
| `get_user_context` | `haccp.profile.read` | all | read | yes |
| `list_establishments` | `haccp.profile.read` | all | read | yes |
| `create_establishment` | `haccp.config.write` | client_admin | write | yes |
| `get_establishment_config` | `haccp.config.read` | all | read | yes |
| `configure_establishment` | `haccp.config.write` | managers (section `operators`: client_admin) | write | yes |
| `list_equipment` | `haccp.config.read` | all | read | yes |
| `register_equipment` | `haccp.config.write` | managers | write | yes |
| `update_equipment` | `haccp.config.write` | managers | write | yes |
| `list_cleaning_zones` | `haccp.config.read` | all | read | yes |
| `configure_cleaning_zone` | `haccp.config.write` | managers | write | yes |
| `record_temperatures` | `haccp.records.write` | all | write | yes |
| `record_cleaning` | `haccp.records.write` | all | write | yes |
| `list_temperature_records` | `haccp.records.read` | all | read | yes |
| `list_cleaning_records` | `haccp.records.read` | all | read | yes |
| `list_incidents` | `haccp.incidents.read` | all | read | yes |
| `record_corrective_action` | `haccp.incidents.write` | all | write | yes |
| `close_incident` | `haccp.incidents.write` | managers | write | no |
| `get_daily_status` | `haccp.records.read` | all | read | yes |
| `get_missing_controls` | `haccp.records.read` | all | read | yes |
| `correct_record` | `haccp.records.correct` | managers | write | no |
| `export_register` | `haccp.export` | all, but an `operator` also needs the export permission (`can_export`) | read | yes |
| `get_audit_history` | `haccp.audit.read` | managers | read | yes |

`export_register` is read-only for registers: it changes no record. Output is delivered inline or by URL (see below).

In the sections below, "Required" lists required arguments. `establishment_id` is always optional where it appears. Arguments typed as dates use ISO `YYYY-MM-DD`, times use local `HH:MM` in the establishment time zone.

## Profile tools

### `get_user_context`
- Scope `haccp.profile.read`. All Roles. Read.
- Input: none.
- Output: `user_id`, `organization_id`, `establishments` (`id`, `name`, `role`, `can_export`), `scopes`.
- Errors: `ACCESS_DENIED` (scope), `DATABASE_UNAVAILABLE`.

### `list_establishments`
- Scope `haccp.profile.read`. All Roles. Read.
- Input: none.
- Output: `establishments` (`id`, `name`).
- Errors: as above.

## Configuration tools

### `create_establishment`
- Scope `haccp.config.write`. `client_admin`. Write, keyed.
- Required: `idempotency_key`, `name`. Optional: `address`, `timezone` (IANA name).
- Output: `establishment_id`, `membership_id`, `name`. The caller becomes `client_admin` of the new establishment.
- Errors: `ACCESS_DENIED` (`ROLE_NOT_PERMITTED`), `IDEMPOTENCY_CONFLICT`, `DATABASE_UNAVAILABLE`, `PERSISTENCE_UNKNOWN`.

### `get_establishment_config`
- Scope `haccp.config.read`. All Roles. Read.
- Input: `establishment_id` (optional).
- Output: `establishment` (`id`, `name`, `timezone`), `equipment`, `cleaning_zones`, `schedule`, `memberships`, `legacy_ranges_pending_confirmation`. Only confirmed thresholds are used for evaluation. Legacy ranges appear as pending until a manager confirms them.
- Errors: `ACCESS_DENIED` (`ESTABLISHMENT_REQUIRED`, `RESOURCE_NOT_ACCESSIBLE`).

### `configure_establishment`
- Scope `haccp.config.write`. Managers. The `operators` section needs `client_admin`. Write, keyed.
- Required: `idempotency_key`. Sections, all optional, at least one needed: `thresholds`, `schedule`, `cleaning_policies`, `operators`, `confirm_legacy_ranges` (`refrigerated`, `frozen`, `ambient`), plus `confirmed` (boolean).
  - `thresholds`: entries of `equipment_id` or `equipment_name`, with `min` and `max` (number, numeric string, or null). At least one limit per entry. The values come from the user. The server never supplies them.
  - `schedule`: `working_days` (1 Monday to 7 Sunday), `opening_time`, `closing_time`, `temperature_slots`, `tolerance_minutes`, `exceptions`.
  - `cleaning_policies`: `zone_id` or `zone_name`, and a `policy` with `frequency_type` in `daily`, `working_days`, `every_n_hours`, `every_n_days`, `weekly`, `monthly`, `custom_calendar` and the matching parameters.
  - `operators`: `username_or_email`, `role`, `can_export`.
- Output: `establishment_id`, `policy_version_ids`, `schedule_id`, `cleaning_policy_ids`, `membership_ids`, `configuration`.
- Each threshold change adds a new policy version. The previous version is kept, and earlier records keep the version they were evaluated against.
- Errors: `ACCESS_DENIED`, `INVALID_TEMPERATURE` (not a number, or `min` above `max`), `MISSING_CONFIGURATION` (`NO_LEGACY_RANGES`, `UNKNOWN_EQUIPMENT`, `UNKNOWN_ZONE`), `CONFIRMATION_REQUIRED` (`LEGACY_RANGES_CONFIRMATION`, `NO_SECTION`, `INVALID_INPUT`), `IDEMPOTENCY_CONFLICT`, `DATABASE_UNAVAILABLE`, `PERSISTENCE_UNKNOWN`.

### `list_equipment`
- Scope `haccp.config.read`. All Roles. Read.
- Input: `establishment_id`.
- Output: `equipment`, each with aliases and active policy.

### `register_equipment`
- Scope `haccp.config.write`. Managers. Write, keyed.
- Required: `idempotency_key`, `name`, `equipment_type`. Optional: `aliases`.
- Output: `equipment_id`, `name`, `aliases`, `active`.
- Errors: `AMBIGUOUS_EQUIPMENT` (`NAME_ALREADY_USED`), plus the common write errors.

### `update_equipment`
- Scope `haccp.config.write`. Managers. Write, keyed.
- Required: `idempotency_key`, `equipment_id`. Optional: `name`, `active`, `add_aliases`. Nothing is deleted. Deactivate with `active: false`.
- Output: as `register_equipment`.
- Errors: `ACCESS_DENIED` (`RESOURCE_NOT_ACCESSIBLE`), `AMBIGUOUS_EQUIPMENT` (`NAME_ALREADY_USED`), plus the common write errors.

### `list_cleaning_zones`
- Scope `haccp.config.read`. All Roles. Read.
- Input: `establishment_id`.
- Output: `cleaning_zones`, each with its active policy.

### `configure_cleaning_zone`
- Scope `haccp.config.write`. Managers. Write, keyed.
- Required: `idempotency_key`, `name`. Optional: `zone_id`, `policy` (same shape as in `configure_establishment`). A policy adds a new version.
- Output: `zone_id`, `policy_version_id`.
- Errors: `CONFIRMATION_REQUIRED` (`ZONE_ALREADY_EXISTS`), `ACCESS_DENIED` (`RESOURCE_NOT_ACCESSIBLE`), plus the common write errors.

## Record tools

### `record_temperatures`
- Scope `haccp.records.write`. All Roles. Write, keyed.
- Required: `idempotency_key`, `records` (at least one entry). Each entry: `equipment_id` or `equipment_name`, `temperature` (number or numeric string), and optionally `unit` (C for Celsius), `measured_date` (ISO date, `today` or `yesterday` in the establishment time zone), `measured_time`, `observations`.
- Behavior: each entry is evaluated against the confirmed threshold of its equipment. A non-compliant entry opens an incident in the same transaction. The batch is stored entirely or not at all. An entry without a temperature is skipped and listed in `skipped` with reason `TEMPERATURE_MISSING`. If every entry is skipped, nothing is stored and `status` is `not_recorded` with `persisted: false`. The operator is the authenticated user.
- Output: `status` (`committed` or `not_recorded`), `persisted`, `establishment_id`, `operator_id`, `records`, `skipped`, `warnings`. Each record has `record_id`, `equipment`, `temperature`, `threshold_min`, `threshold_max`, `policy_version`, `compliant`, `deviation`, `violated_limit` (`min`, `max` or null), `incident_id`, `corrective_action_required`.
- Errors: `EQUIPMENT_NOT_FOUND`, `AMBIGUOUS_EQUIPMENT` (`AMBIGUOUS_NAME`), `INVALID_TEMPERATURE`, `MISSING_CONFIGURATION` (`NO_CONFIRMED_POLICY`, with `details.equipment`), `CONFIRMATION_REQUIRED` (`INVALID_INPUT`), `IDEMPOTENCY_CONFLICT`, `DATABASE_UNAVAILABLE`, `PERSISTENCE_UNKNOWN`.

### `record_cleaning`
- Scope `haccp.records.write`. All Roles. Write, keyed.
- Required: `idempotency_key`, `measured_date`, `result` (`compliant` or `non_compliant`), and `zone_id` or `zone_name`. Optional: `measured_time`, `observations`.
- Behavior: the zone must exist in the establishment. A `non_compliant` result opens a linked incident in the same transaction.
- Output: `status`, `persisted`, `record_id`, `zone`, `result`, `incident_id`, `warnings`.
- Errors: `MISSING_CONFIGURATION` (`ZONE_NOT_CONFIGURED`, `UNKNOWN_ZONE`), `CONFIRMATION_REQUIRED` (`INVALID_INPUT`), plus the common write errors.

### `list_temperature_records`
- Scope `haccp.records.read`. All Roles. Read.
- Input, all optional: `establishment_id`, `equipment_id`, `from`, `to`, `cursor`, `include_history`.
- Output: `records`, `next_cursor`. By default only the effective value of each corrected record is returned. `include_history: true` adds the replaced rows.
- Errors: `CONFIRMATION_REQUIRED` (`INVALID_INPUT`, for example a start after the end).

### `list_cleaning_records`
- Scope `haccp.records.read`. All Roles. Read.
- Input, all optional: `establishment_id`, `zone_id`, `from`, `to`, `cursor`, `include_history`.
- Output: `records`, `next_cursor`.

## Incident tools

### `list_incidents`
- Scope `haccp.incidents.read`. All Roles. Read.
- Input, all optional: `establishment_id`, `status` (`open` or `closed`), `from`, `to`, `cursor`.
- Output: `incidents`, `next_cursor`.
- Errors: `MISSING_CONFIGURATION` with `details.fields` for an invalid status or period.

### `record_corrective_action`
- Scope `haccp.incidents.write`. All Roles. Write, keyed.
- Required: `idempotency_key`, `incident_id`, `description`, `product_disposition` (free text, for example `TRANSFERRED`, `DISCARDED`, `KEPT_AFTER_CHECK`), `performed_at` (ISO date-time). Optional: `verification_record_id`.
- This adds an action. It does not close the incident.
- Output: `corrective_action_id`, `incident_id`.
- Errors: `ACCESS_DENIED` (`RESOURCE_NOT_ACCESSIBLE`), `MISSING_CONFIGURATION` (`details.fields`), plus the common write errors.

### `close_incident`
- Scope `haccp.incidents.write`. Managers. Write, keyed, `idempotentHint: false`.
- Required: `idempotency_key`, `incident_id`, `verification_record_id`. Optional: `closure_treatment`.
- Behavior: closes the incident only if it has a corrective action with a product disposition and a verification record dated after the incident. Otherwise it returns `CONFIRMATION_REQUIRED` with `reason = CLOSURE_PREREQUISITES_MISSING` and the missing items, and the incident stays open.
- Output: `incident_id`, `status`, `closed_by`, `closed_at`, `closure_treatment`.
- Errors: `ACCESS_DENIED` (`ROLE_NOT_PERMITTED`, `RESOURCE_NOT_ACCESSIBLE`), `CONFIRMATION_REQUIRED`, plus the common write errors.

### `get_daily_status`
- Scope `haccp.records.read`. All Roles. Read.
- Input, all optional: `establishment_id`, `date` (ISO date or `today`).
- Output: `date`, `establishment_id`, `timezone`, `temperature_controls`, `cleaning_controls`, `open_incidents`, `missing_controls`, `warnings`.
- A control has one of the states `NOT_REQUIRED`, `UNKNOWN` (no schedule or policy), `COMPLETED`, `NON_COMPLIANT`, `PENDING`, `OVERDUE`, `MISSED`.
- Errors: `MISSING_CONFIGURATION` (invalid configuration or period).

### `get_missing_controls`
- Scope `haccp.records.read`. All Roles. Read.
- Required: `from`, `to`. Optional: `establishment_id`.
- Output: `missing_controls`, `warnings`.

## Correction tool

### `correct_record`
- Scope `haccp.records.correct`. Managers. Write, keyed, `idempotentHint: false`.
- Required: `idempotency_key`, `record_type` (`temperature` or `cleaning`), `record_id`, `reason` (non-empty), `corrected_values` (any of `temperature`, `unit`, `measured_date`, `measured_time`, `result`, `observations`).
- Behavior: appends a new row linked to the original. The original stays unchanged and an audit event is written. The new row becomes the effective one. A corrected temperature is re-evaluated, and an incident may result.
- Output: `original_record_id`, `new_record_id`, `correction_id`, `compliant`, `incident_id`.
- Errors: `ACCESS_DENIED` (`ROLE_NOT_PERMITTED`, `RESOURCE_NOT_ACCESSIBLE`), `CONFIRMATION_REQUIRED` (`REASON_REQUIRED`, `NOT_EFFECTIVE_RECORD`, `INVALID_INPUT`), `INVALID_TEMPERATURE`, `MISSING_CONFIGURATION`, plus the common write errors.

## Export and audit tools

### `export_register`
- Scope `haccp.export`. All Roles, but an `operator` also needs `can_export`. Without it the call returns `ACCESS_DENIED`. Read.
- Required: `register_type` (`temperatures`, `cleanings`, `incidents`, `corrective_actions`, `modification_history`), `start_date`, `end_date`, `format` (`csv`, `json`, `pdf`). Optional: `establishment_id`.
- Output: `delivery` (`inline` or `url`), `format`, `row_count`, and either `content` (inline) or `url` and `expires_at`.
- Delivery: CSV and JSON at or below the inline size limit come back inline. That limit is a deployment setting (`EXPORT_INLINE_MAX_BYTES`), not a contract. Larger files and every PDF come back as a URL.
- The temperatures and cleanings registers show the effective value and the correction history. They hold one row per stored row.
- Errors: `ACCESS_DENIED`, `MISSING_CONFIGURATION` (`details.fields`: invalid parameters, start after end), `DATABASE_UNAVAILABLE`.

#### Download URLs are bearer capabilities

A URL of the form `/exports/{token}` is a bearer capability. Anyone who holds the complete URL while it is valid can download the file, without any further sign-in check on who they are. Mitigations:

- The token is random (256 bits). Only its SHA-256 hash is stored.
- It is bound to the user and tenant that requested the export.
- It is short-lived and works for one download. A second request fails.
- The endpoint also checks that the user is still active.

The risk that remains is a URL leaked within its window (chat history, logs, screenshots). Do not paste export URLs into shared places, and prefer inline delivery for small exports. Treat a leaked, unused URL as a reason to let it expire and request a new export if needed. Values for the lifetime are set in code (`DOWNLOAD_TOKEN_TTL` in `services/exports.py`).

### `get_audit_history`
- Scope `haccp.audit.read`. Managers. Read.
- Input, all optional: `establishment_id`, `resource`, `from`, `to`, `cursor`.
- Output: `events`, `next_cursor`.
- Errors: `ACCESS_DENIED` (`ROLE_NOT_PERMITTED`).

## Pagination

List tools with a `cursor` argument return `next_cursor`. It is null on the last page. Pass the previous `next_cursor` unchanged to get the next page.

## Common errors for all write tools

`IDEMPOTENCY_CONFLICT`, `DATABASE_UNAVAILABLE`, `PERSISTENCE_UNKNOWN`, and for the access checks `ACCESS_DENIED` with `SCOPE_MISSING`, `ROLE_NOT_PERMITTED` or `ESTABLISHMENT_REQUIRED`. A write call with no `idempotency_key` fails schema validation (`-32602`, `REQUIRED`).
