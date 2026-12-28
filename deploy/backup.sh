#!/usr/bin/env bash
# Bring the files of the records up to date and compare them (files.py). Then take one consistent PostgreSQL
# custom-format dump of database ssc, verify it by restoring into a scratch database, and prune old dumps only
# after the check passes.
#   sudo -u postgres bash /opt/ssc-db/deploy/backup.sh
set -euo pipefail
umask 077

ROOT=$(cd "$(dirname "$0")/.." && pwd)
PYTHON="$ROOT/.venv/bin/python"
DATABASE=${SSC_DB_NAME:-ssc}
SOCKET=${SSC_DB_SOCKET:-/run/postgresql}
LOCAL_DIR=${SSC_DB_BACKUP_LOCAL_DIR:-/var/backups/ssc-db/local}
EXPORT_DIR=${SSC_DB_BACKUP_EXPORT_DIR:-/var/backups/ssc-db/export}
RECIPIENT_CERT=${SSC_DB_BACKUP_RECIPIENT_CERT:-/etc/ssc-db/backup-recipient.crt}
KEEP=${SSC_DB_BACKUP_KEEP:-14}
PRIV_EXIT=20

die() { printf 'backup: %s\n' "$*" >&2; exit 1; }

if [ "$(id -u)" = 0 ]; then
  exec runuser -u postgres -- env \
    SSC_DB_NAME="$DATABASE" \
    SSC_DB_SOCKET="$SOCKET" \
    SSC_DB_BACKUP_LOCAL_DIR="$LOCAL_DIR" \
    SSC_DB_BACKUP_EXPORT_DIR="$EXPORT_DIR" \
    SSC_DB_BACKUP_RECIPIENT_CERT="$RECIPIENT_CERT" \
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
exp_tmp_cms=""
exp_tmp_sha=""
cleanup() {
  rm -rf "$stage"
  if [ -n "$exp_tmp_cms" ]; then rm -f "$exp_tmp_cms"; fi
  if [ -n "$exp_tmp_sha" ]; then rm -f "$exp_tmp_sha"; fi
}
trap cleanup EXIT

export_encrypted_copy() {
  # Without a recipient certificate, leave export/ empty (never place plaintext in export/).
  if [ ! -e "$RECIPIENT_CERT" ]; then
    printf 'backup: no recipient cert at %s; skipping encrypted export\n' "$RECIPIENT_CERT"
    return 0
  fi
  if [ ! -r "$RECIPIENT_CERT" ] || [ ! -s "$RECIPIENT_CERT" ]; then
    printf 'backup: backup recipient certificate unreadable or empty: %s\n' "$RECIPIENT_CERT" >&2
    return 1
  fi
  if ! openssl x509 -in "$RECIPIENT_CERT" -noout >/dev/null 2>&1; then
    printf 'backup: invalid backup recipient certificate: %s\n' "$RECIPIENT_CERT" >&2
    return 1
  fi
  if [ ! -d "$EXPORT_DIR" ]; then
    printf 'backup: export directory missing: %s\n' "$EXPORT_DIR" >&2
    return 1
  fi

  # Create temporary files directly inside EXPORT_DIR so setgid (2750) sets group ssc-backup.
  exp_tmp_cms="$EXPORT_DIR/.${stem}.dump.cms.$$.tmp"
  exp_tmp_sha="$EXPORT_DIR/.${stem}.dump.cms.sha256.$$.tmp"

  openssl cms -encrypt -binary -aes-256-gcm -outform DER \
    -in "$LOCAL_DIR/${stem}.dump" \
    -out "$exp_tmp_cms" \
    "$RECIPIENT_CERT" || return 1
  chmod 0640 "$exp_tmp_cms" || return 1

  exp_digest=$(sha256sum "$exp_tmp_cms" | awk '{print $1}') || return 1
  [[ "$exp_digest" =~ ^[0-9a-fA-F]{64}$ ]] || return 1
  printf '%s  %s.dump.cms\n' "$exp_digest" "$stem" > "$exp_tmp_sha" || return 1
  chmod 0640 "$exp_tmp_sha" || return 1

  mv "$exp_tmp_cms" "$EXPORT_DIR/${stem}.dump.cms" || return 1
  exp_tmp_cms=""
  mv "$exp_tmp_sha" "$EXPORT_DIR/${stem}.dump.cms.sha256" || return 1
  exp_tmp_sha=""
}

# The files come first, so that every file that the dump knows is on the disk and among the ciphertexts. A dump is
# worth having without them too, so neither a failure nor a run that hangs stops it.
# The files belong to the live database. Another one would take away what it does not use.
files_rc=0
if [ "$DATABASE $SOCKET" != "ssc /run/postgresql" ]; then
  printf 'backup: %s is not the live database; leaving the files of the records alone\n' "$DATABASE"
elif [ "$EXPORT_DIR" != /var/backups/ssc-db/export ] && [ ! -d "$EXPORT_DIR/files" ]; then
  printf 'backup: no folder %s/files; leaving the files of the records alone\n' "$EXPORT_DIR"
else
  DATABASE_URL="postgresql:///$DATABASE?host=$SOCKET" SSC_DB_BACKUP_EXPORT_DIR="$EXPORT_DIR" \
    SSC_DB_BACKUP_RECIPIENT_CERT="$RECIPIENT_CERT" timeout --kill-after=10s 20m \
    "$PYTHON" "$ROOT/deploy/files.py" run --compare || files_rc=$?
fi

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
  if ! export_encrypted_copy; then
    printf 'backup: encrypted export also failed for %s (preserving exit code %s)\n' "$stem" "$PRIV_EXIT" >&2
  fi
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
export_encrypted_copy || exit 1
if [ -e "$RECIPIENT_CERT" ] && [ -d "$EXPORT_DIR" ]; then
  "$PYTHON" "$ROOT/deploy/backup_lib.py" prune-export --dir "$EXPORT_DIR" --keep "$KEEP" --protect "$stem"
fi
[ "$files_rc" -eq 0 ] || die "the dump $LOCAL_DIR/${stem}.dump is good, but files.py failed (rc=$files_rc)"
printf 'ok: backup %s\n' "$LOCAL_DIR/${stem}.dump"
