-- Provision the PostgreSQL roles used by AI-HACCP (task 2.2, Req 2.4, 23.8).
--
--   haccp_owner  owns the tables and runs Alembic. Never superuser.
--   haccp_app    used by the REST API and the MCP server. No BYPASSRLS, owns nothing.
--   haccp_auth   used by the OAuth server. No BYPASSRLS, owns nothing.
--
-- Idempotent: safe to run any number of times. Roles are created when absent,
-- and the role attributes and passwords are re-applied on every run, so a
-- password rotation is "change the variable and run again".
--
-- Passwords are read from the environment of the psql process at run time
-- (backtick expansion below). They are never written in this file and never
-- passed on the psql command line.
--
--   HACCP_APP_PASSWORD     required
--   HACCP_AUTH_PASSWORD    required
--   HACCP_OWNER_PASSWORD   optional; only used when haccp_owner has to be created
--
-- Run it with a connection that may create roles: the haccp_owner role itself
-- when it was created with CREATEROLE, or a bootstrap administrator through
-- PROVISION_DATABASE_URL (see scripts/db/migrate.sh).
--
--   psql -X -v ON_ERROR_STOP=1 -f scripts/db/provision_roles.sql "$URL"
--
-- Note: if the server runs with log_statement = 'all' or 'ddl', the password
-- literal may appear in the server log. Keep that setting off in production.

\set ON_ERROR_STOP on
\set QUIET on

\set haccp_app_password `printf '%s' "${HACCP_APP_PASSWORD:-}"`
\set haccp_auth_password `printf '%s' "${HACCP_AUTH_PASSWORD:-}"`
\set haccp_owner_password `printf '%s' "${HACCP_OWNER_PASSWORD:-}"`

-- Fail early and clearly when a required password is missing.
SELECT (:'haccp_app_password' = '') AS app_pw_missing \gset
SELECT (:'haccp_auth_password' = '') AS auth_pw_missing \gset
\if :app_pw_missing
  \echo 'ERROR: HACCP_APP_PASSWORD is not set.'
  \quit 1
\endif
\if :auth_pw_missing
  \echo 'ERROR: HACCP_AUTH_PASSWORD is not set.'
  \quit 1
\endif

-- haccp_owner: created only when absent. When this script runs as haccp_owner
-- the role already exists and nothing happens. Superuser is never granted.
SELECT format(
  'CREATE ROLE haccp_owner LOGIN NOSUPERUSER NOBYPASSRLS NOCREATEDB CREATEROLE %s',
  CASE WHEN :'haccp_owner_password' = '' THEN ''
       ELSE format('PASSWORD %L', :'haccp_owner_password') END)
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'haccp_owner')
\gexec

-- haccp_app and haccp_auth: create when absent.
SELECT 'CREATE ROLE haccp_app LOGIN'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'haccp_app')
\gexec

SELECT 'CREATE ROLE haccp_auth LOGIN'
WHERE NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'haccp_auth')
\gexec

-- Re-apply attributes and passwords on every run (drift repair and rotation).
SELECT format(
  'ALTER ROLE haccp_app LOGIN NOSUPERUSER NOBYPASSRLS NOINHERIT NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD %L',
  :'haccp_app_password')
\gexec

SELECT format(
  'ALTER ROLE haccp_auth LOGIN NOSUPERUSER NOBYPASSRLS NOINHERIT NOCREATEDB NOCREATEROLE NOREPLICATION PASSWORD %L',
  :'haccp_auth_password')
\gexec

-- The owner must stay a plain role as well. This is a no-op when it already is.
-- (ALTER ROLE ... NOSUPERUSER needs the caller to be allowed to change the role;
-- skip it when the caller is haccp_owner itself, which cannot alter its own
-- superuser attribute.)
SELECT 'ALTER ROLE haccp_owner NOSUPERUSER NOBYPASSRLS NOCREATEDB'
WHERE current_user <> 'haccp_owner'
  AND EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'haccp_owner'
              AND (rolsuper OR rolbypassrls OR rolcreatedb))
\gexec

-- Connection privilege only. Table and schema privileges are granted by
-- revision 0006_roles_grants_rls.
SELECT format('GRANT CONNECT ON DATABASE %I TO haccp_app, haccp_auth', current_database())
\gexec

-- Verify the end state. Any violation aborts with an error.
DO $verify$
DECLARE
  bad text;
BEGIN
  SELECT string_agg(rolname, ', ') INTO bad
  FROM pg_roles
  WHERE rolname IN ('haccp_owner', 'haccp_app', 'haccp_auth') AND rolsuper;
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION 'Role(s) with SUPERUSER: %', bad;
  END IF;

  SELECT string_agg(rolname, ', ') INTO bad
  FROM pg_roles
  WHERE rolname IN ('haccp_app', 'haccp_auth')
    AND (rolbypassrls OR rolinherit OR rolcreaterole OR rolcreatedb OR NOT rolcanlogin);
  IF bad IS NOT NULL THEN
    RAISE EXCEPTION 'Role(s) with unexpected attributes: %', bad;
  END IF;

  IF (SELECT count(*) FROM pg_roles
      WHERE rolname IN ('haccp_owner', 'haccp_app', 'haccp_auth')) <> 3 THEN
    RAISE EXCEPTION 'Not all three HACCP roles exist';
  END IF;
END
$verify$;

\echo 'Roles haccp_owner, haccp_app, haccp_auth are provisioned.'
