#!/usr/bin/env bash
# Send one commit of this repository to the DB machine and run the installer there.
#   bash deploy/push.sh <ssh host> [commit]
# The commit defaults to HEAD. The machine needs no git: the files travel as an archive over SSH.
# The login on <ssh host> must have sudo without a password.
set -euo pipefail
cd "$(dirname "$0")/.."

[ "$#" -ge 1 ] || { echo "usage: bash deploy/push.sh <ssh host> [commit]" >&2; exit 2; }
HOST=$1
COMMIT=$(git rev-parse --verify "${2:-HEAD}^{commit}")
TARGET=/opt/ssc-db

# Everything but the virtual environment is replaced, so a file that a later commit removed does
# not stay behind. The archive carries the bytes Git stores, whatever this computer's line endings.
git -c core.autocrlf=false archive --format=tar "$COMMIT" | ssh "$HOST" "sudo sh -c '
  mkdir -p $TARGET &&
  find $TARGET -mindepth 1 -maxdepth 1 ! -name .venv -exec rm -rf {} + &&
  tar -x --no-same-owner -C $TARGET &&
  echo $COMMIT > $TARGET/DEPLOYED_COMMIT'"
ssh "$HOST" "sudo bash $TARGET/deploy/install.sh"
