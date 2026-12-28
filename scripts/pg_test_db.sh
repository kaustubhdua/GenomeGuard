#!/usr/bin/env bash
# Bring up a throwaway PostgreSQL cluster for the production-backend tests, and print its URL.
#
# Why this exists: `backend/tests/test_postgres_integration.py` and its siblings skip unless
# GG_TEST_DATABASE_URL points at a real PostgreSQL. For a long time nothing in the repository said
# how to get one, so the 28 tests covering the PRODUCTION persistence layer never ran, and two of
# them had gone stale without anything failing. A one-command database is the fix for that, not
# more discipline.
#
#   eval "$(scripts/pg_test_db.sh)"    # exports GG_TEST_DATABASE_URL
#   make test-postgres
#
# The cluster is disposable and trust-authenticated on a non-default port. It is for tests on a
# development machine and nothing else: do not point a deployment at it.
set -euo pipefail

PORT="${GG_PG_TEST_PORT:-5433}"
DATA="${GG_PG_TEST_DATA:-/var/lib/postgresql/ggtest}"
DB="${GG_PG_TEST_DB:-genomeguard_test}"

# Find the server binaries. `psql` being on PATH does not mean `initdb` is: on Debian and Ubuntu
# the server lives under /usr/lib/postgresql/<major>/bin while only the client is linked.
if command -v initdb >/dev/null 2>&1; then
  BIN="$(dirname "$(command -v initdb)")"
else
  # printf over the glob rather than parsing ls. With no match the pattern stays
  # literal, which the -x guard below rejects just as an empty value would.
  BIN="$(printf '%s\n' /usr/lib/postgresql/*/bin | sort -V | tail -1)"
fi
if [ -z "${BIN:-}" ] || [ ! -x "$BIN/initdb" ]; then
  echo "error: no PostgreSQL server binaries found (looked for initdb and /usr/lib/postgresql/*/bin)" >&2
  echo "       install the server package, e.g. apt-get install -y postgresql" >&2
  exit 1
fi

# PostgreSQL refuses to run as root, so as root we do the work as the postgres user.
if [ "$(id -u)" -eq 0 ]; then
  if ! id postgres >/dev/null 2>&1; then
    echo "error: running as root but there is no postgres user to drop to" >&2
    exit 1
  fi
  AS_PG() { su postgres -c "$1"; }
  mkdir -p "$DATA"; chown postgres:postgres "$DATA"
else
  AS_PG() { bash -c "$1"; }
  mkdir -p "$DATA"
fi

if [ ! -s "$DATA/PG_VERSION" ]; then
  # -A trust: no passwords. Acceptable only because this cluster is disposable and local.
  AS_PG "$BIN/initdb -D '$DATA' -A trust -E UTF8" >&2
fi

if ! AS_PG "$BIN/pg_ctl -D '$DATA' status" >/dev/null 2>&1; then
  # The log must live somewhere the postgres user can write; pointing it at a scratch directory
  # owned by root makes pg_ctl report a successful start and then exit silently.
  AS_PG "$BIN/pg_ctl -D '$DATA' -o '-p $PORT -k /tmp' -l '$DATA/server.log' -w start" >&2
fi

if ! AS_PG "$BIN/psql -h 127.0.0.1 -p $PORT -lqt" 2>/dev/null | cut -d'|' -f1 | grep -qw "$DB"; then
  AS_PG "$BIN/createdb -h 127.0.0.1 -p $PORT '$DB'" >&2
fi

echo "export GG_TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:$PORT/$DB"
