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

tmp_dump="$LOCAL_DIR/.${stem}.dump.$$.tmp"
tmp_counts="$LOCAL_DIR/.${stem}.counts.$$.tmp"
tmp_sha="$LOCAL_DIR/.${stem}.sha256.$$.tmp"

cleanup() {
  rm -f "$tmp_dump" "$tmp_counts" "$tmp_sha"
}
trap cleanup EXIT

"$PYTHON" "$ROOT/deploy/backup_lib.py" snapshot-dump \
  --database "$DATABASE" \
  --socket "$SOCKET" \
  --dump "$tmp_dump" \
  --manifest "$tmp_counts"

digest=$(sha256sum "$tmp_dump" | awk '{print $1}')
printf '%s  %s.dump\n' "$digest" "$stem" > "$tmp_sha"

mv "$tmp_dump" "$LOCAL_DIR/${stem}.dump"
mv "$tmp_counts" "$LOCAL_DIR/${stem}.counts"
mv "$tmp_sha" "$LOCAL_DIR/${stem}.sha256"

set +e
SSC_DB_SOCKET="$SOCKET" bash "$ROOT/deploy/restore-check.sh" "$LOCAL_DIR/${stem}.dump"
check_rc=$?
set -e

if [ "$check_rc" -eq 2 ]; then
  printf 'backup: privilege invariant check failed for %s; dump preserved in %s and prior dumps untouched\n' \
    "$stem" "$LOCAL_DIR" >&2
  exit 2
elif [ "$check_rc" -ne 0 ]; then
  mkdir -p "$LOCAL_DIR/failed"
  chmod 0700 "$LOCAL_DIR/failed"
  mv -f "$LOCAL_DIR/${stem}.dump" "$LOCAL_DIR/${stem}.counts" "$LOCAL_DIR/${stem}.sha256" "$LOCAL_DIR/failed/"
  die "restore-check content failed for ${stem}; quarantined to ${LOCAL_DIR}/failed and previous backups untouched"
fi

"$PYTHON" "$ROOT/deploy/backup_lib.py" prune --dir "$LOCAL_DIR" --keep "$KEEP" --protect "$stem"
printf 'ok: backup %s\n' "$LOCAL_DIR/${stem}.dump"
