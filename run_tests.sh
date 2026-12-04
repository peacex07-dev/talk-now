#!/bin/sh
# Run every test. SQLite by default; set DATABASE_URL to a THROWAWAY Postgres to run against Postgres (it wipes the public schema!).
cd "$(dirname "$0")" && set -e
for t in test_strikes test_ranking test_local test_quick test_accounts; do python3 $t.py; done
echo "ALL SUITES PASSED ($( [ -n "$DATABASE_URL" ] && echo Postgres || echo SQLite ))"
