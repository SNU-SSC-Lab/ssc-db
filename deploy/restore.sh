#!/usr/bin/env bash
# Restore a PostgreSQL custom-format dump into a staging database, verify migrations, counts, and
# security invariants, then swap it into place while preserving the previous database as ssc_old_<ts>.
# Run deploy/install.sh first on a fresh machine (this script does not define database roles).
#   sudo bash /opt/ssc-db/deploy/restore.sh /var/backups/ssc-db/local/ssc-db-YYYYMMDDTHHMMSSZ.dump --replace
set -euo pipefail
umask 077

ROOT=$(cd "$(dirname "$0")/.." && pwd)
PYTHON="$ROOT/.venv/bin/python"
DATABASE=ssc
SOCKET=${SSC_DB_SOCKET:-/run/postgresql}
PORT=${SSC_DB_PORT:-5432}

die() { printf 'restore: %s\n' "$*" >&2; exit 1; }
as_postgres() { runuser -u postgres -- "$@"; }
pg_sql() { as_postgres psql -X -q -v ON_ERROR_STOP=1 -h "$SOCKET" -p "$PORT" -d "$1" -c "$2"; }

DUMP=""
REPLACE=0
while [ "$#" -gt 0 ]; do
  case "$1" in
    --replace) REPLACE=1 ;;
    -h|--help)
      printf 'usage: sudo bash deploy/restore.sh <dump-path> [--replace]\n'
      exit 0
      ;;
    -*)
      die "unknown option: $1 (usage: sudo bash deploy/restore.sh <dump-path> [--replace])"
      ;;
    *)
      [ -z "$DUMP" ] || die "unexpected extra argument: $1"
      DUMP=$1
      ;;
  esac
  shift
done

[ -n "$DUMP" ] || die "usage: sudo bash deploy/restore.sh <dump-path> [--replace]"
[ "$(id -u)" = 0 ] || die "run as root"
[[ "$PORT" =~ ^[1-9][0-9]*$ ]] || die "invalid SSC_DB_PORT: $PORT"
[ -x "$PYTHON" ] || die "virtual environment missing; run deploy/install.sh first"
[ -f "$DUMP" ] || die "dump file not found: $DUMP"
[ -s "$DUMP" ] || die "dump file is empty: $DUMP"

DUMP=$(realpath "$DUMP")
DIR=$(dirname "$DUMP")
BASE=$(basename "$DUMP")
SHA=""
COUNTS=""
if [[ "$BASE" == *.dump ]]; then
  STEM=${BASE%.dump}
  [ -f "$DIR/${STEM}.sha256" ] && SHA="$DIR/${STEM}.sha256"
  [ -f "$DIR/${STEM}.counts" ] && COUNTS="$DIR/${STEM}.counts"
fi

# Run from ROOT so runuser -u postgres starts in a readable directory even if the caller is in /root.
cd "$ROOT"

if [ -d /var/backups/ssc-db/local ]; then
  LOCK_FILE=/var/backups/ssc-db/local/.restore.lock
else
  LOCK_FILE=/tmp/ssc-db-restore.lock
fi
exec 9>"$LOCK_FILE"
flock 9

# 1. Roles must already exist (defined in migrations/0001_members.sql and deploy/install.sh).
as_postgres "$PYTHON" "$ROOT/deploy/backup_lib.py" check-roles --socket "$SOCKET" --port "$PORT"

# 2. Verify sibling SHA-256 before restoring when present.
if [ -n "$SHA" ]; then
  (cd "$DIR" && sha256sum -c --quiet "$SHA") || die "checksum mismatch for $BASE"
fi

# 3. Refuse to replace an existing database unless --replace was explicitly passed.
target_exists=$(as_postgres psql -X -q -At -h "$SOCKET" -p "$PORT" -d postgres \
  -c "select 1 from pg_database where datname = '${DATABASE}'")
if [ "$target_exists" = 1 ] && [ "$REPLACE" != 1 ]; then
  die "database ${DATABASE} already exists; pass --replace to replace it after staging verification"
fi

# Use lowercase UTC stamp so PostgreSQL identifiers match with or without double quotes.
ts=$(date -u +%Y%m%dt%H%M%Sz)
STAGE_DB="${DATABASE}_restore_${ts}_$$"
OLD_DB="${DATABASE}_old_${ts}"
if [ "$(as_postgres psql -X -q -At -h "$SOCKET" -p "$PORT" -d postgres \
  -c "select 1 from pg_database where datname = '${OLD_DB}'")" = 1 ]; then
  OLD_DB="${DATABASE}_old_${ts}_$$"
fi

stage_created=0
conn_blocked=0
old_renamed=0
swapped=0
postgrest_stopped=0

cleanup() {
  if [ "$swapped" = 0 ]; then
    if [ "$old_renamed" = 1 ]; then
      as_postgres psql -X -q -h "$SOCKET" -p "$PORT" -d postgres \
        -c "alter database \"${OLD_DB}\" rename to \"${DATABASE}\"" >/dev/null 2>&1 || true
      as_postgres psql -X -q -h "$SOCKET" -p "$PORT" -d postgres \
        -c "alter database \"${DATABASE}\" with allow_connections true" >/dev/null 2>&1 || true
    elif [ "$conn_blocked" = 1 ]; then
      as_postgres psql -X -q -h "$SOCKET" -p "$PORT" -d postgres \
        -c "alter database \"${DATABASE}\" with allow_connections true" >/dev/null 2>&1 || true
    fi
    if [ "$stage_created" = 1 ]; then
      as_postgres psql -X -q -h "$SOCKET" -p "$PORT" -d postgres \
        -c "drop database if exists \"${STAGE_DB}\" with (force)" >/dev/null 2>&1 || true
    fi
    if [ "$postgrest_stopped" = 1 ]; then
      systemctl start ssc-postgrest.service >/dev/null 2>&1 || true
    fi
  fi
}
trap cleanup EXIT

# 4. Restore into a fresh staging DB without touching the live database or PostgREST.
as_postgres createdb --host="$SOCKET" --port="$PORT" --encoding=UTF8 --locale=C.UTF-8 --template=template0 "$STAGE_DB"
stage_created=1

as_postgres pg_restore --host="$SOCKET" --port="$PORT" --exit-on-error --single-transaction \
  --dbname="$STAGE_DB" < "$DUMP"

# 5. Verify migration compatibility + optional .counts, apply any pending migrations on staging,
#    and verify all security invariants before touching the live database.
if [ -n "$COUNTS" ]; then
  as_postgres "$PYTHON" "$ROOT/deploy/backup_lib.py" verify-staging \
    --database "$STAGE_DB" \
    --socket "$SOCKET" \
    --port "$PORT" \
    --migrations-dir "$ROOT/migrations" \
    --manifest - < "$COUNTS"
else
  as_postgres "$PYTHON" "$ROOT/deploy/backup_lib.py" verify-staging \
    --database "$STAGE_DB" \
    --socket "$SOCKET" \
    --port "$PORT" \
    --migrations-dir "$ROOT/migrations"
fi

as_postgres env PYTHONPATH="$ROOT" DATABASE_URL="postgresql:///${STAGE_DB}?host=${SOCKET}&port=${PORT}" \
  "$PYTHON" -m ssc_db.migrate

as_postgres "$PYTHON" "$ROOT/deploy/backup_lib.py" verify-privileges \
  --database "$STAGE_DB" \
  --socket "$SOCKET" \
  --port "$PORT"

# 6. Staging DB is fully verified. Stop PostgREST, swap databases preserving OLD_DB, truncate sessions.
if systemctl is-active -q ssc-postgrest.service 2>/dev/null; then
  systemctl stop ssc-postgrest.service
  postgrest_stopped=1
fi

target_exists=$(as_postgres psql -X -q -At -h "$SOCKET" -p "$PORT" -d postgres \
  -c "select 1 from pg_database where datname = '${DATABASE}'")
if [ "$target_exists" = 1 ]; then
  [ "$REPLACE" = 1 ] || die "database ${DATABASE} appeared during restore; re-run with --replace"
  conn_blocked=1
  pg_sql postgres "alter database \"${DATABASE}\" with allow_connections false"
  pg_sql postgres "select pg_terminate_backend(pid, 5000) from pg_stat_activity where datname = '${DATABASE}' and pid <> pg_backend_pid()"
  pg_sql postgres "alter database \"${DATABASE}\" rename to \"${OLD_DB}\""
  old_renamed=1
fi

pg_sql postgres "alter database \"${STAGE_DB}\" rename to \"${DATABASE}\""
swapped=1

if [ "$old_renamed" = 1 ]; then
  pg_sql postgres "alter database \"${OLD_DB}\" with allow_connections true"
fi

# Invalidate pre-restore sessions (up to 30d TTL) so logged-out sessions cannot return.
pg_sql "$DATABASE" "truncate table ssc.sessions"

# 7. Finish with deploy/install.sh to confirm migrations, roles, PostgREST, and verify.py.
bash "$ROOT/deploy/install.sh"

if [ "$old_renamed" = 1 ]; then
  printf 'note: previous database preserved as %s; inspect and drop manually once verified (DROP DATABASE %s;)\n' \
    "$OLD_DB" "$OLD_DB"
fi
printf 'note: ssc.sessions was truncated; re-apply any member deactivations or role changes made after the dump.\n'
printf 'ok: restored %s from %s\n' "$DATABASE" "$DUMP"
