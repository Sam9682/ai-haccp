#!/bin/sh
# Mounted into /docker-entrypoint-initdb.d of the postgres service (task 12.2).
# Runs once, on first initialisation of an empty data directory, as the bootstrap
# administrator (POSTGRES_USER). It creates the three application roles with
# scripts/db/provision_roles.sql and hands the database to haccp_owner, so that
# no application service ever connects as a superuser.
#
# Requires in the container environment: HACCP_APP_PASSWORD, HACCP_AUTH_PASSWORD,
# HACCP_OWNER_PASSWORD. For an existing database, run provision_roles.sql by hand
# (see scripts/db/migrate.sh).
set -eu
psql -X -q -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
  -f /provision/provision_roles.sql
psql -X -q -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" <<EOSQL
ALTER DATABASE "$POSTGRES_DB" OWNER TO haccp_owner;
EOSQL
