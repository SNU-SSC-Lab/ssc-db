#!/usr/bin/env bash
# Run the installer in a disposable Rocky Linux container that boots systemd, and check what it
# leaves behind. Needs Docker. The container is the nearest thing to the DB machine that a laptop
# or CI has, but SELinux is off inside it, so the real machine still needs its own run.
#   bash deploy/test.sh                                    # Rocky 10
#   bash deploy/test.sh rockylinux/rockylinux:9-ubi-init
# Set SSC_DB_TEST_PREFIX to override the default per-run container name.
set -euo pipefail
export MSYS_NO_PATHCONV=1
cd "$(dirname "$0")/.."

IMAGE=${1:-rockylinux/rockylinux:10-ubi-init}
rand_hex() { head -c 3 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
PREFIX=${SSC_DB_TEST_PREFIX:-ssc-db-deploy-test-$$-$(rand_hex)}
if [[ ! "$PREFIX" =~ ^[a-zA-Z0-9][a-zA-Z0-9_-]{0,55}$ ]]; then
  echo "invalid SSC_DB_TEST_PREFIX: ${PREFIX}" >&2
  exit 2
fi
BOX=$PREFIX
SRC=/opt/ssc-db
OPEN_PORT=8099

if docker container inspect "$BOX" >/dev/null 2>&1; then
  echo "a container named ${BOX} already exists; not touching it" >&2
  exit 3
fi
shim=$(mktemp -d)
box_created=0
cleanup() {
  if [ "$box_created" = 1 ]; then
    docker rm -f -v "$BOX" >/dev/null 2>&1 || true
  fi
  rm -rf "$shim"
}
trap cleanup EXIT

step() { printf '\n== %s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }
in_box() { docker exec "$BOX" "$@"; }
wait_for() { # wait_for <seconds> <command...>
  local tries=$1; shift
  for _ in $(seq 1 "$tries"); do "$@" >/dev/null 2>&1 && return 0; sleep 1; done
  echo "timed out waiting for: $*" >&2
  return 1
}
booted() { case "$(in_box systemctl is-system-running)" in running|degraded) return 0 ;; esac; return 1; }
verify() { in_box "$SRC/.venv/bin/python" "$SRC/deploy/verify.py"; }
# What a second install must leave alone: when each service last started, the files the installer
# writes, and the list of applied migrations.
fingerprint() {
  in_box bash -c "
    systemctl show -p ActiveEnterTimestampMonotonic postgresql ssc-postgrest
    sha256sum /etc/ssc-db/postgrest.env /etc/systemd/system/ssc-postgrest.service /usr/local/bin/postgrest /usr/local/bin/uv
    runuser -u postgres -- psql -X -At -d ssc -c 'select * from ssc.schema_migrations order by 1'
  " | sha256sum
}
reachable_from_another_machine() { # reachable_from_another_machine <port>
  docker run --rm "$IMAGE" bash -c "exec 3<>/dev/tcp/$address/$1" 2>/dev/null
}
# push.sh reaches the machine through ssh. This stand-in runs the remote command in the container
# instead, and CUT_AT=<bytes> ends the transfer early. The container's user is root already, so its
# sudo only runs the command.
push() { PATH="$shim:$PATH" bash deploy/push.sh the-box "$@"; }
tree_on_the_machine() {
  in_box bash -c "cd $SRC && find . -path ./.venv -prune -o -type f -print | LC_ALL=C sort | sha256sum"
}
cat > "$shim/ssh" <<EOF
#!/bin/sh
shift
if [ -n "\${CUT_AT:-}" ]; then
  head -c "\$CUT_AT" | docker exec -i "$BOX" sh -c "\$1"
else
  exec docker exec -i "$BOX" sh -c "\$1"
fi
EOF
chmod +x "$shim/ssh"

if ! create_err=$(docker create --name "$BOX" --privileged "$IMAGE" 2>&1); then
  if docker container inspect "$BOX" >/dev/null 2>&1; then
    echo "a container named ${BOX} already exists; not touching it" >&2
    exit 3
  fi
  echo "$create_err" >&2
  exit 1
fi
box_created=1
docker start "$BOX" >/dev/null
wait_for 60 booted
# The working tree, not HEAD, so a change can be tried before it is committed.
git ls-files -z --cached --others --exclude-standard \
  | tar --create --null --files-from=- \
  | docker exec -i "$BOX" bash -c "mkdir -p $SRC && tar --extract --no-same-owner --no-same-permissions -C $SRC"

step "first install"
in_box bash "$SRC/deploy/install.sh"

step "both services run now and are enabled for the next boot"
[ "$(in_box systemctl is-active postgresql ssc-postgrest | tr '\n' ' ')" = "active active " ] || fail "a service is not active"
[ "$(in_box systemctl is-enabled postgresql ssc-postgrest | tr '\n' ' ')" = "enabled enabled " ] || fail "a service is not enabled"

step "the database is UTF8 although this image sets no locale"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'show server_encoding')" = UTF8 ] || fail "the database is not UTF8"

step "a second install changes nothing and restarts nothing"
before=$(fingerprint)
in_box bash "$SRC/deploy/install.sh"
[ "$before" = "$(fingerprint)" ] || fail "the second run changed the machine"

step "the whole test suite passes against this machine's PostgreSQL and PostgREST"
in_box bash "$SRC/deploy/selftest.sh"
leftovers=$(in_box runuser -u postgres -- psql -X -At -d postgres -c \
  "select datname from pg_database where datname like 'ssc_test%' union all select rolname from pg_roles where rolname = 'ssc_selftest'")
[ -z "$leftovers" ] || fail "the self-test left behind: $leftovers"
! in_box id ssc_selftest >/dev/null 2>&1 || fail "the self-test left its system user behind"
[ "$before" = "$(fingerprint)" ] || fail "the self-test changed the installed machine"

step "a run puts the secret file back to root-only"
in_box chmod 0644 /etc/ssc-db/postgrest.env
in_box bash "$SRC/deploy/install.sh" >/dev/null
[ "$(in_box stat -c '%a %U:%G' /etc/ssc-db/postgrest.env)" = "600 root:root" ] || fail "others can read the secret file"

step "a run that dies before it restarts PostgREST leaves the restart to the next run"
# A new secret takes effect only after a restart. The stand-in systemctl makes that restart fail.
docker exec -i "$BOX" bash -c 'mkdir -p /tmp/fault && cat > /tmp/fault/systemctl && chmod +x /tmp/fault/systemctl' <<'EOF'
#!/bin/sh
if [ "$1" = restart ]; then touch /tmp/fault/hit; exit 1; fi
exec /usr/bin/systemctl "$@"
EOF
in_box rm /etc/ssc-db/postgrest.env
! in_box env PATH=/tmp/fault:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin bash "$SRC/deploy/install.sh" >/dev/null 2>&1 \
  || fail "the injected fault did not stop the installer"
in_box test -e /tmp/fault/hit || fail "the installer did not try to restart PostgREST for a new secret"
in_box bash "$SRC/deploy/install.sh" >/dev/null
verify >/dev/null || fail "PostgREST still runs with the old secret"

in_box bash -c 'command -v sudo >/dev/null || { printf "#!/bin/sh\nexec \"\$@\"\n" > /usr/local/bin/sudo; chmod +x /usr/local/bin/sudo; }'
no_installer=$(GIT_AUTHOR_DATE=2000-01-01T00:00:00Z GIT_COMMITTER_DATE=2000-01-01T00:00:00Z \
  git -c user.name=test -c user.email=test@example.invalid commit-tree "$(git mktree </dev/null)" -m "no installer" </dev/null)

step "push.sh refuses a commit that has no installer and leaves the tree on the machine alone"
tree_before=$(tree_on_the_machine)
! push "$no_installer" >/dev/null 2>&1 || fail "push.sh sent a commit that has no installer"
[ "$tree_before" = "$(tree_on_the_machine)" ] || fail "the refused push changed the tree on the machine"

step "a transfer that is cut short does not replace the tree"
! CUT_AT=2048 push >/dev/null 2>&1 || fail "push.sh reported success for a transfer that was cut short"
[ "$tree_before" = "$(tree_on_the_machine)" ] || fail "the cut transfer changed the tree on the machine"

step "push.sh replaces the tree with one commit, keeps the virtual environment and records the commit"
in_box touch "$SRC/left-by-an-older-commit"
venv_before=$(in_box stat -c %i "$SRC/.venv/pyvenv.cfg")
push >/dev/null
[ "$(in_box cat "$SRC/DEPLOYED_COMMIT")" = "$(git rev-parse HEAD)" ] || fail "DEPLOYED_COMMIT does not name the pushed commit"
! in_box test -e "$SRC/left-by-an-older-commit" || fail "a file from the old tree stayed behind"
[ "$venv_before" = "$(in_box stat -c %i "$SRC/.venv/pyvenv.cfg")" ] || fail "the virtual environment was built again"

step "PostgREST answers again after PostgreSQL restarts"
in_box systemctl restart postgresql
wait_for 30 verify

step "both services come back after a reboot"
docker restart "$BOX" >/dev/null
wait_for 60 booted
wait_for 30 verify
verify

step "neither port answers from another machine"
address=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$BOX")
docker exec -d "$BOX" python3 -m http.server "$OPEN_PORT" --bind 0.0.0.0
wait_for 20 reachable_from_another_machine "$OPEN_PORT" || fail "the probe cannot reach an open port, so it proves nothing"
for port in 3000 5432; do
  ! reachable_from_another_machine "$port" || fail "port $port answers from another machine"
done

printf '\nok: %s\n' "$IMAGE"
