# Requirements Document

## Introduction

This feature turns the existing AI-HACCP application into a remote MCP (Model Context Protocol) service that ChatGPT, including the ChatGPT Android app, can use to configure establishments and to record and query food-safety data (refrigeration temperatures, cleaning, incidents, corrective actions, registers). The feature extends the current FastAPI backend (`src/backend`), keeps the existing REST API and the existing stdio MCP server working, and adds a multi-tenant data model with PostgreSQL row-level security, a built-in OAuth 2.0 authorization server, a remote MCP server exposing exactly 22 tools, an acceptance suite (T01–T24), and ChatGPT behavioral instructions.

Goal: a daily check takes under 30 seconds of interaction. The primary Android interaction mode is dictation followed by sending a message. MVP scope covers establishment configuration, refrigeration records, cleaning records, incidents, corrective actions, and register export. A native Android app, a speech engine, a proprietary chatbot, and extra LLM infrastructure are out of scope. Regulatory compliance must be validated independently of technical compliance.

Decisions taken during clarification:

- A tenant is the existing `organizations` table, which uses integer IDs. A new `establishments` table belongs to a tenant.
- Schema changes extend existing tables and are additive and non-destructive. Existing tables and the REST API keep working.
- The OAuth 2.0 authorization server is built into the backend and reuses the existing users and SSO login.
- All 22 MCP tools and the full T01–T24 acceptance suite are in scope.
- A feasibility gate checks that ChatGPT on Android can connect and call tools. It blocks product validation, not MCP server development.
- The legacy React frontend becomes optional through a Docker Compose profile.
- The `shared` git submodule has not been audited and is recorded as a dependency.
- The existing `UserTemperatureRange` model hardcodes default thresholds. This conflicts with the rule that no threshold is applied silently, and this feature resolves that conflict.
- The existing stdio MCP server (`src/backend/mcp_server.py`) and its 11 tools stay unchanged as a legacy interface. The new remote server exposes exactly the 22 tools listed in Requirement 8.

## Glossary

- **MCP_Server**: The new remote Model Context Protocol server exposed over HTTPS at the `/mcp` endpoint. It serves the 22 MCP_Tools and runs no SQL supplied by a client.
- **Legacy_Stdio_Server**: The existing stdio MCP server in `src/backend/mcp_server.py` and its 11 tools (log_temperature, get_temperature_logs, add_product, get_products, report_incident, log_cleaning, get_compliance_status, add_supplier, get_usage_report, receive_material, clean_room).
- **MCP_Tool**: A named operation exposed by the MCP_Server, typed by a JSON Schema input and a structured result.
- **Tool_Catalogue**: The 22 MCP_Tools listed in Requirement 8.
- **Business_Services**: The backend service layer that implements compliance, incident, schedule, and register logic. The MCP_Server and the REST_API both call it.
- **Authorization_Server**: The OAuth 2.0 authorization server built into the backend.
- **Resource_Server**: The MCP_Server acting as an OAuth 2.0 protected resource.
- **Client**: An OAuth 2.0 public client, such as ChatGPT. ChatGPT is treated as an untrusted client.
- **Access_Token**: A short-lived bearer token issued by the Authorization_Server.
- **Refresh_Token**: A long-lived token used to obtain a new Access_Token.
- **Scope**: A named permission granted to a Client.
- **PKCE**: Proof Key for Code Exchange, using the S256 challenge method.
- **Tenant**: A customer account, stored in the existing `organizations` table with an integer primary key.
- **Establishment**: A physical site belonging to exactly one Tenant, stored in the `establishments` table, with a timezone that defaults to Europe/Paris.
- **Tenant_Context**: The Tenant and the permitted Establishments derived server-side from the authenticated user and the Access_Token.
- **Membership**: The link between a user, a Tenant, optionally an Establishment, and a Role.
- **Role**: One of Operator, Manager, or Client_Admin.
- **Operator**: The Role that enters data. Operator identity always comes from authentication.
- **Manager**: The Role that can also rectify records, close incidents, and modify thresholds.
- **Client_Admin**: The Role that can do everything a Manager can do and can also manage users.
- **Equipment**: A refrigeration unit or similar controlled item, with a name, a type, and voice aliases.
- **Voice_Alias**: A spoken name registered for an Equipment, for example "frigo légumes".
- **Temperature_Policy**: A versioned set of thresholds (minimum, maximum, unit) for an Equipment in an Establishment.
- **Threshold**: A numeric limit used to decide whether a measurement complies. Thresholds come from the Temperature_Policy of the Establishment.
- **Temperature_Record**: A stored temperature measurement with policy version, compliance flag, source, threshold minimum and maximum, and an optional link to the record it supersedes.
- **Cleaning_Zone**: A named area of an Establishment that is cleaned on a schedule.
- **Cleaning_Policy**: A versioned definition of the frequency and protocol for a Cleaning_Zone.
- **Cleaning_Record**: A stored cleaning event with zone, date, time when known, operator, result, and observations.
- **Control_Schedule**: The configured calendar (working days, hours, exceptions) and control frequencies, slots, and time tolerance for an Establishment.
- **Control_Status**: One of PENDING, COMPLETED, OVERDUE, MISSED, NON_COMPLIANT, NOT_REQUIRED, or UNKNOWN.
- **Non_Conformity**: A measurement that falls outside the applicable Threshold.
- **Incident**: A record created for a Non_Conformity and linked to the initial record.
- **Corrective_Action**: A declared action taken in response to an Incident, with product disposition, verification record, and time performed.
- **Correction**: A rectification of an earlier record that keeps the original and adds a new linked record with a reason.
- **Audit_Event**: A persistent record of a write operation or security-relevant event.
- **Idempotency_Key**: A client-supplied key that makes a retried write request produce no duplicate.
- **Register_Export**: A file generated from the database for a register type and period.
- **Measured_Date**: The real date of a measurement.
- **Measured_Time**: The time of a measurement as declared by the user, which may be empty.
- **Measured_At**: The full timestamp of a measurement when it is known.
- **Recorded_At**: The server timestamp of when a record was stored.
- **Migration**: A versioned, additive database schema change script.
- **REST_API**: The existing HTTP API implemented in `src/backend/main.py`.
- **Legacy_Frontend**: The existing React application in `src/frontend`.
- **Acceptance_Suite**: The automated tests T01 to T24 defined in Requirement 27.
- **Feasibility_Gate**: A documented manual check that ChatGPT on Android can complete the OAuth flow and call MCP_Tools against a deployed instance.
- **ChatGPT_Instructions**: The French document `docs/chatgpt-instructions.md`, a behavioral aid for ChatGPT.
- **Shared_Submodule**: The git submodule `shared`, sourced from `https://github.com/Sam9682/ai-swautomorph--shared.git`.
- **User_Temperature_Range**: The existing `user_temperature_ranges` table and `UserTemperatureRange` model.
- **Edge_Proxy**: The nginx service that terminates public HTTPS.
- **Metrics_Endpoint**: The protected `/metrics` endpoint that exposes Prometheus metrics.

## Requirements

### Requirement 1: Data model extension

**User Story:** As a food-business operator, I want my data grouped by tenant and establishment, so that each site's records are kept separate and traceable.

#### Acceptance Criteria

1. THE Migration SHALL use the existing `organizations` table, with its integer primary key, as the Tenant table.
2. WHERE an existing table already stores the same concept as a required logical table, THE Migration SHALL extend that table with additive columns and SHALL not create a duplicate table.
3. THE Migration SHALL provide the following logical tables, creating each one that does not already exist: establishments, users, memberships, equipment, equipment_aliases, temperature_policies, temperature_records, cleaning_zones, cleaning_policies, cleaning_records, control_schedules, incidents, corrective_actions, record_corrections, audit_events, and idempotency_keys.
4. THE Migration SHALL create `establishments` with an integer primary key, a required foreign key to `organizations.id`, a name, a timezone defaulting to Europe/Paris, and created and updated timestamps.
5. THE Migration SHALL store `temperature_policies` and `cleaning_policies` as versioned rows, so that a change creates a new version and keeps the earlier version.
6. THE Migration SHALL give `temperature_records` the columns policy version, compliant, source, supersedes_id, threshold_min, and threshold_max.
7. THE Migration SHALL use composite foreign keys that include the tenant identifier, so that a child row cannot reference a parent row of a different Tenant.
8. THE Migration SHALL create indexes for tenant, establishment, equipment, and date lookups used by the Tool_Catalogue.
9. THE Migration SHALL contain only additive operations (create table, add nullable column, create index, create policy), and SHALL contain no drop, rename, or type-narrowing operation on existing objects.
10. WHEN a Migration is applied to a database that already contains data, THE Migration SHALL preserve every existing row in every existing table.
11. WHEN a Migration is applied a second time, THE Migration SHALL complete without error and without changing the schema.
12. WHEN a record is created through the REST_API for a user that belongs to exactly one Establishment, THE System SHALL store that Establishment's ID on the record.
13. IF a user belongs to more than one Establishment and an MCP_Tool call does not identify one, THEN THE MCP_Server SHALL reject the call with an error that lists the permitted Establishments.

### Requirement 2: Tenant isolation and row-level security

**User Story:** As a tenant administrator, I want other tenants to be unable to see or change my data, so that my records stay confidential.

#### Acceptance Criteria

1. THE MCP_Server SHALL derive the Tenant_Context from the validated Access_Token and the Membership records, and SHALL ignore any tenant identifier in tool arguments.
2. WHEN an MCP_Tool call carries an `establishment_id` outside the Tenant_Context, THE MCP_Server SHALL return the error code ACCESS_DENIED and SHALL not change any data.
3. THE Migration SHALL enable PostgreSQL row-level security with tenant-based policies on every business table.
4. THE System SHALL connect the application to PostgreSQL with a database role that has neither the superuser attribute nor the BYPASSRLS attribute and that does not own the business tables.
5. WHEN the MCP_Server opens a database transaction, THE MCP_Server SHALL set the Tenant_Context for that transaction before running any query.
6. WHEN an MCP_Tool reads data, THE MCP_Server SHALL return only rows whose tenant matches the Tenant_Context.
7. WHEN an MCP_Tool writes data, THE MCP_Server SHALL store the Tenant and Establishment from the Tenant_Context.
8. IF an MCP_Tool call references a record that belongs to a different Tenant, THEN THE MCP_Server SHALL return an error that does not reveal whether the record exists.
9. WHERE a user is restricted to specific Establishments, THE MCP_Server SHALL limit reads and writes to those Establishments.

### Requirement 3: Existing REST API and legacy stdio server preserved

**User Story:** As an existing user, I want the current web application, API, and stdio MCP server to keep working, so that adopting the remote MCP server does not disrupt my daily use.

#### Acceptance Criteria

1. THE REST_API SHALL keep every existing endpoint path, request schema, and response schema that exists before this feature.
2. WHEN a Migration has been applied, THE REST_API SHALL return the same status code and body shape for existing endpoints as before the Migration.
3. THE Legacy_Stdio_Server SHALL keep serving its 11 existing tools with unchanged names, arguments, and result shapes.
4. THE System SHALL not require the Legacy_Stdio_Server to expose any of the 22 MCP_Tools.
5. THE System SHALL run the existing automated backend tests without new failures after the Migration is applied.

### Requirement 4: OAuth 2.0 authorization server

**User Story:** As a ChatGPT user, I want to sign in with my existing HACCP account, so that ChatGPT can act on my behalf without a separate credential.

#### Acceptance Criteria

1. THE Authorization_Server SHALL implement the Authorization Code grant with PKCE using the S256 method.
2. WHEN a Client sends an authorization request without a `code_challenge` or with a method other than S256, THE Authorization_Server SHALL reject the request with the `invalid_request` error.
3. WHEN a Client sends an authorization request, THE Authorization_Server SHALL authenticate the user with the existing username-and-password login or the existing SSO login.
4. WHEN the user has authenticated, THE Authorization_Server SHALL display the requested Scopes and the Client name, and SHALL issue an authorization code only after the user approves.
5. THE Authorization_Server SHALL issue authorization codes that are single-use and expire within 60 seconds.
6. WHEN a Client exchanges an authorization code, THE Authorization_Server SHALL verify the PKCE `code_verifier`, the `redirect_uri`, and the `client_id` before issuing tokens.
7. IF an authorization code is presented a second time, THEN THE Authorization_Server SHALL reject the request with `invalid_grant` and revoke the tokens issued from that code.
8. THE Authorization_Server SHALL issue Access_Tokens that expire within 60 minutes and Refresh_Tokens that expire within 30 days.
9. WHEN a Client presents a valid Refresh_Token, THE Authorization_Server SHALL issue a new Access_Token and rotate the Refresh_Token.
10. THE Authorization_Server SHALL store Refresh_Tokens and authorization codes only as hashes.
11. THE Authorization_Server SHALL accept only redirect URIs that exactly match a URI registered for the Client.
12. WHEN a user or administrator revokes a Client's grant, THE Authorization_Server SHALL invalidate that grant's Access_Tokens and Refresh_Tokens within 5 seconds.
13. IF an inactive user presents a valid token, THEN THE Resource_Server SHALL reject the call with HTTP 401.
14. WHEN the Resource_Server receives an Access_Token, THE Resource_Server SHALL validate its signature, issuer, audience, expiry, and revocation status before executing any MCP_Tool.
15. IF an Access_Token is expired, revoked, or fails validation, THEN THE Resource_Server SHALL reject the call with the error code AUTH_REQUIRED and SHALL not change any data.
16. THE System SHALL not accept a static shared API token as an authentication method for the MCP_Server.

### Requirement 5: OAuth metadata discovery and client registration

**User Story:** As a ChatGPT connector, I want to discover the authorization endpoints automatically, so that I can be configured with only the MCP server URL.

#### Acceptance Criteria

1. THE Authorization_Server SHALL publish OAuth 2.0 Authorization Server Metadata at `/.well-known/oauth-authorization-server`, listing the issuer, authorization endpoint, token endpoint, supported scopes, supported grant types, and supported PKCE methods.
2. THE Resource_Server SHALL publish OAuth 2.0 Protected Resource Metadata at `/.well-known/oauth-protected-resource`, naming the Authorization_Server and the supported Scopes.
3. IF a request to the MCP_Server has no valid Access_Token, THEN THE MCP_Server SHALL respond with HTTP 401 and a `WWW-Authenticate` header that points to the protected resource metadata URL.
4. THE Authorization_Server SHALL support Client registration through either dynamic registration or a pre-registered ChatGPT Client, as determined by the Feasibility_Gate result.
5. THE Authorization_Server SHALL serve metadata documents whose URLs use the HTTPS public base URL set in configuration.

### Requirement 6: Scopes and role-based access control

**User Story:** As a tenant administrator, I want to limit what ChatGPT and each user may do, so that a connected assistant cannot perform actions I did not approve.

#### Acceptance Criteria

1. THE Authorization_Server SHALL define Scopes that separate read access from write access for each data category used by the Tool_Catalogue.
2. THE MCP_Server SHALL map each MCP_Tool to the Scopes it requires.
3. IF an Access_Token lacks a Scope required by an MCP_Tool, THEN THE MCP_Server SHALL reject the call with the error code ACCESS_DENIED that names the missing Scope.
4. WHEN a tool list is requested, THE MCP_Server SHALL return only the MCP_Tools allowed by the Scopes of the Access_Token.
5. THE MCP_Server SHALL map each authenticated identity to the list of Establishments that identity may access, through Membership records.
6. THE MCP_Server SHALL allow the Operator, Manager, and Client_Admin Roles to enter temperatures, declare cleanings, declare corrective actions, and read authorized registers.
7. THE MCP_Server SHALL allow only the Manager and Client_Admin Roles to rectify a record, close an Incident, and modify Thresholds.
8. THE MCP_Server SHALL allow the Manager and Client_Admin Roles to export registers, and SHALL allow the Operator Role to export registers only where the Operator's Membership grants export rights.
9. THE System SHALL allow only the Client_Admin Role to manage users.
10. IF a user's Role does not permit an MCP_Tool operation, THEN THE MCP_Server SHALL reject the call with the error code ACCESS_DENIED, even when the Access_Token carries the Scope.

### Requirement 7: MCP transport

**User Story:** As a ChatGPT user on any device, I want to connect to the server over the internet, so that I can use it from my phone.

#### Acceptance Criteria

1. THE MCP_Server SHALL expose the MCP Streamable HTTP transport at the single HTTPS endpoint `/mcp`.
2. THE MCP_Server SHALL respond to the MCP `initialize` and `tools/list` requests with the server information and the permitted tools.
3. WHEN a client sends `tools/call`, THE MCP_Server SHALL validate the arguments against the tool's JSON input schema before executing the tool.
4. IF the arguments do not match the input schema, THEN THE MCP_Server SHALL return a tool error that names each invalid field and SHALL not change any data.
5. THE MCP_Server SHALL return each tool result as structured content together with a plain-text summary.
6. THE Edge_Proxy SHALL accept public requests only over HTTPS.
7. THE MCP_Server SHALL keep no session state between requests, so that any instance can serve any request.

### Requirement 8: Tool catalogue of 22 tools

**User Story:** As a ChatGPT user, I want one tool for each HACCP task, so that I can configure, record, and review food-safety data by conversation.

#### Acceptance Criteria

1. THE MCP_Server SHALL expose exactly the following 22 MCP_Tools and no other: get_user_context, list_establishments, create_establishment, get_establishment_config, configure_establishment, list_equipment, register_equipment, update_equipment, list_cleaning_zones, configure_cleaning_zone, record_temperatures, record_cleaning, list_temperature_records, list_cleaning_records, list_incidents, record_corrective_action, close_incident, get_daily_status, get_missing_controls, correct_record, export_register, get_audit_history.
2. THE MCP_Server SHALL classify get_user_context, list_establishments, get_establishment_config, list_equipment, list_cleaning_zones, list_temperature_records, list_cleaning_records, list_incidents, get_daily_status, get_missing_controls, export_register, and get_audit_history as read tools.
3. THE MCP_Server SHALL classify create_establishment, configure_establishment, register_equipment, update_equipment, configure_cleaning_zone, record_temperatures, record_cleaning, record_corrective_action, close_incident, and correct_record as write tools.
4. THE MCP_Server SHALL define each MCP_Tool with a JSON Schema for its input and a structured output shape.
5. THE MCP_Server SHALL implement each MCP_Tool through Business_Services calls and SHALL not execute SQL supplied by a client.
6. THE MCP_Server SHALL give each MCP_Tool a description that states what the tool does, which arguments are required, and whether the tool changes data.
7. WHEN a write MCP_Tool succeeds, THE MCP_Server SHALL return the identifier of each created or changed record.
8. THE MCP_Server SHALL mark each read tool as read-only in its tool annotations.
9. THE MCP_Server SHALL mark each MCP_Tool that rectifies or closes existing data as non-idempotent and as modifying data in its tool annotations.
10. IF an MCP_Tool fails, THEN THE MCP_Server SHALL return one of the error codes defined in Requirement 22 and a plain-language cause, and SHALL not expose stack traces, SQL, or internal identifiers.
11. THE MCP_Server SHALL not expose a tool that deletes or modifies an old record in place.

### Requirement 9: No silent thresholds

**User Story:** As a food-safety manager, I want every compliance verdict to rest on limits that a person configured or confirmed, so that the system never declares food safe on invented numbers.

#### Acceptance Criteria

1. THE MCP_Server SHALL evaluate compliance only against Thresholds from the Temperature_Policy that a user has configured or confirmed for the Establishment, and SHALL not impose a generic threshold silently.
2. IF no Threshold exists for the Equipment being evaluated, THEN THE MCP_Server SHALL return the error code MISSING_CONFIGURATION that names the missing Threshold and SHALL create no Temperature_Record for that measurement.
3. THE MCP_Server SHALL include in every compliance result the threshold_min and threshold_max applied and the policy version.
4. WHEN a Manager or Client_Admin supplies a Threshold through configure_establishment, THE MCP_Server SHALL store the value as a new Temperature_Policy version with the user and the time of entry.
5. THE Migration SHALL stop the User_Temperature_Range model and table from supplying default numeric values for refrigerated, frozen, and ambient limits to new rows.
6. WHEN a new User_Temperature_Range row is created, THE System SHALL store null for every limit the user did not provide.
7. THE Migration SHALL mark existing User_Temperature_Range rows whose limits equal the former defaults (0.0/4.0, -25.0/-18.0, 15.0/25.0) as "unconfirmed default" and SHALL leave their values unchanged.
8. WHILE a Threshold is marked "unconfirmed default", THE MCP_Server SHALL not use it to evaluate compliance and SHALL return MISSING_CONFIGURATION that tells the user to confirm or change the Threshold.
9. WHEN a Manager or Client_Admin confirms an unconfirmed Threshold, THE System SHALL record the user and the time of confirmation and SHALL remove the "unconfirmed default" mark.
10. THE REST_API SHALL keep returning the stored Threshold values and SHALL add the confirmation status to the response without removing existing fields.
11. THE System SHALL not contain numeric temperature limits in the MCP_Server code path, in tool descriptions, or in ChatGPT_Instructions examples presented as rules.
12. WHEN a Threshold change is stored, THE System SHALL keep all earlier Temperature_Policy versions and SHALL keep the policy version stored on each earlier Temperature_Record unchanged.

### Requirement 10: Establishment configuration by conversation

**User Story:** As a Manager, I want to configure my establishment entirely through a conversation, so that I need no separate setup screen.

#### Acceptance Criteria

1. THE MCP_Server SHALL allow the full configuration of an Establishment through MCP_Tools, covering the Establishment (name, id, timezone), operators (identity, role, permissions), Equipment (name, type, voice aliases), Thresholds (minimum, maximum, unit), Cleaning_Zones (name, description), cleanings (frequency, protocol), calendar (working days, hours, exceptions), and controls (frequency, slots, time tolerance).
2. WHEN a user with the Manager or Client_Admin Role calls configure_establishment with a valid control plan, THE MCP_Server SHALL store the plan and SHALL return the stored configuration.
3. WHEN get_establishment_config is called, THE MCP_Server SHALL return the current configuration, including the active Temperature_Policy versions, Cleaning_Policy versions, and Control_Schedule.
4. WHEN register_equipment is called, THE MCP_Server SHALL store the Equipment and its Voice_Aliases.
5. IF a Voice_Alias is already used by another Equipment of the same Establishment, THEN THE MCP_Server SHALL reject the registration with the error code AMBIGUOUS_EQUIPMENT.
6. IF an Operator calls configure_establishment, update_equipment for Thresholds, or configure_cleaning_zone, THEN THE MCP_Server SHALL reject the call with the error code ACCESS_DENIED.

### Requirement 11: Temperature recording

**User Story:** As an Operator, I want to dictate several temperatures in one sentence, so that a daily check takes under 30 seconds.

#### Acceptance Criteria

1. WHEN record_temperatures is called, THE MCP_Server SHALL accept establishment_id, idempotency_key, and a records array in which each entry has equipment_id, temperature, unit "C", measured_date, and a nullable measured_time.
2. THE MCP_Server SHALL accept several Equipment in one record_temperatures call.
3. WHEN record_temperatures is called, THE MCP_Server SHALL resolve the Equipment identifiers, check the operator's permissions, validate values and units, apply the configured Thresholds, create the records, detect Non_Conformities, and return a durable acknowledgement.
4. THE MCP_Server SHALL derive the operator identity from authentication and SHALL ignore any operator identity supplied in tool arguments.
5. WHEN all records are committed, THE MCP_Server SHALL return status "committed", persisted true, establishment_id, operator_id, a records array, and a warnings array.
6. THE MCP_Server SHALL include in each returned record the record_id, equipment, temperature, threshold_min, threshold_max, compliant, deviation, incident_id, and corrective_action_required.
7. THE MCP_Server SHALL set persisted to true only after the database confirms the commit.
8. WHEN a temperature is outside the configured Threshold, THE MCP_Server SHALL store the Temperature_Record as non-compliant and SHALL return it as a result, not as an error.
9. IF the unit is not "C" or the temperature is not a finite number, THEN THE MCP_Server SHALL return the error code INVALID_TEMPERATURE and SHALL create no record.
10. IF a required temperature is missing for an Equipment, THEN THE MCP_Server SHALL create no record for that Equipment and SHALL report the missing value.
11. IF the Equipment identifier does not exist in the Establishment, THEN THE MCP_Server SHALL return the error code EQUIPMENT_NOT_FOUND and SHALL create no record.
12. WHEN measured_time is not provided, THE MCP_Server SHALL leave measured_time empty and SHALL add the warning MEASUREMENT_TIME_NOT_PROVIDED.
13. THE MCP_Server SHALL commit all records of one record_temperatures call in one database transaction.

### Requirement 12: Ambiguity handling

**User Story:** As a food-safety manager, I want the system to ask when a dictated value is unclear, so that no invented value enters the register.

#### Acceptance Criteria

1. THE MCP_Server SHALL not invent a temperature value or an Equipment match.
2. IF a Voice_Alias or Equipment name matches more than one Equipment, THEN THE MCP_Server SHALL return the error code AMBIGUOUS_EQUIPMENT with the candidate Equipment and SHALL create no record.
3. IF a call needs a user confirmation that the user has not given, THEN THE MCP_Server SHALL return the error code CONFIRMATION_REQUIRED and SHALL create no record.
4. THE MCP_Server SHALL store an unusual temperature that the user stated explicitly as stated and SHALL not auto-correct it.
5. THE ChatGPT_Instructions SHALL tell ChatGPT to read "Congélateur moins quatre" as -4 °C and to treat "Congélateur quatre" as +4 °C only after the user confirms the sign.
6. THE ChatGPT_Instructions SHALL tell ChatGPT to ask which Equipment is meant for "le frigo est à deux" when the Establishment has several fridges.
7. THE ChatGPT_Instructions SHALL tell ChatGPT to ask for the temperatures when the user says "les frigos sont bons".
8. THE ChatGPT_Instructions SHALL tell ChatGPT to ask for the real values when the user says "comme hier".
9. THE ChatGPT_Instructions SHALL tell ChatGPT to ask for one exact value when the user gives a range such as "entre moins 18 et moins 20".
10. WHEN the user says a control was forgotten, as in "oublié de relever hier", THE ChatGPT_Instructions SHALL tell ChatGPT to have the missing control flagged and not to create a record for it.

### Requirement 13: Cleaning recording

**User Story:** As an Operator, I want to declare a completed cleaning, so that the cleaning register stays current.

#### Acceptance Criteria

1. WHEN record_cleaning is called, THE MCP_Server SHALL store a Cleaning_Record with the zone, date, time when known, operator, result, and observations.
2. THE MCP_Server SHALL derive the operator identity of a Cleaning_Record from authentication.
3. THE MCP_Server SHALL support the cleaning frequencies daily, working days, every N hours, every N days, weekly, monthly, and custom calendar in a Cleaning_Policy.
4. IF the zone does not exist in the Establishment, THEN THE MCP_Server SHALL reject the call and SHALL create no record.
5. WHEN a Cleaning_Record result is not compliant, THE MCP_Server SHALL create an Incident linked to that Cleaning_Record in the same database transaction.
6. WHEN record_cleaning is called with a retried request, THE MCP_Server SHALL apply the idempotency rules of Requirement 20.

### Requirement 14: Non-conformity detection and incidents

**User Story:** As a food-safety manager, I want every non-conformity to open an incident automatically, so that no deviation goes unnoticed.

#### Acceptance Criteria

1. THE Business_Services SHALL evaluate non-conformity rules in the backend, independently of ChatGPT.
2. WHEN a Non_Conformity is detected, THE Business_Services SHALL create an Incident linked to the initial record in the same PostgreSQL transaction that stores the record.
3. THE Business_Services SHALL compute deviation as the distance between the measured value and the nearest violated Threshold limit.
4. WHEN list_incidents is called, THE MCP_Server SHALL return the incidents of the permitted Establishments, filtered by status and period when supplied.
5. THE MCP_Server and THE REST_API SHALL use the same Business_Services for compliance evaluation, with no duplicated compliance logic.
6. WHEN a new compliant temperature is recorded for an Equipment, THE System SHALL keep the earlier Incident open.

### Requirement 15: Corrective action lifecycle

**User Story:** As a Manager, I want an explicit corrective-action and closure process, so that an incident closes only after the real treatment is verified.

#### Acceptance Criteria

1. WHEN record_corrective_action is called, THE MCP_Server SHALL store a Corrective_Action linked to the Incident with a description, product_disposition (for example TRANSFERRED), optional verification_record_id, and performed_at.
2. WHEN a Corrective_Action is stored, THE MCP_Server SHALL update the Incident to show the declared action.
3. WHEN close_incident is called by a Manager or Client_Admin, THE MCP_Server SHALL verify that a Corrective_Action exists, that its product_disposition is set, and that a verification record is linked.
4. IF a Corrective_Action has no verification record, THEN THE MCP_Server SHALL keep the Incident open and SHALL not close it automatically.
5. IF an Operator calls close_incident, THEN THE MCP_Server SHALL reject the call with the error code ACCESS_DENIED.
6. WHEN an Incident is closed, THE MCP_Server SHALL store the closing user, the closing time, and the treatment of the potentially affected food.

### Requirement 16: Missing controls and daily status

**User Story:** As a Manager, I want to see what has been done and what is missing for a day, so that I can rebuild a dashboard without conversation history.

#### Acceptance Criteria

1. THE Business_Services SHALL compute missing controls from the Control_Schedule, the calendar, and the configured frequencies.
2. THE Business_Services SHALL assign each expected control one Control_Status: PENDING, COMPLETED, OVERDUE, MISSED, NON_COMPLIANT, NOT_REQUIRED, or UNKNOWN.
3. THE Business_Services SHALL not treat the absence of a record as compliant.
4. WHILE an Establishment is closed according to its calendar, THE Business_Services SHALL assign NOT_REQUIRED to controls of that day.
5. IF a control has no configured schedule, THEN THE Business_Services SHALL assign UNKNOWN to that control.
6. WHEN get_daily_status is called with establishment_id and date, THE MCP_Server SHALL return the date, temperature_controls (expected, completed, compliant, non_compliant), cleaning_controls (expected, completed, pending, schedule_unknown), open_incidents, missing_controls (type, zone), and warnings.
7. THE MCP_Server SHALL return in get_daily_status enough data to rebuild a dashboard without conversation history.
8. WHEN get_missing_controls is called, THE MCP_Server SHALL return the controls whose Control_Status is OVERDUE, MISSED, or UNKNOWN for the requested period.
9. WHEN a daily cleaning is missing for a working day, THE Business_Services SHALL flag the cleaning control.

### Requirement 17: Register export

**User Story:** As an auditor, I want a register export for a period, so that I can show records during an inspection.

#### Acceptance Criteria

1. WHEN export_register is called, THE MCP_Server SHALL accept establishment_id, register_type, start_date, end_date, and format.
2. THE MCP_Server SHALL support the register types temperatures, cleanings, incidents, corrective actions, and modification history.
3. THE MCP_Server SHALL support the CSV format in UTF-8 for the MVP, and SHALL support PDF and JSON as complementary formats.
4. THE MCP_Server SHALL generate every export from the database and SHALL not generate it from conversation content.
5. THE MCP_Server SHALL return either the file or a temporary secure download URL limited to the authorized user.
6. THE register export SHALL show the effective value of each record and the full correction history.
7. IF the user lacks export rights, THEN THE MCP_Server SHALL return the error code ACCESS_DENIED.
8. WHEN a monthly CSV export is requested, THE MCP_Server SHALL return a file whose rows match the stored records of that month exactly.

### Requirement 18: Append-only history and corrections

**User Story:** As an auditor, I want old records never to be erased or silently changed, so that the register can be trusted.

#### Acceptance Criteria

1. THE MCP_Server SHALL not delete or modify an old record when called from ChatGPT.
2. WHEN correct_record is called by a Manager or Client_Admin with a reason, THE MCP_Server SHALL keep the original record, SHALL add a rectification record, SHALL link both records, and SHALL create an Audit_Event.
3. IF correct_record is called without a reason, THEN THE MCP_Server SHALL reject the call and SHALL change no data.
4. THE register SHALL show the effective value of each record and the full history.
5. IF a deletion of a record is attempted through an MCP_Tool, THEN THE MCP_Server SHALL refuse the attempt and SHALL leave the record unchanged.
6. THE Migration SHALL deny UPDATE and DELETE on record tables to the application database role, except for the status fields of Incidents and the supersession link needed for corrections.

### Requirement 19: Audit

**User Story:** As an auditor, I want a trace of what was written and by whom, so that I can reconstruct events.

#### Acceptance Criteria

1. WHEN a write MCP_Tool is called, THE MCP_Server SHALL write an Audit_Event with the authenticated identity, Tenant, Establishment, action, resource, timestamp, request identifier, and result.
2. WHEN get_audit_history is called, THE MCP_Server SHALL return the Audit_Events of the permitted Establishments, filtered by resource and period when supplied.
3. WHEN an authorization, token exchange, refresh, revocation, or failed authentication occurs, THE Authorization_Server SHALL write an Audit_Event.
4. THE Audit_Event SHALL not contain passwords, authorization codes, Access_Tokens, or Refresh_Tokens.
5. WHERE hash chaining is enabled, THE System SHALL compute a SHA-256 hash for each Audit_Event that includes the hash of the preceding Audit_Event.
6. WHERE external anchoring is enabled, THE System SHALL publish the latest chain hash to the configured external anchor.
7. THE documentation SHALL describe hash chaining and external anchoring as a tamper-evidence measure and not as absolute tamper-proofing.
8. THE MCP_Server SHALL record usage in the existing `usage_logs` table for each MCP_Tool call.

### Requirement 20: Idempotency and persistence reliability

**User Story:** As an Operator on a mobile network, I want a retried request not to duplicate records, so that a lost response does not corrupt the register.

#### Acceptance Criteria

1. WHEN a write MCP_Tool receives a request whose Idempotency_Key, Tenant, operation, and content fingerprint match an earlier committed request, THE MCP_Server SHALL return the earlier result and SHALL create no new record.
2. IF a write MCP_Tool receives an Idempotency_Key that matches an earlier request with a different content fingerprint, THEN THE MCP_Server SHALL return the error code IDEMPOTENCY_CONFLICT and SHALL change no data.
3. THE MCP_Server SHALL bind each Idempotency_Key to the Tenant, the operation, and the content fingerprint.
4. IF PostgreSQL is unavailable, THEN THE MCP_Server SHALL return the error code DATABASE_UNAVAILABLE and SHALL not report persisted true.
5. IF the MCP_Server cannot determine whether a commit succeeded, THEN THE MCP_Server SHALL return the error code PERSISTENCE_UNKNOWN and SHALL not report persisted true.
6. WHEN a client retries a request after PERSISTENCE_UNKNOWN or a lost response with the same Idempotency_Key, THE MCP_Server SHALL reconcile with the stored result and SHALL create no duplicate.
7. WHEN the MCP_Server restarts, THE System SHALL retain all committed data.

### Requirement 21: Dates and timezones

**User Story:** As an Operator, I want "today" and "yesterday" to mean the day in my establishment, so that records carry the right date.

#### Acceptance Criteria

1. THE MCP_Server SHALL store Measured_Date, Measured_Time, Measured_At, and Recorded_At as separate fields.
2. THE MCP_Server SHALL set Recorded_At from the server clock when the record is stored.
3. THE MCP_Server SHALL not substitute Recorded_At for Measured_Time or Measured_At.
4. WHEN a request uses "today" or "yesterday", THE MCP_Server SHALL interpret it in the timezone of the Establishment.
5. WHERE an Establishment has no configured timezone, THE MCP_Server SHALL use Europe/Paris.

### Requirement 22: Error codes

**User Story:** As a ChatGPT client, I want stable error codes, so that I can react correctly to each failure.

#### Acceptance Criteria

1. THE MCP_Server SHALL use the error codes AUTH_REQUIRED, ACCESS_DENIED, EQUIPMENT_NOT_FOUND, AMBIGUOUS_EQUIPMENT, INVALID_TEMPERATURE, MISSING_CONFIGURATION, CONFIRMATION_REQUIRED, IDEMPOTENCY_CONFLICT, DATABASE_UNAVAILABLE, and PERSISTENCE_UNKNOWN.
2. WHEN a tool call fails, THE MCP_Server SHALL return exactly one of these error codes with a plain-language message.
3. THE MCP_Server SHALL not return an error code for an out-of-threshold temperature.

### Requirement 23: Security hardening

**User Story:** As a security owner, I want protections on the public MCP endpoint, so that exposing it to the internet does not endanger customer data.

#### Acceptance Criteria

1. THE MCP_Server SHALL treat ChatGPT as an untrusted client and SHALL validate all inputs.
2. THE MCP_Server SHALL treat instructions embedded in data fields as data and SHALL not act on them.
3. THE MCP_Server SHALL reject arbitrary operations, cross-tenant access, and attempts to bypass sanitary rules.
4. WHEN input contains characters that could alter a database query, THE MCP_Server SHALL treat the input as data by using parameterized queries.
5. THE MCP_Server SHALL limit each user to a configured number of tool calls per minute and SHALL return HTTP 429 with a retry interval when the limit is exceeded.
6. THE Authorization_Server SHALL limit failed login attempts per account and per source address, using configured limits.
7. THE MCP_Server SHALL restrict cross-origin requests to configured origins.
8. THE System SHALL read signing keys, client secrets, and database credentials from environment variables or a secret store and SHALL keep them out of source control.
9. THE Authorization_Server SHALL sign Access_Tokens with a key that can be rotated without invalidating Refresh_Tokens.

### Requirement 24: Architecture, deployment, and observability

**User Story:** As a maintainer, I want a clear deployment topology and monitoring, so that I can operate the service reliably.

#### Acceptance Criteria

1. THE MCP_Server and THE REST_API SHALL call the same Business_Services.
2. THE MCP_Server SHALL be stateless, so that several instances can run behind the Edge_Proxy.
3. THE MCP_Server SHALL expose `/mcp`, `/health`, `/ready`, and the Metrics_Endpoint.
4. THE System SHALL protect the Metrics_Endpoint from unauthenticated public access.
5. WHEN the database is reachable, THE MCP_Server SHALL return success from `/health` and `/ready`.
6. IF the database is unreachable, THEN THE MCP_Server SHALL return failure from `/ready`.
7. THE core backend SHALL not call an additional LLM API.
8. THE Docker Compose configuration SHALL define the services nginx (public HTTPS), mcp-server (internal), api, postgres (private), auth, backup, and frontend (optional profile).
9. THE Metrics_Endpoint SHALL expose haccp_mcp_requests_total, haccp_mcp_request_duration_seconds, haccp_temperature_records_total, haccp_cleaning_records_total, haccp_non_compliance_total, haccp_open_incidents, haccp_database_errors_total, haccp_authentication_failures_total, haccp_export_requests_total, and haccp_idempotency_hits_total.
10. THE Metrics_Endpoint SHALL not use operator identifiers or personal data as metric labels.
11. THE project SHALL define the Legacy_Frontend service in Docker Compose under a named profile.
12. WHEN Docker Compose is started without the Legacy_Frontend profile, THE System SHALL start the backend, database, and MCP_Server without the Legacy_Frontend.
13. WHEN Docker Compose is started with the Legacy_Frontend profile, THE System SHALL also start the Legacy_Frontend with the behavior it had before this feature.
14. THE project SHALL document every new environment variable, including the public base URL, signing key, token lifetimes, and rate limits, in `.env.example`.

### Requirement 25: Backup and recovery

**User Story:** As an operator of the service, I want tested backups, so that confirmed records survive a failure.

#### Acceptance Criteria

1. THE backup service SHALL take a full database backup daily.
2. THE backup service SHALL archive PostgreSQL write-ahead log files continuously.
3. THE System SHALL provide a recovery point objective of 5 minutes or less.
4. THE System SHALL provide a recovery time objective of 2 hours or less.
5. THE backup service SHALL encrypt backups.
6. THE project SHALL document a monthly restore test procedure.
7. THE backup service SHALL apply a configurable retention period.

### Requirement 26: Non-functional targets

**User Story:** As a product owner, I want measurable service targets, so that I can judge production readiness.

#### Acceptance Criteria

1. THE MCP_Server SHALL answer MCP_Tool calls with a 95th-percentile latency under 500 ms, excluding export_register.
2. THE System SHALL provide an availability target of 99.9 percent.
3. THE Acceptance_Suite run SHALL show business-service test coverage of at least 90 percent.
4. THE Acceptance_Suite run SHALL pass 100 percent of tenant-isolation tests.
5. THE System SHALL lose no confirmed record in normal operation.
6. THE System SHALL create no duplicate record after a retried request.
7. THE project SHALL document the sizing note that 1,000 restaurants at 20 operations per day produce about 7.3 million operations and about 15 GB per year.
8. THE project SHALL document a minimum MVP size of 2 to 4 vCPU and 8 GB of memory, to be validated by load tests.

### Requirement 27: Acceptance suite T01–T24

**User Story:** As a maintainer, I want an automated suite that proves each specified behavior, so that I can release with confidence.

#### Acceptance Criteria

1. THE Acceptance_Suite SHALL contain one automated test for each identifier T01 through T24, and each test SHALL carry its identifier in its name.
2. THE Acceptance_Suite SHALL configure the thresholds used in T01 to T06 as fixtures in a test Establishment and SHALL not treat them as built-in defaults.
3. THE Acceptance_Suite SHALL verify T01: a freezer at -19 °C is compliant.
4. THE Acceptance_Suite SHALL verify T02: a freezer at -18 °C is compliant.
5. THE Acceptance_Suite SHALL verify T03: a freezer at -4 °C creates an Incident.
6. THE Acceptance_Suite SHALL verify T04: a vegetable fridge at 2 °C is compliant.
7. THE Acceptance_Suite SHALL verify T05: a fridge at 5 °C is compliant.
8. THE Acceptance_Suite SHALL verify T06: a fridge at 6 °C is non-compliant.
9. THE Acceptance_Suite SHALL verify T07: ambiguous Equipment leads to a confirmation request.
10. THE Acceptance_Suite SHALL verify T08: a missing temperature creates no record.
11. THE Acceptance_Suite SHALL verify T09: a repeated MCP request creates no duplicate.
12. THE Acceptance_Suite SHALL verify T10: with PostgreSQL unavailable, no persistence confirmation is returned.
13. THE Acceptance_Suite SHALL verify T11: access to another Tenant is refused.
14. THE Acceptance_Suite SHALL verify T12: the correction of a record keeps the original.
15. THE Acceptance_Suite SHALL verify T13: a Threshold change preserves history.
16. THE Acceptance_Suite SHALL verify T14: a missing daily cleaning is flagged.
17. THE Acceptance_Suite SHALL verify T15: a closed restaurant respects the calendar.
18. THE Acceptance_Suite SHALL verify T16: a monthly export produces the exact CSV.
19. THE Acceptance_Suite SHALL verify T17: a new ChatGPT conversation retrieves the register from the MCP_Server.
20. THE Acceptance_Suite SHALL verify T18: data is retained after a server restart.
21. THE Acceptance_Suite SHALL verify T19: a declared Corrective_Action updates the Incident.
22. THE Acceptance_Suite SHALL verify T20: a deletion attempt is refused.
23. THE Acceptance_Suite SHALL verify T21: an unknown measurement time leaves the field empty.
24. THE Acceptance_Suite SHALL verify T22: Android dictation produces a validated end-to-end MCP call, as a manual test recorded under Requirement 28.
25. THE Acceptance_Suite SHALL verify T23: an expired OAuth token leads to refused access.
26. THE Acceptance_Suite SHALL verify T24: when a commit succeeded but the response was lost, a retry reconciles without a duplicate.
27. WHEN the Acceptance_Suite runs against a freshly migrated database, THE Acceptance_Suite SHALL pass all automated tests.
28. THE Acceptance_Suite SHALL run through a single documented command and SHALL exit with a non-zero status when any test fails.
29. THE Acceptance_Suite SHALL create its own test Tenants, Establishments, and users and SHALL remove them when the run ends.
30. WHEN the Acceptance_Suite runs, THE Acceptance_Suite SHALL also run the existing REST_API regression checks from Requirement 3.

### Requirement 28: ChatGPT Android feasibility gate

**User Story:** As a project owner, I want early proof that ChatGPT on Android can use the server, so that I do not claim a connection path that does not work.

#### Acceptance Criteria

1. THE Feasibility_Gate SHALL be run against a deployed HTTPS instance before the product is declared validated.
2. THE Feasibility_Gate SHALL verify that a custom MCP connector can be set up from ChatGPT Web on a Business, Enterprise, or Edu plan with the needed permissions.
3. THE Feasibility_Gate SHALL verify, in the ChatGPT Android app, that the installed connector is accessible, that OAuth sign-in and consent complete, that `tools/list` returns the permitted tools, and that one read tool and one write tool run successfully.
4. THE Feasibility_Gate SHALL verify that Android dictation followed by sending a message triggers the MCP_Tools.
5. THE Feasibility_Gate SHALL verify the distribution path through the ChatGPT Apps SDK.
6. THE Feasibility_Gate SHALL record the date, app version, device or OS version, connector mode used, ChatGPT plan, and the outcome of each check in a file in the repository.
7. THE project SHALL treat dictation followed by sending a message as the primary mode, and SHALL not assume that the real-time voice mode supports tools.
8. THE project SHALL not claim Android compatibility until a real end-to-end write has been tested on Android.
9. IF a Feasibility_Gate check fails, THEN THE project SHALL record the failing check and the cause, and SHALL not report the product as validated until the check passes or the user accepts the limitation in writing.
10. THE project SHALL treat Android compatibility as a blocking criterion for product validation and not as a blocking criterion for MCP_Server development.

### Requirement 29: ChatGPT instructions and documentation

**User Story:** As a ChatGPT user, I want clear instructions and documents, so that I can connect and use the HACCP connector without developer help.

#### Acceptance Criteria

1. THE project SHALL include the ChatGPT_Instructions in French at `docs/chatgpt-instructions.md`.
2. THE ChatGPT_Instructions SHALL contain imperative rules that state the following 19 points: the MCP_Server is the sole source of truth; identify the user and the Establishment before any operation; understand dictated records; ask for confirmation of ambiguous values; never generate fictitious records; never infer a temperature from a previous record; call the appropriate MCP_Tools for each record; confirm a record only after a positive persistence acknowledgement; present records in a readable table; use the server-computed compliance; flag Non_Conformities immediately; ask which Corrective_Actions were really done; never close an Incident outside the server validation process; identify missing controls from the configured calendar; never silently modify an old record; use the server export tool; say explicitly that the recording is NOT confirmed when the server is unavailable; do not use ChatGPT memory as a substitute for the database; never claim an Establishment is globally compliant based only on recorded temperatures.
3. THE ChatGPT_Instructions SHALL describe first-use onboarding that collects the establishment name, authorized operators, refrigeration equipment, temperature thresholds, cleaning zones, cleaning frequencies, opening days and hours, and control frequencies, and that saves them through the MCP_Server only after user validation.
4. THE ChatGPT_Instructions SHALL describe daily use and SHALL require concise answers suited to phone reading.
5. THE ChatGPT_Instructions SHALL state that they are behavioral aids and that the guarantees remain server-side.
6. THE ChatGPT_Instructions SHALL list the 22 MCP_Tools with one example request for each.
7. THE ChatGPT_Instructions SHALL describe how to add the connector, sign in, approve Scopes, and revoke access.
8. THE ChatGPT_Instructions SHALL describe the Android steps confirmed by the Feasibility_Gate.
9. THE ChatGPT_Instructions SHALL describe common errors and their remedies, including expired sign-in, missing Scope, and MISSING_CONFIGURATION results.
10. THE project SHALL deliver the documents `docs/architecture.md`, `docs/mcp-tools.md`, `docs/chatgpt-instructions.md`, `docs/chatgpt-setup.md`, and `docs/deployment.md`, and SHALL update the repository README.
11. THE project SHALL state in its documentation that regulatory compliance must be validated independently of technical compliance.

### Requirement 30: Dependencies

**User Story:** As a maintainer, I want dependencies stated clearly, so that I can manage risk.

#### Acceptance Criteria

1. THE project SHALL document the Shared_Submodule as a dependency, including its source URL, the pinned commit used, and the statement that its contents have not been audited.
2. THE project SHALL not add new code that imports from the Shared_Submodule until the user states an audit decision for that import.

## Open Items

- The `shared` submodule audit status is unknown. No new code depends on it until the user decides.
- The Feasibility_Gate result decides between dynamic client registration and a pre-registered ChatGPT client (Requirement 5.4).
- The exact Scope names and their mapping to the 22 tools are left to design.
- The behavior of `deviation` for a record within range (Requirement 14.3) is taken as 0 and should be confirmed in design.
