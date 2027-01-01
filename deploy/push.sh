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
git cat-file -e "$COMMIT:deploy/install.sh" 2>/dev/null ||
  { echo "push: commit ${COMMIT:0:7} has no deploy/install.sh" >&2; exit 2; }

# The new tree is unpacked beside the old one and takes its place only when all of it has arrived.
# A gzip stream ends with a checksum, so tar fails on a transfer that was cut short. The whole tree
# is replaced, so a file that a later commit removed does not stay behind. Only the virtual
# environment moves over. The archive carries the bytes Git stores, whatever this computer's line
# endings.
# Before that the new tree looks at the database, and nothing changes if it does not know a migration that is applied
# there. The timer runs the files.py of the tree, and an older one deletes the files that it does not know a use for.
git -c core.autocrlf=false archive --format=tar.gz "$COMMIT" | ssh "$HOST" "sudo sh -c '
  set -e
  rm -rf $TARGET.new
  mkdir -p $TARGET.new
  tar -xz --no-same-owner -C $TARGET.new
  if [ -d $TARGET/.venv ]; then
    cd $TARGET.new
    runuser -u postgres -- env \"DATABASE_URL=postgresql:///ssc?host=/run/postgresql\" \
      $TARGET/.venv/bin/python -m ssc_db.migrate --plan >/dev/null ||
      { rm -rf $TARGET.new; echo \"push: this commit does not fit the database, so nothing was changed\" >&2; exit 1; }
    cd /
  fi
  if [ -d $TARGET/.venv ]; then mv $TARGET/.venv $TARGET.new/.venv; fi
  rm -rf $TARGET
  mv $TARGET.new $TARGET'"
# The commit is written down only after the installer and its checks have passed.
ssh "$HOST" "sudo sh -c 'bash $TARGET/deploy/install.sh && echo $COMMIT > $TARGET/DEPLOYED_COMMIT'"
