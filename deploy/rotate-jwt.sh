#!/usr/bin/env bash
# Zero-downtime HS256 JWKS key rotation for PostgREST (uses SIGUSR2, no PID restart).
#   sudo bash /opt/ssc-db/deploy/rotate-jwt.sh show-kids
#   sudo bash /opt/ssc-db/deploy/rotate-jwt.sh add [--kid k2] [--secret-file /path] [--out-key-file /path]
#   sudo bash /opt/ssc-db/deploy/rotate-jwt.sh prune --keep k2
#   sudo bash /opt/ssc-db/deploy/rotate-jwt.sh validate /path/to/candidate.jwks
set -euo pipefail
umask 077
ROOT=$(cd "$(dirname "$0")/.." && pwd)

JWKS_FILE=${SSC_DB_JWKS_FILE:-/etc/ssc-db/jwt.jwks}
UNIT=${SSC_DB_POSTGREST_UNIT:-ssc-postgrest.service}
LOCK_DIR=/run/ssc-db
LOCK_FILE=$LOCK_DIR/rotate-jwt.lock
PYTHON="$ROOT/.venv/bin/python"

die() { printf 'rotate-jwt: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run as root"
[ -x "$PYTHON" ] || die "run deploy/install.sh first ($PYTHON missing)"
[ "$#" -ge 1 ] || die "usage: rotate-jwt.sh <show-kids|add|prune|validate> [options]"

cmd=$1
shift

reload_and_verify() {
  if ! systemctl is-active -q "$UNIT"; then
    die "$UNIT is not active; start it before rotating keys"
  fi
  # SIGUSR2 reloads PGRST_JWT_SECRET (@/etc/ssc-db/jwt.jwks) without restarting the process.
  systemctl kill --signal=USR2 --kill-who=main "$UNIT"
  sleep 0.5
  "$PYTHON" "$ROOT/deploy/verify.py" --warn-stale-backup >/dev/null
}

case "$cmd" in
  show-kids)
    exec "$PYTHON" "$ROOT/deploy/jwt_lib.py" show-kids --jwks "$JWKS_FILE" "$@"
    ;;
  validate)
    [ "$#" -eq 1 ] || die "usage: rotate-jwt.sh validate <file>"
    exec "$PYTHON" "$ROOT/deploy/jwt_lib.py" validate "$1"
    ;;
  add)
    install -d -m 0700 -o root -g root "$LOCK_DIR"
    exec 9>"$LOCK_FILE"
    flock -n 9 || die "another rotate-jwt run is already in progress"
    kid=$("$PYTHON" "$ROOT/deploy/jwt_lib.py" add --jwks "$JWKS_FILE" "$@")
    reload_and_verify
    printf 'added kid=%s and reloaded %s via SIGUSR2 (secret stored in %s, never printed)\n' \
      "$kid" "$UNIT" "$JWKS_FILE"
    ;;
  prune)
    install -d -m 0700 -o root -g root "$LOCK_DIR"
    exec 9>"$LOCK_FILE"
    flock -n 9 || die "another rotate-jwt run is already in progress"
    kept=$("$PYTHON" "$ROOT/deploy/jwt_lib.py" prune --jwks "$JWKS_FILE" "$@")
    reload_and_verify
    printf 'pruned JWKS to keep kid=%s and reloaded %s via SIGUSR2\n' "$kept" "$UNIT"
    ;;
  *)
    die "unknown subcommand: $cmd (expected show-kids, add, prune, or validate)"
    ;;
esac
