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
    systemctl show -p ActiveEnterTimestampMonotonic postgresql ssc-postgrest ssc-db-backup.timer
    sha256sum /etc/ssc-db/postgrest.env /etc/systemd/system/ssc-postgrest.service \
      /etc/systemd/system/ssc-db-backup.service /etc/systemd/system/ssc-db-backup.timer \
      /usr/local/bin/postgrest /usr/local/bin/uv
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

step "both services and the backup timer run now and are enabled for the next boot"
[ "$(in_box systemctl is-active postgresql ssc-postgrest ssc-db-backup.timer | tr '\n' ' ')" = "active active active " ] || fail "a service or timer is not active"
[ "$(in_box systemctl is-enabled postgresql ssc-postgrest ssc-db-backup.timer | tr '\n' ' ')" = "enabled enabled enabled " ] || fail "a service or timer is not enabled"
verify_out=$(in_box systemd-analyze verify /etc/systemd/system/ssc-db-backup.service /etc/systemd/system/ssc-db-backup.timer 2>&1) || fail "systemd-analyze verify failed: $verify_out"
[ -z "$verify_out" ] || fail "systemd-analyze verify warned: $verify_out"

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

run_backup_service() {
  if ! in_box systemctl start ssc-db-backup.service; then
    in_box journalctl -u ssc-db-backup.service --no-pager -n 30 >&2 || true
    fail "ssc-db-backup.service failed"
  fi
}

step "backup service dumps ssc, checks counts and privileges, and keeps 0600 permissions"
docker exec -i "$BOX" runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -d ssc <<'SQL'
select ssc.ax_register_member('U0SYNTH01', 'one@example.com', 'One', 'test');
select ssc.ax_register_member('U0SYNTH02', 'two@example.com', 'Two', 'test');
select ssc.web_login('one@example.com', 'sub-1', decode(repeat('11', 32), 'hex'), '7 days');
SQL
run_backup_service
latest_dump=$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | sort | tail -n 1')
[ -n "$latest_dump" ] || fail "backup service produced no dump"
latest_stem=${latest_dump%.dump}
for f in "$latest_dump" "${latest_stem}.counts" "${latest_stem}.sha256"; do
  [ "$(in_box stat -c '%a %U:%G' "$f")" = "600 postgres:postgres" ] || fail "bad mode/owner on $f"
done

step "restore-check catches a corrupted dump and a mismatched row count without leaving scratch DBs"
docker exec -i "$BOX" runuser -u postgres -- "$SRC/.venv/bin/python" - "$latest_dump" <<'PY'
import shutil, subprocess, sys, tempfile
from pathlib import Path

dump = Path(sys.argv[1])
stem = dump.stem
with tempfile.TemporaryDirectory() as td:
    tmp = Path(td)
    for ext in (".dump", ".counts", ".sha256"):
        shutil.copy2(dump.with_name(stem + ext), tmp / (stem + ext))
    target = tmp / dump.name

    # Flip one byte in the dump and verify checksum failure.
    buf = bytearray(target.read_bytes())
    buf[16] ^= 0xFF
    target.write_bytes(buf)
    res = subprocess.run(["bash", "/opt/ssc-db/deploy/restore-check.sh", str(target)],
                         capture_output=True, text=True)
    assert res.returncode != 0, f"corrupted dump unexpectedly passed: {res.stdout} {res.stderr}"
    assert "checksum mismatch" in res.stderr, res.stderr

    # Restore valid dump, alter ssc.members count from 2 to 99, and verify count mismatch report.
    shutil.copy2(dump, target)
    counts = tmp / f"{stem}.counts"
    text = counts.read_text(encoding="utf-8")
    assert "table\tssc.members\t2\n" in text, text
    counts.write_text(text.replace("table\tssc.members\t2\n", "table\tssc.members\t99\n", 1), encoding="utf-8")
    res = subprocess.run(["bash", "/opt/ssc-db/deploy/restore-check.sh", str(target)],
                         capture_output=True, text=True)
    assert res.returncode != 0, f"mismatched counts unexpectedly passed: {res.stdout} {res.stderr}"
    assert "ssc.members: expected 99, got 2" in res.stderr, res.stderr
PY
leftover_check=$(in_box runuser -u postgres -- psql -X -At -d postgres -c \
  "select datname from pg_database where datname like 'ssc_restore_check_%'")
[ -z "$leftover_check" ] || fail "restore-check left scratch DBs: $leftover_check"

step "snapshot backup isolates concurrent live writes without false restore-check failure"
docker exec -i "$BOX" runuser -u postgres -- "$SRC/.venv/bin/python" - <<'PY'
import hashlib, subprocess, sys, tempfile
from pathlib import Path
import psycopg
sys.path.insert(0, "/opt/ssc-db/deploy")
import backup_lib

with tempfile.TemporaryDirectory() as td:
    root = Path(td)
    dump = root / "ssc-db-20261227T010000Z.dump"
    counts = root / "ssc-db-20261227T010000Z.counts"
    sha = root / "ssc-db-20261227T010000Z.sha256"

    def inject(_snap):
        with psycopg.connect("postgresql:///ssc?host=/run/postgresql", autocommit=True) as c2:
            res = c2.execute(
                "select ssc.ax_register_member('U0SYNTH03', 'three@example.com', 'Three', 'test')"
            ).fetchone()[0]
            assert res == "created", res

    _, captured = backup_lib.snapshot_and_dump("ssc", "/run/postgresql", dump, counts, on_snapshot=inject)
    assert captured["ssc.members"] == 2, captured
    digest = hashlib.sha256(dump.read_bytes()).hexdigest()
    sha.write_text(f"{digest}  {dump.name}\n", encoding="utf-8")
    subprocess.run(["bash", "/opt/ssc-db/deploy/restore-check.sh", str(dump)], check=True)
PY
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.members')" = 3 ] || fail "concurrent write did not land"

step "retention keeps 14 dumps and a failed backup does not remove prior dumps"
in_box runuser -u postgres -- bash -c "
  set -euo pipefail
  for day in \$(seq -w 1 13); do
    s=ssc-db-202601\${day}T030000Z
    cp '$latest_dump' /var/backups/ssc-db/local/\${s}.dump
    cp '${latest_stem}.counts' /var/backups/ssc-db/local/\${s}.counts
    sed \"s|\$(basename '$latest_dump')|\${s}.dump|\" '${latest_stem}.sha256' > /var/backups/ssc-db/local/\${s}.sha256
  done
"
run_backup_service
[ "$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | wc -l')" = 14 ] || fail "retention did not keep 14 dumps"
! in_box test -e /var/backups/ssc-db/local/ssc-db-20260101T030000Z.dump || fail "oldest dump was not pruned"
in_box test -e /var/backups/ssc-db/local/ssc-db-20260102T030000Z.dump || fail "second-oldest dump was pruned"
before_fail=$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | sort | sha256sum')
! in_box env SSC_DB_NAME=ssc_does_not_exist bash "$SRC/deploy/backup.sh" >/dev/null 2>&1 || fail "backup against missing DB succeeded"
after_fail=$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | sort | sha256sum')
[ "$before_fail" = "$after_fail" ] || fail "failed backup altered existing dumps"

step "restore.sh refuses a cluster without roles and restores cleanly after install.sh"
latest_dump=$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | sort | tail -n 1')
latest_stem=${latest_dump%.dump}
docker exec -i "$BOX" bash -s "$SRC" "$latest_dump" <<'EOF' || fail "restore.sh did not refuse an uninitialized cluster"
set -euo pipefail
src=$1
dump=$2
pg_tmp=$(mktemp -d /tmp/empty-pg.XXXXXX)
chown postgres:postgres "$pg_tmp"
cleanup_pg() {
  runuser -u postgres -- pg_ctl -D "$pg_tmp/data" -m immediate stop >/dev/null 2>&1 || true
  rm -rf "$pg_tmp"
}
trap cleanup_pg EXIT
runuser -u postgres -- initdb --encoding=UTF8 --locale=C.UTF-8 -D "$pg_tmp/data" >/dev/null
runuser -u postgres -- pg_ctl -D "$pg_tmp/data" -o "-p 5433 -k $pg_tmp -h ''" -l "$pg_tmp/log" start >/dev/null
set +e
err=$(PGPORT=5433 SSC_DB_SOCKET="$pg_tmp" bash "$src/deploy/restore.sh" "$dump" --replace 2>&1)
rc=$?
set -e
[ "$rc" -ne 0 ]
printf '%s\n' "$err" | grep -q 'run deploy/install.sh first'
EOF

! in_box bash "$SRC/deploy/restore.sh" "$latest_dump" >/dev/null 2>&1 || fail "restore.sh replaced ssc without --replace"
in_box runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -d ssc -c "truncate ssc.members restart identity cascade"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.members')" = 0 ] || fail "failed to wipe ssc"
in_box bash "$SRC/deploy/restore.sh" "$latest_dump" --replace
in_box runuser -u postgres -- "$SRC/.venv/bin/python" "$SRC/deploy/backup_lib.py" verify-restored \
  --database ssc --socket /run/postgresql --manifest "${latest_stem}.counts"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.members')" = 3 ] || fail "restore did not recover all 3 members"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.sessions')" = 1 ] || fail "restore did not recover session"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'show server_encoding')" = UTF8 ] || fail "restored DB is not UTF8"
[ "$(in_box runuser -u postgres -- psql -X -At -d postgres -c "select datcollate from pg_database where datname='ssc'")" = C.UTF-8 ] || fail "restored DB locale is not C.UTF-8"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c "select ssc.ax_register_member('U0SYNTH04', 'four@example.com', 'Four', 'test')")" = created ] || fail "sequence or function broken after restore"
verify >/dev/null
in_box bash "$SRC/deploy/install.sh" >/dev/null
leftover_check=$(in_box runuser -u postgres -- psql -X -At -d postgres -c \
  "select datname from pg_database where datname like 'ssc_restore_check_%'")
[ -z "$leftover_check" ] || fail "leftover scratch DBs: $leftover_check"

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

step "both services and the backup timer come back after a reboot"
docker restart "$BOX" >/dev/null
wait_for 60 booted
wait_for 30 verify
verify
[ "$(in_box systemctl is-active ssc-db-backup.timer)" = active ] || fail "backup timer is not active after reboot"

step "neither port answers from another machine"
address=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$BOX")
docker exec -d "$BOX" python3 -m http.server "$OPEN_PORT" --bind 0.0.0.0
wait_for 20 reachable_from_another_machine "$OPEN_PORT" || fail "the probe cannot reach an open port, so it proves nothing"
for port in 3000 5432; do
  ! reachable_from_another_machine "$port" || fail "port $port answers from another machine"
done

printf '\nok: %s\n' "$IMAGE"
