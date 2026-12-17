#!/bin/sh
# Entrypoint of the `backup` service (task 12.4, Req 25.1, 25.5, 25.7).
#
# Takes a full base backup once a day at BACKUP_HOUR_UTC (default 02) and, after each
# backup, deletes full backups beyond BACKUP_RETENTION_FULL. A backup is also taken at
# start when the storage holds none. WAL files are archived continuously by the postgres
# service (archive_command = wal-g wal-push). Archives and base backups are encrypted by
# WAL-G with WALG_LIBSODIUM_KEY and stored at WALG_S3_PREFIX (from BACKUP_STORAGE_URL).
#
# A failed run is logged and retried after BACKUP_RETRY_SECONDS (default 900).
set -eu

: "${WALG_S3_PREFIX:?BACKUP_STORAGE_URL is not set}"
: "${WALG_LIBSODIUM_KEY:?WALG_LIBSODIUM_KEY is not set}"
: "${BACKUP_RETENTION_FULL:=7}"
: "${BACKUP_HOUR_UTC:=02}"
: "${BACKUP_RETRY_SECONDS:=900}"
: "${PGDATA:=/var/lib/postgresql/data}"

case "${BACKUP_RETENTION_FULL}" in
  ''|*[!0-9]*|0) echo "backup: BACKUP_RETENTION_FULL must be a positive integer" >&2; exit 1 ;;
esac
case "${BACKUP_HOUR_UTC}" in
  ''|*[!0-9]*) echo "backup: BACKUP_HOUR_UTC must be 0-23" >&2; exit 1 ;;
esac
HOUR=$(echo "${BACKUP_HOUR_UTC}" | sed 's/^0*//')
HOUR=${HOUR:-0}
[ "${HOUR}" -ge 0 ] && [ "${HOUR}" -le 23 ] || { echo "backup: BACKUP_HOUR_UTC must be 0-23" >&2; exit 1; }

log() { echo "backup: $(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }

run_backup() {
  log "wal-g backup-push"
  wal-g backup-push "${PGDATA}" || return 1
  log "wal-g delete retain FULL ${BACKUP_RETENTION_FULL}"
  wal-g delete retain FULL "${BACKUP_RETENTION_FULL}" --confirm || return 1
  log "done"
}

# Seconds until the next HOUR:00 UTC.
seconds_until_next_run() {
  now=$(date -u +%s)
  today=$(date -u -d "$(date -u +%Y-%m-%d) ${HOUR}:00:00" +%s)
  if [ "${today}" -gt "${now}" ]; then
    echo $((today - now))
  else
    echo $((today + 86400 - now))
  fi
}

# Wait for postgres, then back up at once if there is no base backup yet.
until pg_isready -q; do log "waiting for postgres"; sleep 5; done
if ! wal-g backup-list 2>/dev/null | grep -q '^base_'; then
  until run_backup; do log "initial backup failed, retrying in ${BACKUP_RETRY_SECONDS}s"; sleep "${BACKUP_RETRY_SECONDS}"; done
fi

while true; do
  wait_s=$(seconds_until_next_run)
  log "next backup in ${wait_s}s"
  sleep "${wait_s}"
  until run_backup; do log "backup failed, retrying in ${BACKUP_RETRY_SECONDS}s"; sleep "${BACKUP_RETRY_SECONDS}"; done
done
