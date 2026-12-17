#!/usr/bin/env bash
# `migrate` entrypoint (task 2.2, Req 2.4, 23.8).
#
# 1. Provisions the database roles (scripts/db/provision_roles.sql).
# 2. Runs `alembic upgrade head` as haccp_owner.
#
# Required environment:
#   DATABASE_URL_OWNER     connection URL for haccp_owner (used by Alembic)
#   HACCP_APP_PASSWORD     password for haccp_app
#   HACCP_AUTH_PASSWORD    password for haccp_auth
# Optional environment:
#   PROVISION_DATABASE_URL URL of an account allowed to create roles. Defaults to
#                          DATABASE_URL_OWNER. Use it for the first run, when
#                          haccp_owner does not exist yet.
#   HACCP_OWNER_PASSWORD   password given to haccp_owner if the script creates it
#   ALEMBIC_INI            path to alembic.ini
#                          (default: <repo>/src/backend/migrations/alembic.ini)
#   PROVISION_SQL          path to provision_roles.sql
#
# The script is idempotent. Passwords reach psql through its environment only,
# never through the command line.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/../.." && pwd)"

PROVISION_SQL="${PROVISION_SQL:-${SCRIPT_DIR}/provision_roles.sql}"
ALEMBIC_INI="${ALEMBIC_INI:-${REPO_ROOT}/src/backend/migrations/alembic.ini}"

missing=0
for var in DATABASE_URL_OWNER HACCP_APP_PASSWORD HACCP_AUTH_PASSWORD; do
  if [ -z "${!var:-}" ]; then
    echo "migrate: ${var} is not set" >&2
    missing=1
  fi
done
[ "${missing}" -eq 0 ] || exit 1

command -v psql >/dev/null 2>&1 || { echo "migrate: psql not found" >&2; exit 1; }
command -v alembic >/dev/null 2>&1 || { echo "migrate: alembic not found" >&2; exit 1; }

# Export so the backtick expansion in provision_roles.sql can see them.
export HACCP_APP_PASSWORD HACCP_AUTH_PASSWORD
export HACCP_OWNER_PASSWORD="${HACCP_OWNER_PASSWORD:-}"

PROVISION_URL="${PROVISION_DATABASE_URL:-${DATABASE_URL_OWNER}}"

echo "migrate: provisioning database roles"
psql -X -q -v ON_ERROR_STOP=1 -f "${PROVISION_SQL}" "${PROVISION_URL}"

# Do not leak the app/auth passwords to the Alembic process.
unset HACCP_APP_PASSWORD HACCP_AUTH_PASSWORD HACCP_OWNER_PASSWORD

echo "migrate: running alembic upgrade head as the owner role"
cd "${REPO_ROOT}"
exec alembic -c "${ALEMBIC_INI}" upgrade head
