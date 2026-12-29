#!/usr/bin/env bash
# Start a disposable PostgreSQL 16 and PostgREST, apply the migrations to database ssc_test,
# run the given command with the stack's addresses in its environment, then remove everything.
#   bash dev/run.sh uv run --frozen python -m unittest discover -s tests
# Set SSC_DB_TEST_PREFIX to override the default per-run container/network prefix.
set -euo pipefail
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")/.."

UV=${UV:-uv}
POSTGRES_IMAGE=postgres@sha256:e7642ac3e515e24afb33f63eb6a21f3326e4c0ae6110129f5ef206ee48502c93 # 16.16-alpine3.25
POSTGREST_IMAGE=postgrest/postgrest@sha256:ffef8afee67c1496cf617f21720073295ea5cf8809e8b9b9c1adbb58853f68fe # 16.8
rand_hex() { head -c 3 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
PREFIX=${SSC_DB_TEST_PREFIX:-ssc-db-dev-$$-$(rand_hex)}
if [[ ! "$PREFIX" =~ ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,55}$ ]]; then
  echo "invalid SSC_DB_TEST_PREFIX: ${PREFIX}" >&2
  exit 2
fi
NET=${PREFIX}-net
PG=${PREFIX}-pg
REST=${PREFIX}-rest

[ "$#" -gt 0 ] || { echo "usage: bash dev/run.sh <command...>" >&2; exit 2; }
if docker ps -a --format '{{.Names}}' | grep -qxF -e "$PG" -e "$REST" \
  || docker network inspect "$NET" >/dev/null 2>&1; then
  echo "a container or network for prefix ${PREFIX} already exists; not touching it" >&2
  exit 3
fi
net_created=0
pg_created=0
rest_created=0
cleanup() {
  [ "$rest_created" != 1 ] || docker rm -f -v "$REST" >/dev/null 2>&1 || true
  [ "$pg_created" != 1 ] || docker rm -f -v "$PG" >/dev/null 2>&1 || true
  [ "$net_created" != 1 ] || docker network rm "$NET" >/dev/null 2>&1 || true
}

secret() { head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
wait_for() { # wait_for <tries> <command...>
  local tries=$1; shift
  for _ in $(seq 1 "$tries"); do "$@" && return 0; sleep 0.5; done
  echo "timed out waiting for: $*" >&2
  return 1
}
published_port() { docker port "$1" "$2" | head -1 | sed 's/.*://'; }
postgrest_is_ready() { [ "$(curl -s -o /dev/null -w '%{http_code}' "$SSC_DB_TEST_REST_ADMIN/ready")" = 200 ]; }

owner_password=$(secret)
rest_password=$(secret)
SSC_DB_TEST_JWT_SECRET=$(secret)

if ! net_err=$(docker network create "$NET" 2>&1); then
  if docker network inspect "$NET" >/dev/null 2>&1; then
    echo "a container or network for prefix ${PREFIX} already exists; not touching it" >&2
    exit 3
  fi
  echo "$net_err" >&2
  exit 1
fi
net_created=1
trap cleanup EXIT
if ! pg_err=$(docker create --name "$PG" --network "$NET" -p 127.0.0.1::5432 \
  -e POSTGRES_PASSWORD="$owner_password" -e POSTGRES_DB=ssc_test "$POSTGRES_IMAGE" \
  -c logging_collector=on 2>&1); then # the log goes to a file, as on the DB machine, and the tests read it
  if docker container inspect "$PG" >/dev/null 2>&1; then
    echo "a container or network for prefix ${PREFIX} already exists; not touching it" >&2
    exit 3
  fi
  echo "$pg_err" >&2
  exit 1
fi
pg_created=1
docker start "$PG" >/dev/null
# The image's first-boot server listens on the socket only, so a TCP answer means the real one is up.
wait_for 120 docker exec "$PG" pg_isready -q -h 127.0.0.1 -U postgres -d ssc_test
SSC_DB_TEST_URL="postgres://postgres:${owner_password}@127.0.0.1:$(published_port "$PG" 5432/tcp)/ssc_test"

DATABASE_URL="$SSC_DB_TEST_URL" "$UV" run --frozen python -m ssc_db.migrate

docker exec -i "$PG" psql -q -v ON_ERROR_STOP=1 -U postgres -d ssc_test <<SQL
create role web_anon nologin;
create role authenticator login noinherit password '${rest_password}';
grant ssc_web, ssc_ax, ssc_tcad, ssc_control, web_anon to authenticator;
SQL

if ! rest_err=$(docker create --name "$REST" --network "$NET" -p 127.0.0.1::3000 -p 127.0.0.1::3001 \
  -e PGRST_DB_URI="postgres://authenticator:${rest_password}@${PG}:5432/ssc_test" \
  -e PGRST_DB_SCHEMAS=ssc -e PGRST_DB_ANON_ROLE=web_anon \
  -e PGRST_OPENAPI_MODE=disabled \
  -e PGRST_ADMIN_SERVER_HOST=0.0.0.0 -e PGRST_ADMIN_SERVER_PORT=3001 \
  -e PGRST_DB_MAX_ROWS=500 -e PGRST_DB_POOL_ACQUISITION_TIMEOUT=5 \
  -e PGRST_JWT_SECRET="$SSC_DB_TEST_JWT_SECRET" "$POSTGREST_IMAGE" 2>&1); then
  if docker container inspect "$REST" >/dev/null 2>&1; then
    echo "a container or network for prefix ${PREFIX} already exists; not touching it" >&2
    exit 3
  fi
  echo "$rest_err" >&2
  exit 1
fi
rest_created=1
docker start "$REST" >/dev/null
SSC_DB_TEST_REST="http://127.0.0.1:$(published_port "$REST" 3000/tcp)"
SSC_DB_TEST_REST_ADMIN="http://127.0.0.1:$(published_port "$REST" 3001/tcp)"
wait_for 60 postgrest_is_ready

export SSC_DB_TEST_URL SSC_DB_TEST_REST SSC_DB_TEST_REST_ADMIN SSC_DB_TEST_JWT_SECRET SSC_DB_TEST_STRICT=1
rc=0
"$@" || rc=$?
if [ "$rc" -ne 0 ]; then
  echo "--- postgrest log, last 25 lines" >&2
  docker logs --tail 25 "$REST" >&2 || true
fi
exit "$rc"
