#!/usr/bin/env bash
# Register and promote an initial operator in a fresh database over local Unix socket peer auth.
# Idempotent: re-running for an already-promoted operator makes no duplicate member_events.
#   sudo bash /opt/ssc-db/deploy/bootstrap-operator.sh <slack_user_id> <email> <display_name> [--linux-account sscNN]
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
PYTHON="$ROOT/.venv/bin/python"

die() { printf 'bootstrap-operator: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run as root"
[ -x "$PYTHON" ] || die "run deploy/install.sh first ($PYTHON missing)"
[ "$#" -ge 3 ] || die "usage: bootstrap-operator.sh <slack_user_id> <email> <display_name> [--linux-account sscNN]"

SLACK_ID=$1
EMAIL=$2
DISPLAY_NAME=$3
shift 3

LINUX_ACCOUNT=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --linux-account) [ "$#" -ge 2 ] || die "missing value for $1"; LINUX_ACCOUNT=$2; shift 2 ;;
    *) die "unknown argument: $1" ;;
  esac
done

args=(
  "$ROOT/deploy/entrance_lib.py" bootstrap-operator
  --socket /run/postgresql --database ssc
  --slack-user-id "$SLACK_ID"
  --email "$EMAIL"
  --display-name "$DISPLAY_NAME"
)
[ -z "$LINUX_ACCOUNT" ] || args+=(--linux-account "$LINUX_ACCOUNT")

runuser -u postgres -- "$PYTHON" "${args[@]}"
