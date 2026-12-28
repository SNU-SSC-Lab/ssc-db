#!/usr/bin/env bash
# Manage members directly on the DB machine over local Unix socket peer authentication.
# Personal info (emails, display names) is read from stdin only during `import` so it never
# appears in process arguments (`ps`).
#
#   sudo bash /opt/ssc-db/deploy/members.sh list [--full]
#   sudo bash /opt/ssc-db/deploy/members.sh import [--plan] < roster.tsv
#   sudo bash /opt/ssc-db/deploy/members.sh set <Slack_ID> [--account sscNN|none] [--role member|operator] [--active yes|no]
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
PYTHON="$ROOT/.venv/bin/python"
SOCKET=${SSC_DB_SOCKET:-/run/postgresql}
DATABASE=${SSC_DB_NAME:-ssc}

die() { printf 'members: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run as root"
[ -x "$PYTHON" ] || die "run deploy/install.sh first ($PYTHON missing)"
[ "$#" -ge 1 ] || die "usage: members.sh <list|import|set> ..."

invoker=${SUDO_USER:-$(id -un)}
actor="cli:${invoker}"

subcmd=$1
shift

case "$subcmd" in
  list)
    exec runuser -u postgres -- "$PYTHON" "$ROOT/deploy/members_lib.py" \
      list --socket "$SOCKET" --database "$DATABASE" "$@"
    ;;
  import)
    exec runuser -u postgres -- "$PYTHON" "$ROOT/deploy/members_lib.py" \
      import --socket "$SOCKET" --database "$DATABASE" --actor "$actor" "$@"
    ;;
  set)
    exec runuser -u postgres -- "$PYTHON" "$ROOT/deploy/members_lib.py" \
      set --socket "$SOCKET" --database "$DATABASE" --actor "$actor" "$@"
    ;;
  *)
    die "unknown subcommand: $subcmd (expected list, import, or set)"
    ;;
esac
