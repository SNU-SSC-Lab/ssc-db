#!/usr/bin/env bash
# Add a paper or set a picture of the site on the machine of the database, as root (SPEC-0007). The files may lie where
# only root reads them.
#
#   sudo bash /opt/ssc-db/deploy/papers.sh add <key> --owner <Slack_ID> --fields paper.json [--pdf a.pdf]
#       [--page a.webp] [--thumbnail b.webp] [--state draft|members|public] [--plan]
#   sudo bash /opt/ssc-db/deploy/papers.sh picture <name> <file.webp> --alt-ko <text> --alt-en <text> [--plan]
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
PYTHON="$ROOT/.venv/bin/python"

die() { printf 'papers: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" = 0 ] || die "run as root"
[ -x "$PYTHON" ] || die "run deploy/install.sh first ($PYTHON missing)"

"$PYTHON" "$ROOT/deploy/papers_lib.py" --become postgres --user "${SUDO_USER:-$(id -un)}" \
  --url "postgresql:///${SSC_DB_NAME:-ssc}?host=${SSC_DB_SOCKET:-/run/postgresql}" "$@"
for argument in "$@"; do
  [ "$argument" != --plan ] || exit 0
done
# A start during a run waits for that run only, and it may have looked at the database before the new files came.
systemctl start ssc-db-files.service || true
systemctl start ssc-db-files.service \
  || die "it is in the database, but the files are not on the disk yet: journalctl -u ssc-db-files.service"
