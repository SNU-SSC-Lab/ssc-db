#!/usr/bin/env bash
# Restore a PostgreSQL custom-format dump into a staging database, verify migrations, counts, and
# security invariants, truncate ssc.sessions and run after-restoration.sql on staging, then atomically swap it into
# place while preserving the previous database as ssc_old_<ts>.
# Run deploy/install.sh first on a fresh machine (this script does not define database roles).
#   sudo bash /opt/ssc-db/deploy/restore.sh /var/backups/ssc-db/local/ssc-db-YYYYMMDDTHHMMSSZ.dump --replace
# Before the swap files.py writes down what owners withdrew from the live database. --live-is-broken goes on without it.
#   ssh <host> "sudo bash /opt/ssc-db/deploy/restore.sh - --sha256 <64-hex> --replace" < plain.dump
set -euo pipefail
umask 077

ROOT=$(cd "$(dirname "$0")/.." && pwd)
PYTHON="$ROOT/.venv/bin/python"
DATABASE=ssc
SOCKET=${SSC_DB_SOCKET:-/run/postgresql}
PORT=${SSC_DB_PORT:-5432}

die() { printf 'restore: %s\n' "$*" >&2; exit 1; }
as_postgres() { runuser -u postgres -- "$@"; }
pg_sql() { as_postgres psql -X -q -v ON_ERROR_STOP=1 -h "$SOCKET" -p "$PORT" -d "$1" -c "$2" </dev/null; }
pg_query() { as_postgres psql -X -q -At -h "$SOCKET" -p "$PORT" -d postgres -c "$1" </dev/null 2>/dev/null || true; }

USAGE="usage: sudo bash deploy/restore.sh <dump-path|-> [--sha256 <64-hex>] [--replace] [--live-is-broken]"
DUMP=""
REPLACE=0
LIVE_IS_BROKEN=0
EXPECTED_SHA=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --replace) REPLACE=1 ;;
    --live-is-broken) LIVE_IS_BROKEN=1 ;;
    --sha256)
      [ "$#" -ge 2 ] || die "--sha256 requires a 64-character hex digest ($USAGE)"
      EXPECTED_SHA=$2
      shift
      ;;
    --sha256=*)
      EXPECTED_SHA=${1#--sha256=}
      ;;
    -h|--help)
      printf '%s\n' "$USAGE"
      exit 0
      ;;
    -)
      [ -z "$DUMP" ] || die "unexpected extra argument: $1"
      DUMP="-"
      ;;
    -*)
      die "unknown option: $1 ($USAGE)"
      ;;
    *)
      [ -z "$DUMP" ] || die "unexpected extra argument: $1"
      DUMP=$1
      ;;
  esac
  shift
done

[ -n "$DUMP" ] || die "$USAGE"
[ "$(id -u)" = 0 ] || die "run as root"
[[ "$PORT" =~ ^[1-9][0-9]*$ ]] || die "invalid SSC_DB_PORT: $PORT"
[ -x "$PYTHON" ] || die "virtual environment missing; run deploy/install.sh first"

if [ -n "$EXPECTED_SHA" ]; then
  [[ "$EXPECTED_SHA" =~ ^[0-9a-fA-F]{64}$ ]] || die "invalid --sha256 digest (expected 64 hex chars)"
fi
# Require --sha256 before reading a single byte of stdin so a tampered or truncated decryption
# stream (e.g. OpenSSL < 3.5.7 outputting plaintext before GCM tag failure) can never reach pg_restore.
if [ "$DUMP" = "-" ] && [ -z "$EXPECTED_SHA" ]; then
  die "stdin restore ('-') requires --sha256 <64-hex-digest> computed after decryption succeeds"
fi

# Only manage the host's live PostgREST service and deploy/install.sh when targeting the default
# cluster (/run/postgresql:5432). Non-default socket/port runs stay isolated from the live service.
LIVE_SERVICE=0
if [ "$SOCKET" = "/run/postgresql" ] && [ "$PORT" = "5432" ]; then
  LIVE_SERVICE=1
fi

DIR=""
BASE="stdin"
SHA=""
COUNTS=""
DUMP_FILE=""
if [ "$DUMP" != "-" ]; then
  [ -f "$DUMP" ] || die "dump file not found: $DUMP"
  [ -s "$DUMP" ] || die "dump file is empty: $DUMP"
  DUMP=$(realpath "$DUMP")
  DUMP_FILE="$DUMP"
  DIR=$(dirname "$DUMP")
  BASE=$(basename "$DUMP")
  if [[ "$BASE" == *.dump ]]; then
    STEM=${BASE%.dump}
    [ -f "$DIR/${STEM}.sha256" ] && SHA="$DIR/${STEM}.sha256"
    [ -f "$DIR/${STEM}.counts" ] && COUNTS="$DIR/${STEM}.counts"
  fi
fi

# Run from ROOT so runuser -u postgres starts in a readable directory even if the caller is in /root.
cd "$ROOT"

# Keep the root-owned lock file and any stdin buffer under /run/ssc-db (0700 root:root tmpfs).
install -d -m 0700 -o root -g root /run/ssc-db </dev/null
LOCK_FILE=/run/ssc-db/restore.lock
exec 9>"$LOCK_FILE"
flock -n 9 || die "another restore.sh run is already in progress"

# 1. Roles must already exist (defined in migrations/0001_members.sql and deploy/install.sh).
as_postgres "$PYTHON" "$ROOT/deploy/backup_lib.py" check-roles --socket "$SOCKET" --port "$PORT" </dev/null

# 2. Refuse to replace an existing database unless --replace was explicitly passed.
target_exists=$(pg_query "select 1 from pg_database where datname = '${DATABASE}'")
if [ "$target_exists" = 1 ] && [ "$REPLACE" != 1 ]; then
  die "database ${DATABASE} already exists; pass --replace to replace it after staging verification"
fi

# Use lowercase UTC stamp so PostgreSQL identifiers match with or without double quotes.
ts=$(date -u +%Y%m%dt%H%M%Sz)
STAGE_DB="${DATABASE}_restore_${ts}_$$"
OLD_DB="${DATABASE}_old_${ts}"
if [ "$(pg_query "select 1 from pg_database where datname = '${OLD_DB}'")" = 1 ]; then
  OLD_DB="${DATABASE}_old_${ts}_$$"
fi

list_old_dbs() {
  pg_query "select datname from pg_database where datname like '${DATABASE}_old_%' order by datname"
}

stdin_tmp=""
postgrest_was_active=0
stop_attempted=0
target_existed_before_swap=$target_exists
swap_done=0

cleanup() {
  local exit_rc=$?
  trap - EXIT TERM INT

  if [ -n "$stdin_tmp" ]; then
    rm -f "$stdin_tmp"
  fi

  # Inspect actual PostgreSQL state rather than trusting shell progress flags.
  local has_target has_old has_stage target_conn old_conn did_swap
  has_target=$(pg_query "select 1 from pg_database where datname = '${DATABASE}'")
  has_old=$(pg_query "select 1 from pg_database where datname = '${OLD_DB}'")
  has_stage=$(pg_query "select 1 from pg_database where datname = '${STAGE_DB}'")

  if [ "$has_target" != 1 ] && [ "$has_old" = 1 ]; then
    as_postgres psql -X -q -h "$SOCKET" -p "$PORT" -d postgres \
      -c "alter database \"${OLD_DB}\" rename to \"${DATABASE}\"" </dev/null >/dev/null 2>&1 || true
    has_target=$(pg_query "select 1 from pg_database where datname = '${DATABASE}'")
    has_old=$(pg_query "select 1 from pg_database where datname = '${OLD_DB}'")
  fi

  if [ "$has_target" = 1 ]; then
    target_conn=$(pg_query "select datallowconn from pg_database where datname = '${DATABASE}'")
    if [ "$target_conn" = "f" ]; then
      as_postgres psql -X -q -h "$SOCKET" -p "$PORT" -d postgres \
        -c "alter database \"${DATABASE}\" with allow_connections true" </dev/null >/dev/null 2>&1 || true
    fi
  fi

  if [ "$has_old" = 1 ]; then
    old_conn=$(pg_query "select datallowconn from pg_database where datname = '${OLD_DB}'")
    if [ "$old_conn" = "f" ]; then
      as_postgres psql -X -q -h "$SOCKET" -p "$PORT" -d postgres \
        -c "alter database \"${OLD_DB}\" with allow_connections true" </dev/null >/dev/null 2>&1 || true
    fi
  fi

  did_swap=$swap_done
  if [ "$target_existed_before_swap" = 1 ] && [ "$has_target" = 1 ] && [ "$has_old" = 1 ] && [ "$has_stage" != 1 ]; then
    did_swap=1
  elif [ "$target_existed_before_swap" != 1 ] && [ "$has_target" = 1 ] && [ "$has_stage" != 1 ]; then
    did_swap=1
  fi

  if [ "$has_stage" = 1 ]; then
    as_postgres psql -X -q -h "$SOCKET" -p "$PORT" -d postgres \
      -c "drop database if exists \"${STAGE_DB}\" with (force)" </dev/null >/dev/null 2>&1 || true
  fi

  # If the restore aborted BEFORE swapping and we attempted to stop PostgREST, bring it back up.
  if [ "$exit_rc" -ne 0 ] && [ "$did_swap" = 0 ] && [ "$stop_attempted" = 1 ] && [ "$postgrest_was_active" = 1 ]; then
    systemctl start ssc-postgrest.service </dev/null >/dev/null 2>&1 || true
  fi

  # Report clear end state on every non-zero exit (including post-swap install.sh failures).
  if [ "$exit_rc" -ne 0 ]; then
    local pg_state svc_state old_list
    has_target=$(pg_query "select 1 from pg_database where datname = '${DATABASE}'")
    if [ "$has_target" = 1 ]; then
      pg_state="present (allow_connections=$(pg_query "select datallowconn from pg_database where datname = '${DATABASE}'"))"
    else
      pg_state="MISSING"
    fi
    if [ "$LIVE_SERVICE" = 1 ]; then
      svc_state=$(systemctl is-active ssc-postgrest.service </dev/null 2>/dev/null || true)
    else
      svc_state="untouched (non-default socket/port)"
    fi
    old_list=$(list_old_dbs | tr '\n' ' ' | sed 's/ $//')
    printf 'restore: aborted (rc=%s, swapped=%s); database %s is %s; ssc-postgrest is %s; preserved old DBs: %s\n' \
      "$exit_rc" "$did_swap" "$DATABASE" "$pg_state" "$svc_state" "${old_list:-none}" >&2
  fi
}
trap cleanup EXIT
trap 'exit 143' TERM
trap 'exit 130' INT

# 3. Buffer stdin to a 0600 tmpfs file under /run/ssc-db/ and verify SHA-256 before restoring.
if [ "$DUMP" = "-" ]; then
  stdin_tmp=$(mktemp /run/ssc-db/stdin-restore.XXXXXX)
  chmod 0600 "$stdin_tmp"
  cat > "$stdin_tmp"
  [ -s "$stdin_tmp" ] || die "stdin dump is empty"
  DUMP_FILE="$stdin_tmp"
fi

if [ -n "$EXPECTED_SHA" ]; then
  actual_sha=$(sha256sum "$DUMP_FILE" | awk '{print $1}')
  [ "${actual_sha,,}" = "${EXPECTED_SHA,,}" ] || die "checksum mismatch for $BASE"
  printf 'restore: %s SHA-256 verified (%s)\n' "$BASE" "$actual_sha"
fi
if [ -n "$SHA" ]; then
  expected_file_sha=$(awk 'NR == 1 {print $1}' "$SHA")
  [[ "$expected_file_sha" =~ ^[0-9a-fA-F]{64}$ ]] || die "invalid SHA-256 format in $SHA"
  actual_sha=$(sha256sum "$DUMP_FILE" | awk '{print $1}')
  [ "${actual_sha,,}" = "${expected_file_sha,,}" ] || die "checksum mismatch for $BASE"
elif [ -z "$EXPECTED_SHA" ]; then
  printf 'note: no sibling .sha256 file for %s; skipping checksum verification\n' "$BASE"
fi
if [ -z "$COUNTS" ]; then
  printf 'note: no sibling .counts file for %s; skipping manifest row-count verification\n' "$BASE"
fi

# 4. Restore into a fresh staging DB without touching the live database or PostgREST.
as_postgres createdb --host="$SOCKET" --port="$PORT" --encoding=UTF8 --locale=C.UTF-8 --template=template0 "$STAGE_DB" </dev/null

as_postgres pg_restore --host="$SOCKET" --port="$PORT" --exit-on-error --single-transaction \
  --dbname="$STAGE_DB" < "$DUMP_FILE"

# 5. Verify migration compatibility + optional .counts, apply pending migrations and all of functions/ on
#    staging, verify all security invariants, and truncate ssc.sessions BEFORE touching the live database.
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
    --migrations-dir "$ROOT/migrations" </dev/null
fi

as_postgres env PYTHONPATH="$ROOT" DATABASE_URL="postgresql:///${STAGE_DB}?host=${SOCKET}&port=${PORT}" \
  "$PYTHON" -m ssc_db.migrate </dev/null

as_postgres "$PYTHON" "$ROOT/deploy/backup_lib.py" verify-privileges \
  --database "$STAGE_DB" \
  --socket "$SOCKET" \
  --port "$PORT" </dev/null

# Invalidate pre-restore sessions (up to 30d TTL) on staging BEFORE the swap so restored ssc can
# never be served with old sessions even if interrupted right after the rename.
pg_sql "$STAGE_DB" "truncate table ssc.sessions"

# What owners withdrew since the last run of files.py is in the live database only, and the swap would forget it. Unused
# files stay, because the dump may use them.
write_down_withdrawals() {
  local files_rc=0
  as_postgres env DATABASE_URL="postgresql:///${DATABASE}?host=${SOCKET}" timeout --kill-after=10s 20m \
    "$PYTHON" "$ROOT/deploy/files.py" run --only-withdrawn </dev/null || files_rc=$?
  [ "$files_rc" -ne 0 ] || return 0
  [ "$LIVE_IS_BROKEN" = 1 ] || die "files.py failed (rc=$files_rc), so what owners withdrew since its last run may be forgotten; repair it, or pass --live-is-broken if the live database is beyond repair"
  printf 'restore: WARNING: files.py failed (rc=%s). Files that owners withdrew since its last run may come back; withdraw them again on the site.\n' \
    "$files_rc" >&2
}
# The bot has read further than the dump, and the machines have reported since. Last of all before the swap: what comes
# before it may wait for minutes, and machines that are silent for so long are a fault.
go_on_from_now() {
  as_postgres psql -X -q -v ON_ERROR_STOP=1 -h "$SOCKET" -p "$PORT" -d "$STAGE_DB" \
    -f "$ROOT/deploy/after-restoration.sql" </dev/null >/dev/null
}
target_exists=$(pg_query "select 1 from pg_database where datname = '${DATABASE}'")
# Once while the site still answers: files.py may have to wait for a run that takes minutes.
[ "$LIVE_SERVICE$target_exists$LIVE_IS_BROKEN" != 110 ] || write_down_withdrawals

# 6. Staging DB is fully verified and session-free. Stop PostgREST (live cluster only) and swap
#    both databases atomically in a single transaction so partial rename cannot leave ssc missing.
if [ "$LIVE_SERVICE" = 1 ] && systemctl is-active -q ssc-postgrest.service </dev/null 2>/dev/null; then
  postgrest_was_active=1
  stop_attempted=1
  systemctl stop ssc-postgrest.service </dev/null
fi

target_exists=$(pg_query "select 1 from pg_database where datname = '${DATABASE}'")
if [ "$target_exists" = 1 ]; then
  [ "$REPLACE" = 1 ] || die "database ${DATABASE} appeared during restore; re-run with --replace"
  [ "$LIVE_SERVICE" = 0 ] || write_down_withdrawals # again: PostgREST has stopped, so nobody withdraws more
  go_on_from_now
  pg_sql postgres "alter database \"${DATABASE}\" with allow_connections false"
  pg_sql postgres "select pg_terminate_backend(pid, 5000) from pg_stat_activity where datname = '${DATABASE}' and pid <> pg_backend_pid()"
  as_postgres psql -X -q -v ON_ERROR_STOP=1 -h "$SOCKET" -p "$PORT" -d postgres <<SQL
begin;
alter database "${DATABASE}" rename to "${OLD_DB}";
alter database "${STAGE_DB}" rename to "${DATABASE}";
commit;
SQL
  swap_done=1
  pg_sql postgres "alter database \"${OLD_DB}\" with allow_connections true"
  printf 'restore: swapped %s -> %s and %s -> %s\n' "$DATABASE" "$OLD_DB" "$STAGE_DB" "$DATABASE"
else
  go_on_from_now
  pg_sql postgres "alter database \"${STAGE_DB}\" rename to \"${DATABASE}\""
  swap_done=1
  printf 'restore: installed %s as %s\n' "$STAGE_DB" "$DATABASE"
fi

# 7. Finish with deploy/install.sh on the default cluster to confirm migrations, roles, PostgREST, and verify.py.
if [ "$LIVE_SERVICE" = 1 ]; then
  bash "$ROOT/deploy/install.sh" </dev/null
else
  printf 'note: non-default socket/port (%s:%s); skipping ssc-postgrest and deploy/install.sh\n' "$SOCKET" "$PORT"
fi

old_dbs=$(list_old_dbs | tr '\n' ' ' | sed 's/ $//')
if [ -n "$old_dbs" ]; then
  printf 'note: preserved previous database(s): %s (inspect and drop manually once verified)\n' "$old_dbs"
fi
printf 'note: ssc.sessions was truncated before swap; re-apply any member deactivations or role changes made after the dump.\n'
printf 'note: the files on the disk are still those of before; run deploy/files.py restore (deploy/README.md).\n'
printf 'ok: restored %s from %s\n' "$DATABASE" "$DUMP"
