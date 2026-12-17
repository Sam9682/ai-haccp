#!/usr/bin/env bash
# Single acceptance command (task 10.2, Req 26.3-26.6, 27.1, 27.27, 27.28, 27.30).
#
#   make acceptance        (or: bash scripts/acceptance.sh)
#
# Steps (the first failure stops the run with a non-zero status):
#   1. Tenant-isolation group: the T11 tests and the Property 3 tests, run on
#      their own and required to all pass (Req 26.4).
#   2. Full run against a fresh database: tests/ (T01..T24 acceptance tests, the
#      REST regression checks, unit tests) with coverage of `services` >= 90%.
#      The pytest fixtures create a new database and apply the migrations through
#      scripts/db/migrate.sh, so every run starts from a freshly migrated schema.
#   3. Result check: each automated identifier T01..T24 has a passing test, and no
#      acceptance test failed or was skipped. T22 is the manual Android test.
#
# Needs Docker (testcontainers) or TEST_DATABASE_ADMIN_URL, plus psql, alembic
# and `pip install -r tests/requirements.txt`. Without a database, tests skip
# and the run fails instead of passing silently.
#
# Environment: PYTHON (default python3), COVERAGE_MIN (default 90).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"
PYTHON="${PYTHON:-python3}"
COVERAGE_MIN="${COVERAGE_MIN:-90}"
REPORT_DIR="$(mktemp -d)"
trap 'rm -rf "${REPORT_DIR}"' EXIT

# Put the interpreter's bin directory first so migrate.sh finds its alembic.
PATH="$(dirname "$(command -v "${PYTHON}")"):${PATH}"
export PATH

echo "== 1/3 Tenant-isolation group (T11, Property 3) =="
"${PYTHON}" -m pytest tests -v -p no:cacheprovider \
  -k "T11 or property_3 or Property3 or property3" \
  --junitxml="${REPORT_DIR}/isolation.xml"
"${PYTHON}" scripts/check_acceptance_results.py group "${REPORT_DIR}/isolation.xml"

echo "== 2/3 Acceptance T01-T24, REST regression, coverage of services >= ${COVERAGE_MIN}% =="
"${PYTHON}" -m pytest tests -v -rs -p no:cacheprovider \
  --cov=services --cov-report=term-missing --cov-fail-under="${COVERAGE_MIN}" \
  --junitxml="${REPORT_DIR}/suite.xml"

echo "== 3/3 Identifier and skip check =="
"${PYTHON}" scripts/check_acceptance_results.py suite "${REPORT_DIR}/suite.xml"

echo "acceptance: all checks passed"
