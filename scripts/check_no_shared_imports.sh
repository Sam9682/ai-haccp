#!/usr/bin/env bash
# Fails if new packages import from the `shared` submodule (Requirement 30.2).
set -u
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
DIRS=("src/backend/remote_mcp" "src/backend/services" "src/backend/oauth")

found=0
for d in "${DIRS[@]}"; do
  [ -d "$ROOT/$d" ] || continue
  if grep -rnE --include='*.py' '^[[:space:]]*(import[[:space:]]+shared([[:space:].,]|$)|from[[:space:]]+shared([[:space:]]|\.))' "$ROOT/$d"; then
    found=1
  fi
done

if [ "$found" -ne 0 ]; then
  echo "FAIL: imports from the shared submodule are not allowed until an audit decision exists (Requirement 30.2)." >&2
  exit 1
fi
echo "OK: no imports from shared in new packages."
