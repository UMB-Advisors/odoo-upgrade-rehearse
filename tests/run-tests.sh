#!/usr/bin/env bash
# SPDX-License-Identifier: AGPL-3.0-or-later
# The test suite, as CI runs it (.github/workflows/ci.yml).
# Needs REHEARSE_TEST_PG (a libpq DSN of a throwaway PostgreSQL whose user may CREATE DATABASE), psql on PATH,
# and python3 with psycopg2 and PyYAML. The database tests skip without REHEARSE_TEST_PG, so any skip, whatever
# its reason, or no test_neutralize_sql test passing, fails this run: a green run means they all ran.
# Exit 0 only when every test passed and none of them was skipped.
set -uo pipefail
cd "$(dirname "$0")/.." || exit 2
log=$(mktemp); trap 'rm -f "$log"' EXIT
python3 -m unittest discover -v -s tests -t tests 2>&1 | tee "$log"
rc=${PIPESTATUS[0]}
if grep -qE " \.\.\. skipped |^(OK|FAILED) \(.*skipped=" "$log"; then
  echo "FAIL: $(grep -cE " \.\.\. skipped " "$log") test(s) skipped ($(grep -c "skipped 'REHEARSE_TEST_PG" "$log") for REHEARSE_TEST_PG): every test must run"; rc=1
fi
if ! grep -qE '^test_[a-z0-9_]+ \(test_neutralize_sql\..*\) \.\.\. ok$' "$log"; then
  echo "FAIL: no test_neutralize_sql test passed (the real-PostgreSQL tests did not run)"; rc=1
fi
echo "run-tests rc $rc"; exit "$rc"
