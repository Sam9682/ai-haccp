#!/usr/bin/env bash
# Create the first organization and admin user after installation, or manage
# users interactively.
#
# Modes:
#   (default)        Non-interactive bootstrap. Does nothing if the users table
#                    already has any row, so it is safe to run on every deploy.
#   --menu | -m      Interactive menu: list users, change a user's password,
#                    create a user. This is also the default when run from a
#                    terminal without INIT_ADMIN_EMAIL/INIT_ADMIN_PASSWORD set.
#
# Required environment:
#   DATABASE_URL          PostgreSQL connection URL, scheme postgresql:// or
#                         postgres:// (a role that can write to organizations
#                         and users, e.g. haccp_owner). Not needed when
#                         DB_CONTAINER is set.
#   INIT_ADMIN_EMAIL      (bootstrap only) email of the first admin user
#   INIT_ADMIN_PASSWORD   (bootstrap only) password of the first admin user
#                         (hashed with bcrypt)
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
# Passwords are read from the environment (bootstrap) or a hidden prompt
# (menu), never from the command line.
set -euo pipefail

usage() {
  sed -n '2,/^set -euo/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'
}

MENU=0
case "${1:-}" in
  --menu|-m) MENU=1 ;;
  --help|-h) usage; exit 0 ;;
  "") ;;
  *) echo "init_org_user: unknown argument '$1' (try --help)" >&2; exit 1 ;;
esac
if [ "${MENU}" -eq 0 ] && [ -z "${INIT_ADMIN_EMAIL:-}" ] && [ -z "${INIT_ADMIN_PASSWORD:-}" ] && [ -t 0 ]; then
  MENU=1
fi

missing=0
required=""
[ "${MENU}" -eq 1 ] || required="INIT_ADMIN_EMAIL INIT_ADMIN_PASSWORD"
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

# bcrypt ($2b$12$...), the format used by setup-demo.sql.
# hash_password PASSWORD: prints the hash. The password goes through the
# environment of the python process only.
hash_password() {
  HASH_PW="$1" python3 - <<'PY'
import os, sys
pw = os.environ["HASH_PW"].encode()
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
}

# ---------------------------------------------------------------------------
# Interactive menu
# ---------------------------------------------------------------------------

list_users() {
  run_psql -q -v ON_ERROR_STOP=1 -c "
    SELECT u.id, u.email, u.name, u.role,
           CASE WHEN u.is_active THEN 'yes' ELSE 'no' END AS active,
           COALESCE(o.name, '-') AS organization
      FROM users u LEFT JOIN organizations o ON o.id = u.organization_id
     ORDER BY u.id"
}

list_orgs() {
  run_psql -q -v ON_ERROR_STOP=1 -c "SELECT id, name, type FROM organizations ORDER BY id"
}

# prompt_password: sets NEW_PASSWORD from two hidden prompts; returns 1 on
# empty or mismatching input.
prompt_password() {
  local p1 p2
  read -r -s -p "New password: " p1; echo
  read -r -s -p "Repeat password: " p2; echo
  if [ -z "${p1}" ]; then echo "Password must not be empty." >&2; return 1; fi
  if [ "${p1}" != "${p2}" ]; then echo "Passwords do not match." >&2; return 1; fi
  NEW_PASSWORD="${p1}"
}

change_password() {
  local id
  list_users
  read -r -p "ID of the user to change (empty to cancel): " id
  [ -n "${id}" ] || return 0
  case "${id}" in ''|*[!0-9]*) echo "Invalid id." >&2; return 0 ;; esac

  local email
  email="$(run_psql -q -t -A -v ON_ERROR_STOP=1 -v id="${id}" <<'SQL'
SELECT email FROM users WHERE id = :id;
SQL
)"
  if [ -z "${email}" ]; then echo "No user with id ${id}." >&2; return 0; fi

  echo "Changing password for ${email}"
  prompt_password || return 0
  local hash
  hash="$(hash_password "${NEW_PASSWORD}")" || return 0
  NEW_PASSWORD=""
  run_psql -q -v ON_ERROR_STOP=1 -v id="${id}" -v pwhash="${hash}" <<'SQL'
UPDATE users SET password_hash = :'pwhash', updated_at = CURRENT_TIMESTAMP WHERE id = :id;
SQL
  echo "Password updated for ${email}."
}

create_user() {
  local email name role org_id org_name org_type
  read -r -p "Email (empty to cancel): " email
  [ -n "${email}" ] || return 0
  case "${email}" in
    *[[:space:]]*|*@*@*|@*|*@) echo "Invalid email." >&2; return 0 ;;
    *@*) ;;
    *) echo "Invalid email." >&2; return 0 ;;
  esac
  read -r -p "Display name: " name
  [ -n "${name}" ] || { echo "Name must not be empty." >&2; return 0; }
  read -r -p "Role [admin/manager/staff] (default staff): " role
  role="${role:-staff}"
  case "${role}" in admin|manager|staff) ;; *) echo "Invalid role." >&2; return 0 ;; esac

  list_orgs
  read -r -p "Organization ID, or 'n' to create a new one: " org_id
  if [ "${org_id}" = "n" ]; then
    read -r -p "New organization name: " org_name
    [ -n "${org_name}" ] || { echo "Name must not be empty." >&2; return 0; }
    read -r -p "Type [restaurant/chain/supplier] (default restaurant): " org_type
    org_type="${org_type:-restaurant}"
    case "${org_type}" in restaurant|chain|supplier) ;; *) echo "Invalid type." >&2; return 0 ;; esac
  else
    case "${org_id}" in ''|*[!0-9]*) echo "Invalid organization id." >&2; return 0 ;; esac
  fi

  prompt_password || return 0
  local hash
  hash="$(hash_password "${NEW_PASSWORD}")" || return 0
  NEW_PASSWORD=""

  # One transaction: a failure (duplicate email, unknown org) creates nothing.
  if [ "${org_id}" = "n" ]; then
    run_psql -q -v ON_ERROR_STOP=1 \
      -v email="${email}" -v pwhash="${hash}" -v uname="${name}" -v urole="${role}" \
      -v orgname="${org_name}" -v orgtype="${org_type}" <<'SQL'
BEGIN;
WITH org AS (
  INSERT INTO organizations (name, type) VALUES (:'orgname', :'orgtype') RETURNING id
)
INSERT INTO users (email, password_hash, name, role, organization_id)
SELECT :'email', :'pwhash', :'uname', :'urole', org.id FROM org;
COMMIT;
SQL
  else
    run_psql -q -v ON_ERROR_STOP=1 \
      -v email="${email}" -v pwhash="${hash}" -v uname="${name}" -v urole="${role}" \
      -v orgid="${org_id}" <<'SQL'
INSERT INTO users (email, password_hash, name, role, organization_id)
VALUES (:'email', :'pwhash', :'uname', :'urole', :orgid);
SQL
  fi
  echo "User ${email} created."
}

menu() {
  local choice
  while true; do
    echo
    echo "=== HACCP user management ==="
    echo "  1) List users"
    echo "  2) Change a user's password"
    echo "  3) Create a user"
    echo "  q) Quit"
    read -r -p "Choice: " choice || break
    # A failed action (e.g. SQL error) is reported by psql; stay in the menu.
    case "${choice}" in
      1) list_users || true ;;
      2) change_password || true ;;
      3) create_user || true ;;
      q|Q) break ;;
      *) echo "Unknown choice." ;;
    esac
  done
}

if [ "${MENU}" -eq 1 ]; then
  if ! run_psql -q -t -A -v ON_ERROR_STOP=1 -c 'SELECT 1' >/dev/null; then
    echo "init_org_user: cannot query ${db_target}; check DATABASE_URL, that the database is running and that its port is reachable" >&2
    exit 1
  fi
  menu
  exit 0
fi

# ---------------------------------------------------------------------------
# Non-interactive bootstrap
# ---------------------------------------------------------------------------

# Skip early, before hashing, if a user already exists.
if ! existing="$(run_psql -q -t -A -v ON_ERROR_STOP=1 -c 'SELECT count(*) FROM users')"; then
  echo "init_org_user: cannot query ${db_target}; check DATABASE_URL, that the database is running and that its port is reachable" >&2
  exit 1
fi
if [ "${existing}" != "0" ]; then
  echo "init_org_user: ${existing} user(s) already exist, nothing to do"
  exit 0
fi

PASSWORD_HASH="$(hash_password "${INIT_ADMIN_PASSWORD}")"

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