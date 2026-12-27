#!/usr/bin/env bash
# Take one consistent PostgreSQL custom-format dump of database ssc, verify it by restoring into a
# scratch database, and prune old dumps only after the check passes.
#   sudo -u postgres bash /opt/ssc-db/deploy/backup.sh
set -euo pipefail
umask 077

ROOT=$(cd "$(dirname "$0")/.." && pwd)
PYTHON="$ROOT/.venv/bin/python"
DATABASE=${SSC_DB_NAME:-ssc}
SOCKET=${SSC_DB_SOCKET:-/run/postgresql}
LOCAL_DIR=${SSC_DB_BACKUP_LOCAL_DIR:-/var/backups/ssc-db/local}
KEEP=${SSC_DB_BACKUP_KEEP:-14}
PRIV_EXIT=20

die() { printf 'backup: %s\n' "$*" >&2; exit 1; }

if [ "$(id -u)" = 0 ]; then
  exec runuser -u postgres -- env \
    SSC_DB_NAME="$DATABASE" \
    SSC_DB_SOCKET="$SOCKET" \
    SSC_DB_BACKUP_LOCAL_DIR="$LOCAL_DIR" \
    SSC_DB_BACKUP_KEEP="$KEEP" \
    bash "$0" "$@"
fi
[ "$(id -un)" = postgres ] || die "run as postgres (or root)"
[ -x "$PYTHON" ] || die "virtual environment missing; run deploy/install.sh first"
[ -d "$LOCAL_DIR" ] || die "backup directory missing: $LOCAL_DIR"
[[ "$KEEP" =~ ^[1-9][0-9]*$ ]] || die "invalid SSC_DB_BACKUP_KEEP: $KEEP"

ts=$(date -u +%Y%m%dT%H%M%SZ)
while [ -e "$LOCAL_DIR/ssc-db-${ts}.dump" ]; do
  sleep 1
  ts=$(date -u +%Y%m%dT%H%M%SZ)
done
stem="ssc-db-${ts}"

# Dump and verify inside a hidden staging directory so a killed run never leaves an unchecked dump
# under a final filename in LOCAL_DIR.
stage="$LOCAL_DIR/.staging-${stem}.$$"
mkdir -m 0700 "$stage"
cleanup() {
  rm -rf "$stage"
}
trap cleanup EXIT

stage_dump="$stage/${stem}.dump"
stage_counts="$stage/${stem}.counts"
stage_sha="$stage/${stem}.sha256"

"$PYTHON" "$ROOT/deploy/backup_lib.py" snapshot-dump \
  --database "$DATABASE" \
  --socket "$SOCKET" \
  --dump "$stage_dump" \
  --manifest "$stage_counts"

digest=$(sha256sum "$stage_dump" | awk '{print $1}')
printf '%s  %s.dump\n' "$digest" "$stem" > "$stage_sha"

set +e
SSC_DB_SOCKET="$SOCKET" bash "$ROOT/deploy/restore-check.sh" "$stage_dump"
check_rc=$?
set -e

if [ "$check_rc" -eq "$PRIV_EXIT" ]; then
  mv "$stage_dump" "$LOCAL_DIR/${stem}.dump"
  mv "$stage_counts" "$LOCAL_DIR/${stem}.counts"
  mv "$stage_sha" "$LOCAL_DIR/${stem}.sha256"
  printf 'backup: privilege invariant check failed for %s; dump preserved in %s and prior dumps untouched\n' \
    "$stem" "$LOCAL_DIR" >&2
  exit "$PRIV_EXIT"
elif [ "$check_rc" -ne 0 ]; then
  mkdir -p "$LOCAL_DIR/failed"
  chmod 0700 "$LOCAL_DIR/failed"
  mv -f "$stage_dump" "$stage_counts" "$stage_sha" "$LOCAL_DIR/failed/"
  die "restore-check failed (rc=${check_rc}) for ${stem}; quarantined to ${LOCAL_DIR}/failed and previous backups untouched"
fi

mv "$stage_dump" "$LOCAL_DIR/${stem}.dump"
mv "$stage_counts" "$LOCAL_DIR/${stem}.counts"
mv "$stage_sha" "$LOCAL_DIR/${stem}.sha256"

"$PYTHON" "$ROOT/deploy/backup_lib.py" prune --dir "$LOCAL_DIR" --keep "$KEEP" --protect "$stem"
printf 'ok: backup %s\n' "$LOCAL_DIR/${stem}.dump"
