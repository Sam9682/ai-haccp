#!/usr/bin/env bash
# Create the first organization and admin user after installation.
#
# Does nothing if the users table already has any row, so it is safe to
# run on every deploy.
#
# Required environment:
#   DATABASE_URL          PostgreSQL connection URL, scheme postgresql:// or
#                         postgres:// (a role that can write to organizations
#                         and users, e.g. haccp_owner). Not needed when
#                         DB_CONTAINER is set.
#   INIT_ADMIN_EMAIL      email of the first admin user
#   INIT_ADMIN_PASSWORD   password of the first admin user (hashed with bcrypt)
# Optional environment:
#   DB_CONTAINER          name of the running postgres container, e.g.
#                         ai-haccp-1-6232-postgres-1. The compose stack publishes
#                         no database port, so use this on the deploy host: psql
#                         runs inside the container over its local socket.
#   DB_USER / DB_NAME     role and database used with DB_CONTAINER
#                         (defaults: POSTGRES_ADMIN_USER or haccp_admin, haccp)
#   INIT_ADMIN_NAME       display name           (default: Administrator)
#   INIT_ORG_NAME         organization name      (default: Default Organization)
#   INIT_ORG_TYPE         restaurant|chain|supplier (default: restaurant)
#
# The password is read from the environment only, never from the command line.
set -euo pipefail

missing=0
required="INIT_ADMIN_EMAIL INIT_ADMIN_PASSWORD"
[ -n "${DB_CONTAINER:-}" ] || required="DATABASE_URL ${required}"
for var in ${required}; do
  if [ -z "${!var:-}" ]; then
    echo "init_org_user: ${var} is not set" >&2
    missing=1
  fi
done
[ "${missing}" -eq 0 ] || exit 1

if [ -n "${DB_CONTAINER:-}" ]; then
  command -v docker >/dev/null 2>&1 || { echo "init_org_user: docker not found" >&2; exit 1; }
else
  case "${DATABASE_URL}" in
    postgresql://*|postgres://*) ;;
    *) echo "init_org_user: DATABASE_URL must start with postgresql:// or postgres:// (got a different scheme, e.g. https://)" >&2; exit 1 ;;
  esac
  command -v psql >/dev/null 2>&1 || { echo "init_org_user: psql not found" >&2; exit 1; }
fi
command -v python3 >/dev/null 2>&1 || { echo "init_org_user: python3 not found" >&2; exit 1; }

ADMIN_NAME="${INIT_ADMIN_NAME:-Administrator}"
ORG_NAME="${INIT_ORG_NAME:-Default Organization}"
ORG_TYPE="${INIT_ORG_TYPE:-restaurant}"

case "${ORG_TYPE}" in
  restaurant|chain|supplier) ;;
  *) echo "init_org_user: INIT_ORG_TYPE must be restaurant, chain or supplier" >&2; exit 1 ;;
esac

# libpq waits forever on an unreachable/firewalled host by default; fail fast.
export PGCONNECT_TIMEOUT="${PGCONNECT_TIMEOUT:-10}"

# run_psql ARGS...: psql against DATABASE_URL, or inside DB_CONTAINER.
if [ -n "${DB_CONTAINER:-}" ]; then
  DB_USER="${DB_USER:-${POSTGRES_ADMIN_USER:-haccp_admin}}"
  DB_NAME="${DB_NAME:-${POSTGRES_DB:-haccp}}"
  db_target="container ${DB_CONTAINER} (${DB_USER}@${DB_NAME})"
  run_psql() { docker exec -i "${DB_CONTAINER}" psql -X -U "${DB_USER}" -d "${DB_NAME}" "$@"; }
else
  db_target="$(printf '%s' "${DATABASE_URL}" | sed -E 's#^[^@]*@##')"
  run_psql() { psql -X "$@" "${DATABASE_URL}"; }
fi
echo "init_org_user: connecting to ${db_target} (timeout ${PGCONNECT_TIMEOUT}s)..."

# Skip early, before hashing, if a user already exists.
if ! existing="$(run_psql -q -t -A -v ON_ERROR_STOP=1 -c 'SELECT count(*) FROM users')"; then
  echo "init_org_user: cannot query ${db_target}; check DATABASE_URL, that the database is running and that its port is reachable" >&2
  exit 1
fi
if [ "${existing}" != "0" ]; then
  echo "init_org_user: ${existing} user(s) already exist, nothing to do"
  exit 0
fi

# bcrypt ($2b$12$...), the format used by setup-demo.sql.
PASSWORD_HASH="$(python3 - <<'PY'
import os, sys
pw = os.environ["INIT_ADMIN_PASSWORD"].encode()
try:
    import bcrypt
    print(bcrypt.hashpw(pw, bcrypt.gensalt(rounds=12)).decode())
except ImportError:
    try:
        from passlib.hash import bcrypt as pl
        print(pl.using(rounds=12, ident="2b").hash(pw.decode()))
    except ImportError:
        sys.exit("neither 'bcrypt' nor 'passlib' is installed (pip install bcrypt)")
PY
)"

# The users-empty check is repeated inside the transaction (under a table
# lock) so two concurrent runs cannot both insert.
run_psql -q -v ON_ERROR_STOP=1 \
  -v email="${INIT_ADMIN_EMAIL}" \
  -v pwhash="${PASSWORD_HASH}" \
  -v uname="${ADMIN_NAME}" \
  -v orgname="${ORG_NAME}" \
  -v orgtype="${ORG_TYPE}" <<'SQL'
BEGIN;
LOCK TABLE users IN SHARE ROW EXCLUSIVE MODE;

WITH guard AS (
  SELECT NOT EXISTS (SELECT 1 FROM users) AS empty
),
org AS (
  INSERT INTO organizations (name, type)
  SELECT :'orgname', :'orgtype' FROM guard WHERE empty
  RETURNING id
)
INSERT INTO users (email, password_hash, name, role, organization_id)
SELECT :'email', :'pwhash', :'uname', 'admin', org.id FROM org;

COMMIT;
SQL

echo "init_org_user: done (admin: ${INIT_ADMIN_EMAIL})"
