#!/usr/bin/env bash
# Restore database ssc from a custom-format pg_dump file.
# On a fresh machine, run deploy/install.sh first so roles and PostgREST exist, then run:
#   sudo bash /opt/ssc-db/deploy/restore.sh /path/to/ssc-db-YYYYMMDDTHHMMSSZ.dump --replace
set -euo pipefail

ROOT=$(cd "$(dirname "$0")/.." && pwd)
PYTHON="$ROOT/.venv/bin/python"
DATABASE=${SSC_DB_NAME:-ssc}
SOCKET=${SSC_DB_SOCKET:-/run/postgresql}
UNIT=ssc-postgrest.service

die() { printf 'restore: %s\n' "$*" >&2; exit 1; }
as_postgres() {
  if [ -n "${PGPORT:-}" ]; then
    runuser -u postgres -- env PGPORT="$PGPORT" "$@"
  else
    runuser -u postgres -- "$@"
  fi
}

[ "$(id -u)" = 0 ] || die "run as root"
[ "$#" -ge 1 ] && [ "$#" -le 2 ] || die "usage: sudo bash deploy/restore.sh <dump-path> [--replace]"
DUMP=$1
REPLACE=0
if [ "$#" -eq 2 ]; then
  [ "$2" = "--replace" ] || die "unknown option: $2"
  REPLACE=1
fi

[ -x "$PYTHON" ] || die "virtual environment missing; run deploy/install.sh first"
[ -f "$DUMP" ] || die "dump file not found: $DUMP"

# Verify sibling .sha256 when present.
if [[ "$DUMP" == *.dump ]]; then
  sha_file="${DUMP%.dump}.sha256"
  if [ -f "$sha_file" ]; then
    (cd "$(dirname "$DUMP")" && sha256sum -c --quiet "$(basename "$sha_file")") \
      || die "checksum mismatch for $DUMP"
  fi
fi

# Roles live in migrations/0001_members.sql and deploy/install.sh; restore.sh never defines them.
as_postgres "$PYTHON" "$ROOT/deploy/backup_lib.py" check-roles --socket "$SOCKET"

db_exists=$(as_postgres psql -X -q -At -h "$SOCKET" -d postgres \
  -c "select 1 from pg_database where datname = '$DATABASE'")
if [ "$db_exists" = 1 ] && [ "$REPLACE" != 1 ]; then
  die "database $DATABASE already exists; pass --replace to drop and restore it"
fi

was_active=0
if systemctl is-active -q "$UNIT" 2>/dev/null; then
  was_active=1
  systemctl stop "$UNIT"
fi

as_postgres psql -X -q -v ON_ERROR_STOP=1 -h "$SOCKET" -d postgres \
  -c "drop database if exists ${DATABASE} with (force)"
as_postgres createdb --host="$SOCKET" --encoding=UTF8 --locale=C.UTF-8 --template=template0 "$DATABASE"

# Stream through stdin so root can restore a dump located outside postgres-readable directories.
as_postgres pg_restore --host="$SOCKET" --exit-on-error --single-transaction --dbname="$DATABASE" < "$DUMP"

as_postgres env PYTHONPATH="$ROOT" DATABASE_URL="postgresql:///$DATABASE?host=$SOCKET" "$PYTHON" -m ssc_db.migrate --plan

if [ "$was_active" = 1 ]; then
  systemctl start "$UNIT"
  "$PYTHON" "$ROOT/deploy/verify.py"
fi

printf 'ok: restored %s from %s\n' "$DATABASE" "$DUMP"
