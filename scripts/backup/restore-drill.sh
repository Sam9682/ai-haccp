#!/bin/bash
# Restore drill (task 12.4, Req 25.4, 25.6). Run it monthly:
#
#   docker compose run --rm --entrypoint /scripts/restore-drill.sh backup
#
# 1. Fetches the latest base backup from the off-host storage into a scratch directory.
# 2. Starts a scratch PostgreSQL instance (local only, archiving off) and replays archived WAL.
# 3. Runs `alembic current` against the scratch instance.
# 4. Runs the read-only acceptance subset.
# 5. Prints the elapsed time, to compare with the 2-hour recovery time objective.
#
# The production database and the archive are never written to. Exit status is non-zero on
# any failure.
#
# Environment (the backup service provides the WAL-G variables):
#   DRILL_DIR              scratch directory (default /tmp/restore-drill)
#   DRILL_PORT             scratch instance port (default 55432)
#   DRILL_RECOVERY_TIMEOUT seconds to wait for recovery (default 7200)
#   ALEMBIC_INI            alembic.ini path (default /repo/src/backend/migrations/alembic.ini)
#   ACCEPTANCE_READONLY_CMD command run for the read-only acceptance subset. It receives
#                          DATABASE_URL_OWNER and DRILL_PGURL for the scratch instance.
#                          Default: built-in read-only SQL checks.
set -euo pipefail

: "${WALG_S3_PREFIX:?BACKUP_STORAGE_URL is not set}"
: "${WALG_LIBSODIUM_KEY:?WALG_LIBSODIUM_KEY is not set}"
DRILL_DIR="${DRILL_DIR:-/tmp/restore-drill}"
DRILL_PORT="${DRILL_PORT:-55432}"
DRILL_RECOVERY_TIMEOUT="${DRILL_RECOVERY_TIMEOUT:-7200}"
ALEMBIC_INI="${ALEMBIC_INI:-/repo/src/backend/migrations/alembic.ini}"
DB_NAME="${PGDATABASE:-haccp}"
ADMIN_USER="${PGUSER:-haccp_admin}"
DATA="${DRILL_DIR}/data"
SOCK="${DRILL_DIR}/sock"
START=$(date +%s)

case "${DRILL_DIR}" in
  /|""|/var/lib/postgresql*) echo "drill: refusing DRILL_DIR=${DRILL_DIR}" >&2; exit 1 ;;
esac

cleanup() {
  if [ -f "${DATA}/postmaster.pid" ]; then
    pg_ctl -D "${DATA}" -m immediate stop >/dev/null 2>&1 || true
  fi
  rm -rf "${DRILL_DIR}"
}
trap cleanup EXIT

# Scratch instance only: never reuse the production connection settings.
unset PGHOST PGUSER PGPASSWORD PGDATA
rm -rf "${DRILL_DIR}"
mkdir -p "${SOCK}"
chmod 700 "${DRILL_DIR}"

echo "drill: fetching the latest base backup"
wal-g backup-fetch "${DATA}" LATEST
chmod 700 "${DATA}"

# recovery.signal makes the instance replay archived WAL, then promote.
touch "${DATA}/recovery.signal"
echo "drill: starting the scratch instance on port ${DRILL_PORT}"
pg_ctl -D "${DATA}" -w -t 120 -l "${DRILL_DIR}/postgres.log" \
  -o "-p ${DRILL_PORT} -c listen_addresses=127.0.0.1 -c unix_socket_directories=${SOCK} -c archive_mode=off -c restore_command='wal-g wal-fetch %f %p' -c hot_standby=on" \
  start || true

# The instance accepts connections once recovery is consistent. Wait for promotion.
deadline=$((START + DRILL_RECOVERY_TIMEOUT))
until [ "$(psql -X -At -h "${SOCK}" -p "${DRILL_PORT}" -U "${ADMIN_USER}" -d postgres \
          -c 'SELECT NOT pg_is_in_recovery()' 2>/dev/null || true)" = "t" ]; do
  if [ "$(date +%s)" -ge "${deadline}" ]; then
    echo "drill: recovery did not finish in ${DRILL_RECOVERY_TIMEOUT}s" >&2
    tail -n 30 "${DRILL_DIR}/postgres.log" >&2 || true
    exit 1
  fi
  sleep 5
done
echo "drill: recovery finished"

DRILL_PGURL="postgresql://haccp_owner@127.0.0.1:${DRILL_PORT}/${DB_NAME}"
export DATABASE_URL_OWNER="${DRILL_PGURL}"
export DRILL_PGURL

echo "drill: alembic current"
if command -v alembic >/dev/null 2>&1 && [ -f "${ALEMBIC_INI}" ]; then
  alembic -c "${ALEMBIC_INI}" current
else
  # The backup image has no Alembic. Read the same revision from the version table.
  echo "drill: alembic is not installed here, reading alembic_version instead"
  psql -X -At -h "${SOCK}" -p "${DRILL_PORT}" -U "${ADMIN_USER}" -d "${DB_NAME}" \
    -c 'SELECT version_num FROM alembic_version' | grep -q . \
    || { echo "drill: no revision found in alembic_version" >&2; exit 1; }
  psql -X -At -h "${SOCK}" -p "${DRILL_PORT}" -U "${ADMIN_USER}" -d "${DB_NAME}" \
    -c 'SELECT version_num FROM alembic_version'
fi

echo "drill: read-only acceptance subset"
if [ -n "${ACCEPTANCE_READONLY_CMD:-}" ]; then
  bash -c "${ACCEPTANCE_READONLY_CMD}"
else
  # Every statement runs in a read-only transaction.
  psql -X -v ON_ERROR_STOP=1 -h "${SOCK}" -p "${DRILL_PORT}" -U "${ADMIN_USER}" -d "${DB_NAME}" <<'EOSQL'
BEGIN READ ONLY;
SELECT 'organizations' AS table_name, count(*) FROM organizations
UNION ALL SELECT 'establishments', count(*) FROM establishments
UNION ALL SELECT 'audit_events', count(*) FROM audit_events;
COMMIT;
EOSQL
fi

ELAPSED=$(( $(date +%s) - START ))
printf 'drill: OK. Elapsed %02d:%02d:%02d (recovery time objective: 02:00:00)\n' \
  $((ELAPSED / 3600)) $((ELAPSED % 3600 / 60)) $((ELAPSED % 60))
