#!/usr/bin/env bash
# Manage the members on the machine of the database, as root. The roster with its emails and names comes over stdin,
# so that no process argument (`ps`) shows them.
#
#   sudo bash /opt/ssc-db/deploy/members.sh list [--full]
#   sudo bash /opt/ssc-db/deploy/members.sh import [--plan] < roster.tsv
#   sudo bash /opt/ssc-db/deploy/members.sh set <Slack_ID> [--account sscNN|none] [--role member|owner|admin|superadmin] [--active yes|no] \
#     [--unlink-google]
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
PYTHON="$ROOT/.venv/bin/python"

die() { printf 'members: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run as root"
[ -x "$PYTHON" ] || die "run deploy/install.sh first ($PYTHON missing)"

exec runuser -u postgres -- "$PYTHON" "$ROOT/deploy/members_lib.py" \
  --url "postgresql:///${SSC_DB_NAME:-ssc}?host=${SSC_DB_SOCKET:-/run/postgresql}" --user "${SUDO_USER:-$(id -un)}" "$@"
