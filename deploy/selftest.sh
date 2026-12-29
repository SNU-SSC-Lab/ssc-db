#!/usr/bin/env bash
# Run this checkout's test suite against the PostgreSQL and the PostgREST binary that
# deploy/install.sh put on this machine. It uses scratch databases and a second PostgREST on
# another port, and removes them when it ends. It does not read or write the club database.
#   sudo bash /opt/ssc-db/deploy/selftest.sh
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)

TEST_DATABASE=ssc_test # tests/stack.py refuses a database whose name does not start with ssc_test
# The tests call ssc_ax functions over HTTP, which the installed PostgREST must not allow. So the
# second PostgREST logs in as its own role. Peer authentication needs a system user of that name.
TEST_ROLE=ssc_selftest
SOCKET=/run/postgresql
PORT=3999
ADMIN_PORT=3998
POSTGREST=/usr/local/bin/postgrest

die() { printf 'selftest: %s\n' "$*" >&2; exit 1; }
as_postgres() { runuser -u postgres -- "$@"; }

[ "$(id -u)" = 0 ] || die "run as root"
[ -x "$POSTGREST" ] && [ -x "$ROOT/.venv/bin/python" ] || die "run deploy/install.sh first"

rest_pid=
log=
remove_everything() {
  if [ -n "$rest_pid" ]; then
    kill "$rest_pid" 2>/dev/null || true
    wait "$rest_pid" 2>/dev/null || true
  fi
  as_postgres psql -X -q -v ON_ERROR_STOP=1 -d postgres <<SQL
set client_min_messages = error;
drop database if exists ${TEST_DATABASE}_scratch with (force);
drop database if exists $TEST_DATABASE with (force);
drop role if exists $TEST_ROLE;
SQL
  ! id -u "$TEST_ROLE" >/dev/null 2>&1 || userdel "$TEST_ROLE"
  [ -z "$log" ] || rm -f "$log"
}
trap remove_everything EXIT
remove_everything # whatever an interrupted run left behind
log=$(mktemp)

useradd --system --no-create-home --shell /sbin/nologin "$TEST_ROLE"
as_postgres createdb --encoding=UTF8 --locale=C.UTF-8 --template=template0 "$TEST_DATABASE"
cd "$ROOT"
export SSC_DB_TEST_URL="postgresql:///$TEST_DATABASE?host=$SOCKET"
as_postgres env DATABASE_URL="$SSC_DB_TEST_URL" .venv/bin/python -m ssc_db.migrate >/dev/null
as_postgres psql -X -q -v ON_ERROR_STOP=1 -d "$TEST_DATABASE" <<SQL
create role $TEST_ROLE login noinherit;
grant ssc_web, ssc_ax, ssc_tcad, ssc_control, web_anon to $TEST_ROLE;
SQL

export SSC_DB_TEST_REST="http://127.0.0.1:$PORT"
export SSC_DB_TEST_REST_ADMIN="http://127.0.0.1:$ADMIN_PORT"
SSC_DB_TEST_JWT_SECRET=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')
export SSC_DB_TEST_JWT_SECRET SSC_DB_TEST_STRICT=1
PGRST_DB_URI="postgres:///$TEST_DATABASE?host=$SOCKET" PGRST_DB_SCHEMAS=ssc PGRST_DB_ANON_ROLE=web_anon \
  PGRST_SERVER_HOST=127.0.0.1 PGRST_SERVER_PORT=$PORT \
  PGRST_OPENAPI_MODE=disabled PGRST_ADMIN_SERVER_HOST=127.0.0.1 PGRST_ADMIN_SERVER_PORT=$ADMIN_PORT \
  PGRST_DB_MAX_ROWS=500 PGRST_DB_POOL_ACQUISITION_TIMEOUT=5 \
  PGRST_JWT_SECRET=$SSC_DB_TEST_JWT_SECRET \
  setpriv --reuid "$TEST_ROLE" --regid "$TEST_ROLE" --init-groups "$POSTGREST" >"$log" 2>&1 &
rest_pid=$!
for _ in $(seq 1 60); do
  [ "$(curl -s -o /dev/null -w '%{http_code}' "$SSC_DB_TEST_REST_ADMIN/ready")" != 200 ] || break
  sleep 0.5
done

rc=0
PYTHONDONTWRITEBYTECODE=1 as_postgres .venv/bin/python -m unittest discover -s tests || rc=$?
if [ "$rc" -ne 0 ]; then
  echo "--- postgrest log, last 25 lines" >&2
  tail -n 25 "$log" >&2
fi
exit "$rc"
