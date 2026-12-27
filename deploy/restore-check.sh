#!/usr/bin/env bash
# Verify a dump by checking its SHA-256, restoring it into a temporary database, and checking row
# counts, migrations, RLS, function privileges, and default privileges.
#   sudo -u postgres bash /opt/ssc-db/deploy/restore-check.sh /var/backups/ssc-db/local/ssc-db-....dump
set -euo pipefail
umask 077

ROOT=$(cd "$(dirname "$0")/.." && pwd)
PYTHON="$ROOT/.venv/bin/python"
SOCKET=${SSC_DB_SOCKET:-/run/postgresql}

die() { printf 'restore-check: %s\n' "$*" >&2; exit 1; }

[ "$#" -eq 1 ] || die "usage: bash deploy/restore-check.sh <dump-path>"
DUMP=$1

if [ "$(id -u)" = 0 ]; then
  exec runuser -u postgres -- env SSC_DB_SOCKET="$SOCKET" bash "$0" "$DUMP"
fi
[ "$(id -un)" = postgres ] || die "run as postgres (or root)"
[ -x "$PYTHON" ] || die "virtual environment missing; run deploy/install.sh first"
[ -f "$DUMP" ] || die "dump file not found: $DUMP"
[[ "$DUMP" == *.dump ]] || die "expected a .dump file: $DUMP"

DIR=$(cd "$(dirname "$DUMP")" && pwd)
BASE=$(basename "$DUMP")
STEM=${BASE%.dump}
COUNTS="$DIR/${STEM}.counts"
SHA="$DIR/${STEM}.sha256"

[ -f "$COUNTS" ] || die "counts manifest not found: $COUNTS"
[ -f "$SHA" ] || die "checksum file not found: $SHA"

(cd "$DIR" && sha256sum -c --quiet "$SHA") || die "checksum mismatch for $BASE"

# Serialize scratch-DB lifecycle across concurrent manual and timer runs so cleanup never drops
# another active check's freshly created database.
if [ -n "${SSC_DB_RESTORE_LOCK:-}" ]; then
  LOCK_FILE="$SSC_DB_RESTORE_LOCK"
elif [ -d /var/backups/ssc-db/local ] && [ -w /var/backups/ssc-db/local ]; then
  LOCK_FILE=/var/backups/ssc-db/local/.restore-check.lock
else
  LOCK_FILE="$DIR/.restore-check.lock"
fi
exec 9>"$LOCK_FILE"
flock 9

CHECK_DB="ssc_restore_check_$$"
cleanup() {
  psql -X -q -h "$SOCKET" -d postgres \
    -c "drop database if exists ${CHECK_DB} with (force)" >/dev/null || true
}
trap cleanup EXIT

"$PYTHON" "$ROOT/deploy/backup_lib.py" cleanup-stale-check-dbs --socket "$SOCKET"
createdb --host="$SOCKET" --encoding=UTF8 --locale=C.UTF-8 --template=template0 "$CHECK_DB"
pg_restore --host="$SOCKET" --exit-on-error --single-transaction --dbname="$CHECK_DB" "$DIR/$BASE"

set +e
"$PYTHON" "$ROOT/deploy/backup_lib.py" verify-restored \
  --database "$CHECK_DB" \
  --socket "$SOCKET" \
  --manifest "$COUNTS"
ver_rc=$?
set -e
if [ "$ver_rc" -ne 0 ]; then
  exit "$ver_rc"
fi

printf 'ok: restore-check %s\n' "$BASE"
