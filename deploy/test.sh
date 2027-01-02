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
CLIENT="${BOX}-client"
OTHER="${BOX}-other"
SRC=/opt/ssc-db
OPEN_PORT=8099

if docker container inspect "$BOX" >/dev/null 2>&1; then
  echo "a container named ${BOX} already exists; not touching it" >&2
  exit 3
fi
shim=$(mktemp -d)
box_created=0
client_created=0
cleanup() {
  docker rm -f -v "$OTHER" >/dev/null 2>&1 || true
  if [ "$client_created" = 1 ]; then
    docker rm -f -v "$CLIENT" >/dev/null 2>&1 || true
  fi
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
# a_link_gives_nothing_away <folder of postgres> <command...>: with a link there the command stops, and the folder that the
# link points to stays as it is
a_link_gives_nothing_away() {
  local folder=$1 said
  shift
  in_box bash -c 'mkdir -m 0755 /srv/other && mv "$1" "$1.before" && ln -s /srv/other "$1"' _ "$folder"
  ! said=$(in_box "$@" 2>&1) || fail "nothing stopped at the link $folder"
  [[ $said == *"'$folder'"* || $said == *"‘$folder’"* ]] || fail "it stopped for another reason than the link $folder: $said"
  [ "$(in_box stat -c '%a %U:%G' /srv/other)" = "755 root:root" ] || fail "the link $folder changed the folder that it points to"
  in_box bash -c 'rm "$1" && mv "$1.before" "$1" && rmdir /srv/other' _ "$folder"
}
# What a second install must leave alone: when each service last started, the files the installer
# writes, and the list of applied migrations.
fingerprint() {
  in_box bash -c "
    systemctl show -p ActiveEnterTimestampMonotonic postgresql ssc-postgrest nginx ssc-db-backup.timer \
      ssc-db-files.timer ssc-db-verify.timer dnf-automatic.timer
    sha256sum /etc/ssc-db/postgrest.env /etc/ssc-db/jwt.jwks /etc/ssc-db/nginx-site-key.map \
      /etc/ssc-db/nginx-files-key.map \
      /etc/systemd/system/ssc-postgrest.service \
      /etc/nginx/nginx.conf /etc/nginx/conf.d/ssc-db.conf \
      /etc/systemd/system/ssc-db-backup.service /etc/systemd/system/ssc-db-backup.timer \
      /etc/systemd/system/ssc-db-files.service /etc/systemd/system/ssc-db-files.timer \
      /etc/systemd/system/ssc-db-verify.service /etc/systemd/system/ssc-db-verify.timer \
      /etc/ssh/sshd_config.d/50-ssc-backup.conf \
      /etc/dnf/automatic.conf \
      /usr/local/bin/postgrest /usr/local/bin/uv
    stat -c '%a %U:%G' /var/backups/ssc-db /var/backups/ssc-db/local /var/backups/ssc-db/export \
      /var/backups/ssc-db/export/files /srv/ssc /srv/ssc/files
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

step "all services and timers run now and are enabled for the next boot"
units="postgresql ssc-postgrest nginx ssc-db-backup.timer ssc-db-files.timer ssc-db-verify.timer"
[ "$(in_box systemctl is-active $units | sort -u)" = active ] || fail "a service or timer is not active"
[ "$(in_box systemctl is-enabled $units | sort -u)" = enabled ] || fail "a service or timer is not enabled"
verify_out=$(in_box bash -c 'systemd-analyze verify /etc/systemd/system/ssc-db-{backup,files,verify}.{service,timer}' 2>&1) || fail "systemd-analyze verify failed: $verify_out"
[ -z "$verify_out" ] || fail "systemd-analyze verify warned: $verify_out"

step "security updates install themselves, and nothing reboots the machine"
# The program itself reads the settings, so a name that it does not know or a bad value shows here.
updates=$(in_box /usr/libexec/platform-python -c '
import dnf.automatic.main as automatic
commands = automatic.AutomaticConfig("/etc/dnf/automatic.conf").commands
print(commands.upgrade_type, commands.download_updates, commands.apply_updates, commands.reboot)')
[ "$updates" = "security True True never" ] || fail "dnf-automatic uses the settings: $updates"
[ "$(in_box systemctl is-enabled dnf-automatic.timer) $(in_box systemctl is-active dnf-automatic.timer)" = "enabled active" ] || fail "dnf-automatic.timer is off"
in_box systemctl disable -q --now dnf-automatic.timer
! verify >/dev/null || fail "verify.py passed although dnf-automatic.timer is off"
in_box systemctl enable -q --now dnf-automatic.timer

step "a machine whose files do not move by themselves fails verify.py"
in_box systemctl stop ssc-db-files.timer
! verify >/dev/null || fail "verify.py passed although ssc-db-files.timer is off"
# From here on the timer never comes, because this test replaces the database and its settings all the time.
# deploy/test-files.py lets it come.
in_box bash -c '
  mkdir /etc/systemd/system/ssc-db-files.timer.d
  printf "[Timer]\nOnCalendar=\nOnCalendar=yearly\n" > /etc/systemd/system/ssc-db-files.timer.d/test.conf
  systemctl daemon-reload
  systemctl start ssc-db-files.timer
'
verify >/dev/null || fail "verify.py failed with ssc-db-files.timer on"

step "the daily check gives a disturbance time to pass, fails when it stays, and leaves nothing behind"
in_box bash -c 'sed -i "s/in 10m 20m 0;/in 3 3 0;/" /etc/systemd/system/ssc-db-verify.service && systemctl daemon-reload'
in_box grep -q 'in 3 3 0;' /etc/systemd/system/ssc-db-verify.service || fail "the pauses of the daily check were not shortened"
# The folders that systemd makes in /tmp for other services come and go by themselves.
traces() { in_box bash -c "find /etc/ssc-db /run/ssc-db /tmp -not -path '/tmp/systemd-private-*' 2>/dev/null; runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.sessions'"; }
before=$(traces)
in_box systemctl start ssc-db-verify.service || fail "the daily check failed on a machine that is well: $(in_box journalctl -u ssc-db-verify -n 60 --no-pager)"
after=$(traces)
[ "$before" = "$after" ] || fail "the daily check left something behind: $(diff <(echo "$before") <(echo "$after") || true)"
in_box systemctl stop ssc-db-files.timer
in_box systemctl start --no-block ssc-db-verify.service
wait_for 30 in_box bash -c 'journalctl -u ssc-db-verify | grep -q "FAIL  ssc-db-files.timer is off"'
in_box systemctl start ssc-db-files.timer
wait_for 30 in_box bash -c '[ "$(systemctl show -P ActiveState ssc-db-verify)" = inactive ]' || fail "the daily check does not end"
[ "$(in_box systemctl show -P Result ssc-db-verify)" = success ] || fail "a disturbance that passed made the daily check fail"
in_box systemctl stop ssc-db-files.timer
! in_box systemctl start ssc-db-verify.service 2>/dev/null || fail "the daily check passed although a fault stayed"
in_box systemctl is-failed -q ssc-db-verify || fail "the control module would not see that the daily check failed"
in_box systemctl start ssc-db-files.timer
# The control module reports a failed backup by itself.
in_box bash -c '
  mkdir /etc/systemd/system/ssc-db-backup.service.d
  printf "[Service]\nExecStart=\nExecStart=/bin/false\n" > /etc/systemd/system/ssc-db-backup.service.d/test.conf
  systemctl daemon-reload
  ! systemctl start ssc-db-backup.service 2>/dev/null
'
! verify >/dev/null || fail "verify.py passed although the last backup failed"
in_box systemctl start ssc-db-verify.service || fail "the daily check reports the failed backup a second time"
in_box bash -c 'rm -r /etc/systemd/system/ssc-db-backup.service.d && systemctl daemon-reload && systemctl reset-failed ssc-db-backup'
in_box bash "$SRC/deploy/install.sh" >/dev/null
in_box grep -q 'in 10m 20m 0;' /etc/systemd/system/ssc-db-verify.service || fail "install.sh kept a changed daily check"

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

step "a run puts the secret files back to their strict permissions"
in_box chmod 0644 /etc/ssc-db/postgrest.env /etc/ssc-db/jwt.jwks /etc/ssc-db/nginx-site-key.map /etc/ssc-db/nginx-files-key.map
in_box chmod 0755 /srv/ssc/files /var/backups/ssc-db/export/files
in_box bash "$SRC/deploy/install.sh" >/dev/null
[ "$(in_box stat -c '%a %U:%G' /etc/ssc-db/postgrest.env)" = "600 root:root" ] || fail "others can read postgrest.env"
[ "$(in_box stat -c '%a %U:%G' /etc/ssc-db/jwt.jwks)" = "640 root:ssc_rest" ] || fail "bad mode/owner on jwt.jwks"
[ "$(in_box stat -c '%a %U:%G' /etc/ssc-db/nginx-site-key.map)" = "640 root:nginx" ] || fail "bad mode/owner on nginx-site-key.map"
[ "$(in_box stat -c '%a %U:%G' /etc/ssc-db/nginx-files-key.map)" = "640 root:nginx" ] || fail "bad mode/owner on nginx-files-key.map"
[ "$(in_box stat -c '%a %U:%G' /srv/ssc/files)" = "2750 postgres:nginx" ] || fail "bad mode/owner on /srv/ssc/files"
[ "$(in_box stat -c '%a %U:%G' /var/backups/ssc-db/export/files)" = "2750 postgres:ssc-backup" ] || fail "bad mode/owner on export/files"

step "the installer changes nothing behind a link in a folder of postgres"
for folder in local/failed export/files; do
  a_link_gives_nothing_away "/var/backups/ssc-db/$folder" bash "$SRC/deploy/install.sh"
done

step "where SELinux is on, the folder of the files gets the label that nginx may read"
# SELinux is off in a container, so these stand-ins only show what the installer asks for, and that it asks once.
docker exec -i "$BOX" bash -c 'mkdir /tmp/selinux && cd /tmp/selinux && cat > semanage && for tool in selinuxenabled getsebool restorecon; do cp semanage $tool; done && chmod +x *' <<'EOF'
#!/bin/sh
case "$(basename "$0") $*" in
  "getsebool "*) echo "httpd_can_network_connect --> on" ;;
  "semanage fcontext --list "*) cat /tmp/selinux/labels 2>/dev/null ;;
  "semanage fcontext --add "*) shift 2; echo "$*" >> /tmp/selinux/labels ;;
  "restorecon "*) echo "$*" >> /tmp/selinux/restored ;;
esac
EOF
for _ in 1 2; do
  in_box env PATH=/tmp/selinux:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin bash "$SRC/deploy/install.sh" >/dev/null
done
[ "$(in_box cat /tmp/selinux/labels)" = '--type httpd_sys_content_t /srv/ssc/files(/.*)?' ] || fail "wrong label for /srv/ssc/files"
[ "$(in_box cat /tmp/selinux/restored | sort -u)" = '-R /srv/ssc/files' ] || fail "the label was not put on /srv/ssc/files"
in_box rm -rf /tmp/selinux

step "a run that dies before it restarts PostgREST leaves the restart to the next run"
# A new secret takes effect only after a restart. The stand-in systemctl makes that restart fail.
docker exec -i "$BOX" bash -c 'mkdir -p /tmp/fault && cat > /tmp/fault/systemctl && chmod +x /tmp/fault/systemctl' <<'EOF'
#!/bin/sh
if [ "$1" = restart ]; then touch /tmp/fault/hit; exit 1; fi
exec /usr/bin/systemctl "$@"
EOF
in_box rm -f /etc/ssc-db/postgrest.env /etc/ssc-db/jwt.jwks
if in_box env PATH=/tmp/fault:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin bash "$SRC/deploy/install.sh" >/dev/null 2>&1; then
  fail "the injected fault did not stop the installer"
fi
in_box test -e /tmp/fault/hit || fail "the installer did not try to restart PostgREST for a new secret"
in_box rm -rf /tmp/fault
in_box bash "$SRC/deploy/install.sh" >/dev/null
verify >/dev/null || fail "PostgREST still runs with the old secret"

step "DE-P1a: plaintext secret upgrade to JWKS, zero-downtime SIGUSR2 rotation, nginx boundary + flood isolation, and perf/RSS"
# 1. Plaintext postgrest.env upgrade: existing 64-hex secret migrates losslessly to k1 (kid-less JWTs still work)
#    and a second install.sh run changes nothing.
old_plain_secret=$(in_box bash -c 'head -c 32 /dev/urandom | od -An -tx1 | tr -d " \n"')
in_box rm -f /etc/ssc-db/jwt.jwks
in_box bash -c "umask 077; printf 'PGRST_JWT_SECRET=%s\n' '$old_plain_secret' > /etc/ssc-db/postgrest.env"
in_box bash "$SRC/deploy/install.sh" >/dev/null || fail "plaintext-to-JWKS upgrade install failed"
in_box grep -qx 'PGRST_JWT_SECRET=@/etc/ssc-db/jwt.jwks' /etc/ssc-db/postgrest.env \
  || fail "postgrest.env did not switch to @/etc/ssc-db/jwt.jwks"
[ "$(in_box bash "$SRC/deploy/rotate-jwt.sh" show-kids)" = "k1" ] || fail "upgraded JWKS did not contain k1"
fp_after_upgrade=$(fingerprint)
in_box bash "$SRC/deploy/install.sh" >/dev/null
[ "$fp_after_upgrade" = "$(fingerprint)" ] || fail "second install after JWKS upgrade changed the machine"

# 2. Zero-downtime SIGUSR2 rotation: add k2 (PID preserved, k1+k2+kidless-k1 all 200), prune to k2 (PID preserved, k1 401),
#    reject malformed JWKS without corrupting the live file, and verify nginx -t rollback.
pid_before=$(in_box systemctl show -p MainPID --value ssc-postgrest.service)
in_box bash "$SRC/deploy/rotate-jwt.sh" add --out-key-file /tmp/k2.b64 >/dev/null || fail "rotate-jwt add failed"
pid_after_add=$(in_box systemctl show -p MainPID --value ssc-postgrest.service)
[ "$pid_before" = "$pid_after_add" ] || fail "rotate-jwt add restarted PostgREST ($pid_before -> $pid_after_add)"
[ "$(in_box bash "$SRC/deploy/rotate-jwt.sh" show-kids | tr '\n' ',')" = "k1,k2," ] || fail "expected k1,k2 after add"

docker exec -i "$BOX" "$SRC/.venv/bin/python" - "$old_plain_secret" <<'PY'
import secrets, sys
from pathlib import Path
sys.path.insert(0, "/opt/ssc-db")
sys.path.insert(0, "/opt/ssc-db/deploy")
import jwt_lib
from ssc_db.rest import Rest, rpc, token

old_plain = sys.argv[1]
k2_bytes = jwt_lib.decode_b64url(Path("/tmp/k2.b64").read_text(encoding="utf-8").strip())
site_key = jwt_lib.parse_site_keys(Path("/etc/ssc-db/nginx-site-key.map").read_text(encoding="utf-8"))[0]
front = Rest("http://127.0.0.1:8080", k2_bytes)
arg = {"p_token_hash": "\\x" + secrets.token_hex(32)}
hdr = {"X-SSC-Site-Key": site_key}

for label, tok in (
    ("k1-no-kid", token("ssc_web", old_plain)),
    ("k1-with-kid", token("ssc_web", old_plain, kid="k1")),
    ("k2-with-kid", token("ssc_web", k2_bytes, kid="k2")),
):
    st, body = rpc(front, "web_session", tok, arg, headers=hdr)
    assert (st, body) == (200, []), f"{label} failed during overlap: {(st, body)}"
PY

in_box bash "$SRC/deploy/rotate-jwt.sh" prune --keep k2 >/dev/null || fail "rotate-jwt prune failed"
pid_after_prune=$(in_box systemctl show -p MainPID --value ssc-postgrest.service)
[ "$pid_before" = "$pid_after_prune" ] || fail "rotate-jwt prune restarted PostgREST ($pid_before -> $pid_after_prune)"
[ "$(in_box bash "$SRC/deploy/rotate-jwt.sh" show-kids)" = "k2" ] || fail "expected only k2 after prune"

docker exec -i "$BOX" "$SRC/.venv/bin/python" - "$old_plain_secret" <<'PY'
import secrets, sys
from pathlib import Path
sys.path.insert(0, "/opt/ssc-db")
sys.path.insert(0, "/opt/ssc-db/deploy")
import jwt_lib
from ssc_db.rest import Rest, rpc, token

old_plain = sys.argv[1]
k2_bytes = jwt_lib.decode_b64url(Path("/tmp/k2.b64").read_text(encoding="utf-8").strip())
site_key = jwt_lib.parse_site_keys(Path("/etc/ssc-db/nginx-site-key.map").read_text(encoding="utf-8"))[0]
front = Rest("http://127.0.0.1:8080", k2_bytes)
arg = {"p_token_hash": "\\x" + secrets.token_hex(32)}
hdr = {"X-SSC-Site-Key": site_key}

st1, body1 = rpc(front, "web_session", token("ssc_web", old_plain, kid="k1"), arg, headers=hdr)
assert st1 == 401 and isinstance(body1, dict) and body1.get("code") == "PGRST301", (st1, body1)
st2, body2 = rpc(front, "web_session", token("ssc_web", k2_bytes, kid="k2"), arg, headers=hdr)
assert (st2, body2) == (200, []), (st2, body2)
PY
in_box rm -f /tmp/k2.b64

# Invalid JWKS file rejected by rotate-jwt validate and prune of missing kid rejected without changing live file.
in_box bash -c 'printf "{broken\n" > /tmp/bad.jwks'
if in_box bash "$SRC/deploy/rotate-jwt.sh" validate /tmp/bad.jwks >/dev/null 2>&1; then
  fail "rotate-jwt validate accepted broken JSON"
fi
in_box rm -f /tmp/bad.jwks
if in_box bash "$SRC/deploy/rotate-jwt.sh" prune --keep k99 >/dev/null 2>&1; then
  fail "rotate-jwt prune accepted non-existent kid"
fi

# Verify nginx -t rollback preserves good config on broken deploy/nginx-ssc-db.conf.
in_box cp -p "$SRC/deploy/nginx-ssc-db.conf" /tmp/good-nginx-ssc-db.conf
good_nginx_sha=$(in_box sha256sum /etc/nginx/conf.d/ssc-db.conf | awk '{print $1}')
in_box bash -c "printf 'invalid_nginx_directive yes;\n' >> '$SRC/deploy/nginx-ssc-db.conf'"
if in_box bash "$SRC/deploy/install.sh" >/dev/null 2>&1; then
  fail "install.sh accepted broken nginx config"
fi
[ "$(in_box sha256sum /etc/nginx/conf.d/ssc-db.conf | awk '{print $1}')" = "$good_nginx_sha" ] \
  || fail "install.sh did not revert broken nginx-ssc-db.conf"
in_box mv /tmp/good-nginx-ssc-db.conf "$SRC/deploy/nginx-ssc-db.conf"
in_box nginx -t >/dev/null || fail "nginx -t failed after rollback"

# 3. nginx boundary checks: allowlisted RPCs reachable, 300 KiB 413, valid burst 429,
#    400 r/s invalid-site-key fake-token flood does NOT starve 30 valid site requests,
#    /healthz 502 when PostgREST stopped, access log leaks 0 secrets, and 200-call perf + RSS.
# Confirm nginx strips X-SSC-Site-Key before proxying to PostgREST.
[ "$(in_box nginx -T 2>/dev/null | grep -Fc 'proxy_set_header X-SSC-Site-Key "";')" -ge 2 ] \
  || fail "nginx config does not strip X-SSC-Site-Key before proxying"

docker exec -i "$BOX" "$SRC/.venv/bin/python" - <<'PY'
import concurrent.futures, http.client, json, secrets, statistics, subprocess, sys, threading, time
from pathlib import Path
sys.path.insert(0, "/opt/ssc-db")
sys.path.insert(0, "/opt/ssc-db/deploy")
import jwt_lib
from ssc_db.contract import CONTRACT
from ssc_db.rest import Rest, get, rpc, token

jwks = jwt_lib.parse_jwks_text(Path("/etc/ssc-db/jwt.jwks").read_text(encoding="utf-8"))
kid, secret_bytes = jwt_lib.primary_signing_key(jwks)
site_key = jwt_lib.parse_site_keys(Path("/etc/ssc-db/nginx-site-key.map").read_text(encoding="utf-8"))[0]
web = token("ssc_web", secret_bytes, kid=kid)
front = Rest("http://127.0.0.1:8080", secret_bytes)
hdr = {"X-SSC-Site-Key": site_key}
tok_seed = secrets.token_hex(32)
arg = {"p_token_hash": "\\x" + tok_seed}

# Every web_*/op_* RPC path of the contract reaches PostgREST (empty args -> JSON PGRST202 from PostgREST, or the answer
# of a function that needs none); ax_*/tcad_*/_* paths are rejected by nginx itself (404 HTML, never JSON from PostgREST).
for fn in CONTRACT["ssc_web"]:
    st, body = rpc(front, fn, web, {}, headers=hdr)
    reached = "ok" if fn in ("web_papers", "web_site_pictures") else None
    assert isinstance(body, dict) and (body.get("code") == "PGRST202" or reached and body.get("result") == reached), \
        f"allowlisted RPC {fn} did not reach PostgREST: {(st, body)}"
    time.sleep(0.05)                       # as fast as the bucket of nginx fills: the contract is longer than its burst
for blocked in ("ax_members", "ax_reserve", "ax_equipment_events", "tcad_sync", "tcad_machines", "_session_member"):
    st, body = rpc(front, blocked, web, {}, headers=hdr)
    assert st == 404 and not isinstance(body, dict), f"non-allowlisted RPC {blocked} was not blocked by nginx: {(st, body)}"

# POST /healthz -> 405.
conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=5)
conn.request("POST", "/healthz")
r_hm = conn.getresponse()
r_hm.read()
assert r_hm.status == 405, f"POST /healthz returned {r_hm.status}"

# 300 KiB body -> 413.
big_body = json.dumps({"p_token_hash": "\\x" + tok_seed, "pad": "A" * 300 * 1024}).encode()
conn.request("POST", "/rpc/web_session", body=big_body, headers={
    "Content-Type": "application/json", "Authorization": f"Bearer {web}", "X-SSC-Site-Key": site_key,
})
r_big = conn.getresponse()
r_big.read()
assert r_big.status == 413, f"300 KiB body expected 413, got {r_big.status}"
conn.close()

# Valid site-key 200-POST burst -> triggers 429 (some 200, some 429).
time.sleep(2.5)
burst_codes = []
c_burst = http.client.HTTPConnection("127.0.0.1", 8080, timeout=5)
payload = json.dumps(arg).encode()
req_hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {web}", "X-SSC-Site-Key": site_key}
for _ in range(200):
    c_burst.request("POST", "/rpc/web_session", body=payload, headers=req_hdrs)
    resp = c_burst.getresponse()
    resp.read()
    burst_codes.append(resp.status)
c_burst.close()
assert burst_codes.count(200) >= 120 and burst_codes.count(429) >= 10, f"unexpected burst distribution: 200={burst_codes.count(200)} 429={burst_codes.count(429)}"

# One visitor who asks without end is stopped alone: what it is refused takes nothing from the limit that all share.
time.sleep(6.5)                            # until ssc_global is empty again
def ask_as(client, times):
    answers, c = [], http.client.HTTPConnection("127.0.0.1", 8080, timeout=5)
    for _ in range(times):
        c.request("POST", "/rpc/web_session", body=payload, headers={**req_hdrs, **({"X-SSC-Client": client} if client else {})})
        r = c.getresponse()
        r.read()
        answers.append(r.status)
    c.close()
    return answers
greedy = ask_as("a" * 32, 400)
assert 100 <= greedy.count(200) <= 250 and set(greedy) == {200, 429}, f"one visitor got {greedy.count(200)} of 400 answers"
others = ask_as("b" * 32, 10) + ask_as(None, 5)
assert others == [200] * 15, f"one visitor used up the limit of the others: {others}"
time.sleep(6.5)
assert ask_as("not-a-hash", 110)[:110].count(200) == 110, "a header that is no hash is counted as a visitor"

# The site asks about thirty files at once, and about many on the next page. That takes nothing from the other functions.
time.sleep(2.5)
def question(_):
    return rpc(front, "web_file", web, {"p_sha256": "0" * 64}, headers=hdr)
with concurrent.futures.ThreadPoolExecutor(10) as pool:
    answers = list(pool.map(question, range(200)))
assert [st for st, _ in answers] == [200] * 200, f"web_file is limited too early: {[st for st, _ in answers]}"
assert [rpc(front, "web_session", web, arg, headers=hdr)[0] for _ in range(30)] == [200] * 30, "web_file used up the limit of web_session"

# Wait for ssc_global bucket to drain, then run a >=400 r/s invalid-site-key fake-token flood while sending
# 30 valid site-key requests: ALL 30 valid site requests must succeed with 200.
time.sleep(2.5)
stop_flood = threading.Event()
flood_stats = {"sent": 0, "c401": 0}
flood_lock = threading.Lock()

def flood_worker():
    fc = http.client.HTTPConnection("127.0.0.1", 8080, timeout=5)
    fh = {"Content-Type": "application/json", "Authorization": "Bearer aaa.bbb.ccc"}
    local_sent = 0
    local_401 = 0
    while not stop_flood.is_set():
        try:
            fc.request("POST", "/rpc/web_session", body=b"{}", headers=fh)
            resp = fc.getresponse()
            resp.read()
            local_sent += 1
            if resp.status == 401:
                local_401 += 1
        except Exception:
            fc.close()
            fc = http.client.HTTPConnection("127.0.0.1", 8080, timeout=5)
    fc.close()
    with flood_lock:
        flood_stats["sent"] += local_sent
        flood_stats["c401"] += local_401

flood_threads = [threading.Thread(target=flood_worker, daemon=True) for _ in range(4)]
t_flood0 = time.monotonic()
for t in flood_threads:
    t.start()
time.sleep(0.3)

valid_codes = []
c_val = http.client.HTTPConnection("127.0.0.1", 8080, timeout=5)
for _ in range(30):
    c_val.request("POST", "/rpc/web_session", body=payload, headers=req_hdrs)
    resp = c_val.getresponse()
    resp.read()
    valid_codes.append(resp.status)
c_val.close()
stop_flood.set()
for t in flood_threads:
    t.join(timeout=5)
flood_dur = max(0.01, time.monotonic() - t_flood0)
flood_rps = flood_stats["sent"] / flood_dur
assert flood_stats["sent"] >= 200 and flood_stats["c401"] == flood_stats["sent"], f"flood sanity failed: {flood_stats} ({flood_rps:.0f} r/s)"
assert valid_codes == [200] * 30, f"site requests starved during flood ({flood_rps:.0f} r/s): {valid_codes}"
print(f"flood isolation ok: {flood_stats['sent']} fake reqs ({flood_rps:.0f} r/s, all 401), valid 30/30 200")

# Access log must never record JWT, site key, or session token hash.
log_text = Path("/var/log/nginx/ssc-db-access.log").read_text(encoding="utf-8")
assert len(log_text.splitlines()) >= 30, "expected nginx access log entries"
for secret_val in (web, site_key, tok_seed):
    assert secret_val not in log_text, "secret leaked into nginx access log!"

# Alternating 200-call latency comparison (direct PostgREST vs nginx, paced under 20 r/s -> 0 errors).
time.sleep(2.5)
c_direct = http.client.HTTPConnection("127.0.0.1", 3000, timeout=5)
c_front = http.client.HTTPConnection("127.0.0.1", 8080, timeout=5)
direct_hdrs = {"Content-Type": "application/json", "Authorization": f"Bearer {web}"}
t_direct = []
t_front = []
for i in range(200):
    if i % 2 == 0:
        t0 = time.perf_counter()
        c_direct.request("POST", "/rpc/web_session", body=payload, headers=direct_hdrs)
        rd = c_direct.getresponse(); bd = rd.read()
        t_direct.append((time.perf_counter() - t0) * 1000.0)
        assert rd.status == 200 and bd == b"[]", (rd.status, bd)

        t0 = time.perf_counter()
        c_front.request("POST", "/rpc/web_session", body=payload, headers=req_hdrs)
        rf = c_front.getresponse(); bf = rf.read()
        t_front.append((time.perf_counter() - t0) * 1000.0)
        assert rf.status == 200 and bf == b"[]", (rf.status, bf)
    else:
        t0 = time.perf_counter()
        c_front.request("POST", "/rpc/web_session", body=payload, headers=req_hdrs)
        rf = c_front.getresponse(); bf = rf.read()
        t_front.append((time.perf_counter() - t0) * 1000.0)
        assert rf.status == 200 and bf == b"[]", (rf.status, bf)

        t0 = time.perf_counter()
        c_direct.request("POST", "/rpc/web_session", body=payload, headers=direct_hdrs)
        rd = c_direct.getresponse(); bd = rd.read()
        t_direct.append((time.perf_counter() - t0) * 1000.0)
        assert rd.status == 200 and bd == b"[]", (rd.status, bd)
    time.sleep(0.052)
c_direct.close()
c_front.close()
p50_direct = statistics.median(t_direct)
p50_front = statistics.median(t_front)
delta_ms = p50_front - p50_direct
print(f"nginx perf (n=200): direct p50={p50_direct:.2f}ms, nginx p50={p50_front:.2f}ms, delta={delta_ms:+.2f}ms")
assert delta_ms <= 5.0, f"nginx p50 overhead {delta_ms:.2f}ms > 5.0ms"

# Combined RSS of postgrest + nginx <= 250 MiB.
rss_kb = 0
for proc in ("postgrest", "nginx"):
    out = subprocess.check_output(["ps", "-C", proc, "-o", "rss="], text=True)
    rss_kb += sum(int(x) for x in out.split())
rss_mib = rss_kb / 1024.0
print(f"combined postgrest+nginx RSS: {rss_mib:.1f} MiB")
assert rss_mib <= 250.0, f"combined RSS {rss_mib:.1f} MiB > 250 MiB"
PY

# /healthz returns 502 while PostgREST is stopped and recovers to 200 when started.
in_box systemctl stop ssc-postgrest
[ "$(in_box curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8080/healthz)" = 502 ] \
  || fail "/healthz did not return 502 while PostgREST was stopped"
in_box systemctl start ssc-postgrest
wait_for 30 verify

step "somebody who asks for /healthz all the time does not make a check or an installation fail"
docker exec -d "$BOX" curl -s -o /dev/null 'http://127.0.0.1:8080/healthz?[1-100000000]'
sleep 1
[ "$(in_box curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8080/healthz)" = 429 ] || fail "the flood does not use up the limit of /healthz"
verify >/dev/null || fail "verify.py failed because somebody asks for /healthz all the time"
in_box bash "$SRC/deploy/install.sh" >/dev/null || fail "install.sh failed because somebody asks for /healthz all the time"
in_box pkill curl

run_backup_service() {
  if ! in_box systemctl start ssc-db-backup.service; then
    in_box journalctl -u ssc-db-backup.service --no-pager -n 30 >&2 || true
    fail "ssc-db-backup.service failed"
  fi
}

step "backup service dumps ssc, checks counts and privileges, keeps 0600 permissions, and passes 48h verify"
docker exec -i "$BOX" runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -d ssc <<'SQL'
select ssc._change_members(null, 'test', '[{"slack_user_id": "U0SYNTH01", "email": "one@example.com", "display_name": "One", "role": "superadmin"}]');
select ssc.ax_register_member('U0SYNTH02', 'two@example.com', 'Two', 'U0SYNTH01');
select ssc.web_login('one@example.com', 'sub-1', decode(repeat('11', 32), 'hex'), '7 days');
SQL
in_box bash -c "echo 'deadbeef' > $SRC/DEPLOYED_COMMIT"
run_backup_service
latest_dump=$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | sort | tail -n 1')
[ -n "$latest_dump" ] || fail "backup service produced no dump"
latest_stem=${latest_dump%.dump}
for f in "$latest_dump" "${latest_stem}.counts" "${latest_stem}.sha256"; do
  [ "$(in_box stat -c '%a %U:%G' "$f")" = "600 postgres:postgres" ] || fail "bad mode/owner on $f"
done
in_box grep -q '^commit	deadbeef$' "${latest_stem}.counts" || fail "DEPLOYED_COMMIT not recorded in .counts"
in_box "$SRC/.venv/bin/python" "$SRC/deploy/verify.py" --require-backup >/dev/null || fail "verify.py --require-backup failed"
in_box rm -f "$SRC/DEPLOYED_COMMIT"

step "calls of the site that wait for a frozen program end before nginx gives them up, and the site goes on"
# A machine from before the time limits: the check notices, and install.sh repairs it without a restart of PostgREST.
in_box runuser -u postgres -- psql -X -q -d ssc -c 'alter role ssc_web reset all'
in_box systemctl restart ssc-postgrest
wait_for 30 in_box curl -sf http://127.0.0.1:8080/healthz
! verify >/dev/null 2>&1 || fail "verify.py passed although the site has no time limit"
pid_before=$(in_box systemctl show -p MainPID --value ssc-postgrest.service)
in_box bash "$SRC/deploy/install.sh" >/dev/null
[ "$pid_before" = "$(in_box systemctl show -p MainPID --value ssc-postgrest.service)" ] || fail "a new time limit restarted PostgREST"
docker exec -d "$BOX" runuser -u postgres -- psql -X -d ssc \
  -c "begin; select from ssc.members where slack_user_id = 'U0SYNTH01' for update; select pg_sleep(60)"
docker exec -i "$BOX" "$SRC/.venv/bin/python" - <<'PY'
import collections, concurrent.futures, sys, time
sys.path[:0] = ["/opt/ssc-db", "/opt/ssc-db/deploy"]
import verify
from ssc_db.rest import Rest, rpc, token

kid, secret = verify.load_signing_key()
front, web = Rest(verify.NGINX, secret), token("ssc_web", secret, kid=kid)
site = {"X-SSC-Site-Key": verify.load_site_key()}
login = {"p_email": "one@example.com", "p_google_sub": "sub-1", "p_token_hash": "\\x" + "33" * 32, "p_ttl": "7 days"}


def call(function, arguments):
    began = time.monotonic()
    status, body = rpc(front, function, web, arguments, headers=site)
    return status, body, time.monotonic() - began


time.sleep(1)
with concurrent.futures.ThreadPoolExecutor(12) as pool:           # more than the ten connections of PostgREST
    answers = list(pool.map(lambda _: call("web_login", login), range(12)))
codes = collections.Counter(body.get("code") if isinstance(body, dict) else body for _, body, _ in answers)
assert codes["57014"] == 10 and codes["PGRST003"] == 2, answers    # the time limit, and no free connection
longest = max(seconds for *_, seconds in answers)
assert longest < 9.5, f"nginx gives up after 10 s, and this took {longest:.1f} s"
status, body, seconds = call("web_session", {"p_token_hash": "\\x" + "11" * 32})
assert status == 200 and len(body) == 1 and seconds < 1, (status, seconds)
print(f"12 logins behind a frozen program: {dict(codes)}, the longest {longest:.1f} s, a session right after them {seconds * 1000:.0f} ms")
PY
in_box runuser -u postgres -- psql -X -q -At -d ssc -c "select pg_terminate_backend(pid) from pg_stat_activity where query like '%pg_sleep(60)%' and pid <> pg_backend_pid()" >/dev/null

step "restore-check ignores checkout migration drift (compares against .counts only)"
in_box bash -c "printf 'select 1;\n' > $SRC/migrations/9999_unapplied_test.sql"
if ! in_box bash "$SRC/deploy/restore-check.sh" "$latest_dump" >/dev/null; then
  in_box rm -f "$SRC/migrations/9999_unapplied_test.sql"
  fail "restore-check failed when checkout had an unapplied migration"
fi
in_box rm -f "$SRC/migrations/9999_unapplied_test.sql"

step "restore-check catches corruption/tamper, backup.sh quarantines content failures to failed/ and exits 20 on privilege drift"
docker exec -i "$BOX" runuser -u postgres -- "$SRC/.venv/bin/python" - "$latest_dump" <<'PY'
import hashlib, shutil, subprocess, sys, tempfile
from pathlib import Path

dump = Path(sys.argv[1])
stem = dump.stem
with tempfile.TemporaryDirectory() as td:
    tmp = Path(td)
    for ext in (".dump", ".counts", ".sha256"):
        shutil.copy2(dump.with_name(stem + ext), tmp / (stem + ext))
    target = tmp / dump.name

    # Flip one byte in the dump and verify checksum failure (exit 1).
    buf = bytearray(target.read_bytes())
    buf[16] ^= 0xFF
    target.write_bytes(buf)
    res = subprocess.run(["bash", "/opt/ssc-db/deploy/restore-check.sh", str(target)],
                         capture_output=True, text=True)
    assert res.returncode == 1, f"expected rc=1 for corrupted dump, got {res.returncode}: {res.stderr}"
    assert "checksum mismatch" in res.stderr, res.stderr

    # Truncated dump with a matching recomputed checksum still fails inside pg_restore (exit 1).
    half = dump.read_bytes()[: len(dump.read_bytes()) // 2]
    target.write_bytes(half)
    (tmp / f"{stem}.sha256").write_text(f"{hashlib.sha256(half).hexdigest()}  {dump.name}\n", encoding="utf-8")
    res = subprocess.run(["bash", "/opt/ssc-db/deploy/restore-check.sh", str(target)],
                         capture_output=True, text=True)
    assert res.returncode == 1, f"expected rc=1 for truncated dump, got {res.returncode}: {res.stderr}"

    # Restore valid dump + checksum, alter ssc.members count from 2 to 99, and verify content failure (exit 1).
    shutil.copy2(dump, target)
    shutil.copy2(dump.with_name(stem + ".sha256"), tmp / f"{stem}.sha256")
    counts = tmp / f"{stem}.counts"
    text = counts.read_text(encoding="utf-8")
    assert "table\tssc.members\t2\n" in text, text
    counts.write_text(text.replace("table\tssc.members\t2\n", "table\tssc.members\t99\n", 1), encoding="utf-8")
    res = subprocess.run(["bash", "/opt/ssc-db/deploy/restore-check.sh", str(target)],
                         capture_output=True, text=True)
    assert res.returncode == 1, f"expected rc=1 for count mismatch, got {res.returncode}: {res.stderr}"
    assert "ssc.members: expected 99, got 2" in res.stderr, res.stderr
PY
# Force a real content failure through backup.sh: verify rc=1, quarantine of all 3 files to local/failed/,
# no new dump left in local/, and no leftover staging directory or scratch DB.
docker exec -i "$BOX" bash -c 'mkdir -p /tmp/badsha && cat > /tmp/badsha/sha256sum && chmod 0755 /tmp/badsha/sha256sum' <<'EOF'
#!/bin/sh
if [ "$1" = "-c" ]; then
  /opt/ssc-db/.venv/bin/python -c 'import glob; p = glob.glob("ssc-db-*.dump")[0]; b = bytearray(open(p, "rb").read()); b[16] ^= 0xFF; open(p, "wb").write(b)'
fi
exec /usr/bin/sha256sum "$@"
EOF
before_bad_local=$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | wc -l')
set +e
in_box runuser -u postgres -- env PATH=/tmp/badsha:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin bash "$SRC/deploy/backup.sh" >/dev/null 2>&1
bad_rc=$?
set -e
in_box rm -rf /tmp/badsha
[ "$bad_rc" -eq 1 ] || fail "expected exit code 1 for content failure via backup.sh, got $bad_rc"
after_bad_local=$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | wc -l')
[ "$after_bad_local" -eq "$before_bad_local" ] || fail "content-failed dump was left in local/"
failed_dump=$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/failed/ssc-db-*.dump | sort | tail -n 1')
[ -n "$failed_dump" ] || fail "content-failed dump was not quarantined to local/failed/"
failed_stem=${failed_dump%.dump}
for f in "$failed_dump" "${failed_stem}.counts" "${failed_stem}.sha256"; do
  in_box test -f "$f" || fail "missing quarantined file $f"
done
leftover_stage=$(in_box bash -c 'ls -1d /var/backups/ssc-db/local/.staging-* 2>/dev/null || true')
[ -z "$leftover_stage" ] || fail "backup.sh left staging directory: $leftover_stage"
in_box rm -f /var/backups/ssc-db/local/failed/ssc-db-*

# Privilege-only failure: grant PUBLIC execute, a table grant, and an open RLS policy; verify backup.sh exits 20,
# reports all three invariants, and preserves the dump in local/.
docker exec -i "$BOX" runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -d ssc <<'SQL'
grant execute on function ssc.web_logout(bytea) to public;
grant select on ssc.members to ssc_web;
create policy test_open_policy on ssc.members for select using (true);
SQL
before_priv_count=$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | wc -l')
set +e
priv_out=$(in_box bash "$SRC/deploy/backup.sh" 2>&1)
priv_rc=$?
set -e
docker exec -i "$BOX" runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -d ssc <<'SQL'
drop policy test_open_policy on ssc.members;
revoke select on ssc.members from ssc_web;
revoke execute on function ssc.web_logout(bytea) from public;
SQL
[ "$priv_rc" -eq 20 ] || fail "expected exit code 20 for privilege-only failure, got $priv_rc: $priv_out"
printf '%s\n' "$priv_out" | grep -q 'unexpected table privilege SELECT for ssc_web' || fail "table grant drift missed: $priv_out"
printf '%s\n' "$priv_out" | grep -q 'unexpected RLS policy test_open_policy' || fail "RLS policy drift missed: $priv_out"
printf '%s\n' "$priv_out" | grep -q 'function ssc.web_logout' || fail "function privilege drift missed: $priv_out"
after_priv_count=$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | wc -l')
[ "$after_priv_count" -eq $((before_priv_count + 1)) ] || fail "privilege-only backup dump was not preserved in local/"
leftover_check=$(in_box runuser -u postgres -- psql -X -At -d postgres -c \
  "select datname from pg_database where datname like 'ssc_restore_check_%'")
[ -z "$leftover_check" ] || fail "restore-check left scratch DBs: $leftover_check"

step "snapshot backup isolates concurrent live writes and times out cleanly under DDL lock contention"
docker exec -i "$BOX" runuser -u postgres -- "$SRC/.venv/bin/python" - <<'PY'
import hashlib, subprocess, sys, tempfile, threading, time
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
                "select ssc.ax_register_member('U0SYNTH03', 'three@example.com', 'Three', 'U0SYNTH01')"
            ).fetchone()[0]
            assert res == "created", res

    _, captured = backup_lib.snapshot_and_dump("ssc", "/run/postgresql", dump, counts, on_snapshot=inject)
    assert captured["ssc.members"] == 2, captured
    digest = hashlib.sha256(dump.read_bytes()).hexdigest()
    sha.write_text(f"{digest}  {dump.name}\n", encoding="utf-8")
    subprocess.run(["bash", "/opt/ssc-db/deploy/restore-check.sh", str(dump)], check=True)

    # Simulate an overlapping table-altering migration (ACCESS EXCLUSIVE lock queued behind snapshot session).
    # pg_dump --lock-wait-timeout must abort promptly instead of hanging forever.
    dump2 = root / "ssc-db-20261227T020000Z.dump"
    counts2 = root / "ssc-db-20261227T020000Z.counts"
    locker_done = threading.Event()
    locker_err = []

    def lock_waiter():
        try:
            with psycopg.connect("postgresql:///ssc?host=/run/postgresql", autocommit=False) as c3:
                c3.execute("lock table ssc.members in access exclusive mode")
                c3.rollback()
        except Exception as exc:
            locker_err.append(exc)
        finally:
            locker_done.set()

    def inject_ddl_wait(_snap):
        t = threading.Thread(target=lock_waiter, daemon=True)
        t.start()
        deadline = time.monotonic() + 5.0
        with psycopg.connect("postgresql:///ssc?host=/run/postgresql", autocommit=True) as probe:
            while time.monotonic() < deadline:
                waiting = probe.execute(
                    "select count(*) from pg_locks l join pg_class c on c.oid = l.relation "
                    "where c.relname = 'members' and l.mode = 'AccessExclusiveLock' and not l.granted"
                ).fetchone()[0]
                if waiting:
                    return
                time.sleep(0.05)
        raise AssertionError("ACCESS EXCLUSIVE waiter did not queue behind snapshot session")

    t0 = time.monotonic()
    try:
        backup_lib.snapshot_and_dump(
            "ssc", "/run/postgresql", dump2, counts2, lock_wait_timeout="2s", on_snapshot=inject_ddl_wait
        )
    except subprocess.CalledProcessError:
        pass
    else:
        raise AssertionError("snapshot_and_dump unexpectedly succeeded under ACCESS EXCLUSIVE lock wait")
    elapsed = time.monotonic() - t0
    assert elapsed < 10.0, f"pg_dump lock-wait-timeout took too long: {elapsed:.1f}s"
    assert locker_done.wait(timeout=5.0), "DDL waiter remained blocked after pg_dump timed out"
    assert not locker_err, locker_err
PY
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.members')" = 3 ] || fail "concurrent write did not land"

step "retention keeps 14 dumps, skips prune on exit 20, preserves prior dumps on failure, and verify.py/install.sh handle 48h staleness"
in_box runuser -u postgres -- bash -c "
  set -euo pipefail
  rm -f /var/backups/ssc-db/local/ssc-db-*.dump /var/backups/ssc-db/local/ssc-db-*.counts /var/backups/ssc-db/local/ssc-db-*.sha256
"
run_backup_service
latest_dump=$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | sort | tail -n 1')
latest_stem=${latest_dump%.dump}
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

# Privilege-only failure (exit 20) preserves the new dump without pruning any of the existing 14 dumps.
in_box runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -d ssc -c "revoke usage on schema ssc from ssc_web"
set +e
in_box bash "$SRC/deploy/backup.sh" >/dev/null 2>&1
noprune_rc=$?
set -e
in_box runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -d ssc -c "grant usage on schema ssc to ssc_web"
[ "$noprune_rc" -eq 20 ] || fail "expected exit 20 for missing schema usage, got $noprune_rc"
[ "$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | wc -l')" = 15 ] || fail "exit 20 unexpectedly pruned prior dumps"
run_backup_service
[ "$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | wc -l')" = 14 ] || fail "follow-up good backup did not prune back to 14"

before_fail=$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | sort | sha256sum')
! in_box env SSC_DB_NAME=ssc_does_not_exist bash "$SRC/deploy/backup.sh" >/dev/null 2>&1 || fail "backup against missing DB succeeded"
after_fail=$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | sort | sha256sum')
[ "$before_fail" = "$after_fail" ] || fail "failed backup altered existing dumps"

# 48h freshness check: manual verify.py fails, install.sh warns without failing, fresh backup recovers.
in_box bash -c 'touch -d "49 hours ago" /var/backups/ssc-db/local/ssc-db-*.dump'
! verify >/dev/null 2>&1 || fail "verify.py did not flag 49h-old backups"
stale_install_out=$(in_box bash "$SRC/deploy/install.sh") || fail "install.sh failed on 49h-old backups"
printf '%s\n' "$stale_install_out" | grep -q '^WARN  backup freshness:' || fail "install.sh did not warn on stale backups: $stale_install_out"
run_backup_service
verify >/dev/null || fail "verify.py failed after fresh backup"
leftover_check=$(in_box runuser -u postgres -- psql -X -At -d postgres -c \
  "select datname from pg_database where datname like 'ssc_restore_check_%'")
[ -z "$leftover_check" ] || fail "leftover scratch DBs: $leftover_check"

step "restore.sh refuses empty cluster (no roles), refuses without --replace, and keeps ssc intact on corrupt or future-migration dumps"
restore_dump=$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | sort | tail -n 1')
[ -n "$restore_dump" ] || fail "no dump available for restore.sh tests"

# 1. Empty PostgreSQL cluster on port 5433 (no roles): must refuse and point to deploy/install.sh.
in_box runuser -u postgres -- bash -c '
  set -euo pipefail
  rm -rf /tmp/empty-pg
  mkdir -p /tmp/empty-pg/data
  initdb -D /tmp/empty-pg/data --encoding=UTF8 --locale=C.UTF-8 >/dev/null
  pg_ctl -D /tmp/empty-pg/data -l /tmp/empty-pg/pg.log -o "-k /tmp/empty-pg -p 5433 -h \"\"" start >/dev/null
'
set +e
empty_out=$(in_box env SSC_DB_SOCKET=/tmp/empty-pg SSC_DB_PORT=5433 bash "$SRC/deploy/restore.sh" "$restore_dump" 2>&1)
empty_rc=$?
set -e
in_box runuser -u postgres -- pg_ctl -D /tmp/empty-pg/data -m immediate stop >/dev/null 2>&1 || true
in_box rm -rf /tmp/empty-pg
[ "$empty_rc" -ne 0 ] || fail "restore.sh succeeded against empty cluster without roles"
printf '%s\n' "$empty_out" | grep -q 'deploy/install.sh' || fail "empty-cluster error did not mention deploy/install.sh: $empty_out"

# 2. Existing ssc without --replace must be refused.
set +e
norep_out=$(in_box bash "$SRC/deploy/restore.sh" "$restore_dump" 2>&1)
norep_rc=$?
set -e
[ "$norep_rc" -ne 0 ] || fail "restore.sh replaced existing ssc without --replace"
printf '%s\n' "$norep_out" | grep -q -- '--replace' || fail "missing --replace hint: $norep_out"

# 3. Corrupt dump (no sibling .sha256 so pg_restore fails) leaves live ssc and PostgREST intact.
in_box bash -c "head -c 512 '$restore_dump' > /root/corrupt.dump && chmod 0600 /root/corrupt.dump"
set +e
in_box bash "$SRC/deploy/restore.sh" /root/corrupt.dump --replace >/dev/null 2>&1
corrupt_rc=$?
set -e
in_box rm -f /root/corrupt.dump
[ "$corrupt_rc" -ne 0 ] || fail "restore.sh succeeded on corrupt dump"
[ "$(in_box systemctl is-active ssc-postgrest)" = active ] || fail "ssc-postgrest stopped after corrupt restore"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.members')" = 3 ] || fail "live ssc altered by corrupt restore"
leftover_stage=$(in_box runuser -u postgres -- psql -X -At -d postgres -c \
  "select datname from pg_database where datname like 'ssc_restore_%' and datname not like 'ssc_restore_check_%'")
[ -z "$leftover_stage" ] || fail "corrupt restore left staging DB: $leftover_stage"

# 4. Dump containing a migration newer than this checkout is refused before swap.
in_box runuser -u postgres -- bash -c "
  set -euo pipefail
  createdb --encoding=UTF8 --locale=C.UTF-8 --template=template0 ssc_future_src
  pg_restore --exit-on-error --single-transaction --dbname=ssc_future_src '$restore_dump'
  psql -X -q -v ON_ERROR_STOP=1 -d ssc_future_src -c \"insert into ssc.schema_migrations (name) values ('0099_future.sql')\"
  pg_dump --format=custom --file=/tmp/future.dump ssc_future_src
  dropdb --force ssc_future_src
"
in_box bash -c "mv /tmp/future.dump /root/future.dump && chown root:root /root/future.dump && chmod 0600 /root/future.dump"
set +e
future_out=$(in_box bash "$SRC/deploy/restore.sh" /root/future.dump --replace 2>&1)
future_rc=$?
set -e
in_box rm -f /root/future.dump
[ "$future_rc" -ne 0 ] || fail "restore.sh accepted dump with future migration"
printf '%s\n' "$future_out" | grep -q '0099_future.sql' || fail "future migration error did not name 0099_future.sql: $future_out"
! printf '%s\n' "$future_out" | grep -q 'migrations are compatible' || fail "incompatible dump claimed migrations are compatible: $future_out"
[ "$(in_box systemctl is-active ssc-postgrest)" = active ] || fail "ssc-postgrest stopped after future-migration refusal"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.members')" = 3 ] || fail "live ssc altered by future-migration refusal"
leftover_stage=$(in_box runuser -u postgres -- psql -X -At -d postgres -c \
  "select datname from pg_database where datname like 'ssc_restore_%' and datname not like 'ssc_restore_check_%'")
[ -z "$leftover_stage" ] || fail "future-migration refusal left staging DB: $leftover_stage"

# 5. Direct SHA-256 comparison rejects tampered dump even when original dump sits in the same folder;
#    tampered .counts, broken privilege invariants, and a function this checkout does not define are refused before
#    swap; flock -n rejects concurrent runs.
restore_stem=${restore_dump%.dump}
in_box bash -c "
  set -euo pipefail
  rm -rf /tmp/restore-neg && mkdir -m 0700 /tmp/restore-neg
  cp '$restore_dump' /tmp/restore-neg/orig.dump
  cp '${restore_stem}.sha256' /tmp/restore-neg/bad.sha256
  cp '$restore_dump' /tmp/restore-neg/bad.dump
  '$SRC/.venv/bin/python' -c 'p=\"/tmp/restore-neg/bad.dump\"; b=bytearray(open(p,\"rb\").read()); b[16]^=0xFF; open(p,\"wb\").write(b)'
  cp '$restore_dump' /tmp/restore-neg/badcounts.dump
  sed 's/^table\tssc\.members\t3$/table\tssc.members\t99/' '${restore_stem}.counts' > /tmp/restore-neg/badcounts.counts
"
set +e
sha_neg_out=$(in_box bash "$SRC/deploy/restore.sh" /tmp/restore-neg/bad.dump --replace 2>&1)
sha_neg_rc=$?
counts_neg_out=$(in_box bash "$SRC/deploy/restore.sh" /tmp/restore-neg/badcounts.dump --replace 2>&1)
counts_neg_rc=$?
set -e
in_box rm -rf /tmp/restore-neg
[ "$sha_neg_rc" -ne 0 ] || fail "restore.sh accepted tampered dump via filename-only .sha256"
printf '%s\n' "$sha_neg_out" | grep -q 'checksum mismatch' || fail "expected checksum mismatch: $sha_neg_out"
[ "$counts_neg_rc" -ne 0 ] || fail "restore.sh accepted tampered .counts"
printf '%s\n' "$counts_neg_out" | grep -q 'ssc.members: expected 99, got 3' || fail "expected count mismatch: $counts_neg_out"

refuse_dump_after() { # refuse_dump_after <sql run before the dump> <what restore.sh must say>
  in_box runuser -u postgres -- bash -c "
    set -euo pipefail
    createdb --encoding=UTF8 --locale=C.UTF-8 --template=template0 ssc_bad_src
    pg_restore --exit-on-error --single-transaction --dbname=ssc_bad_src '$restore_dump'
    psql -X -q -v ON_ERROR_STOP=1 -d ssc_bad_src -c '$1'
    pg_dump --format=custom --file=/tmp/bad.dump ssc_bad_src
    dropdb --force ssc_bad_src
  "
  ! bad_out=$(in_box bash "$SRC/deploy/restore.sh" /tmp/bad.dump --replace 2>&1) || fail "restore.sh accepted a dump after: $1"
  in_box rm -f /tmp/bad.dump
  grep -qF "$2" <<<"$bad_out" || fail "restore.sh did not say '$2': $bad_out"
}
refuse_dump_after 'grant select on ssc.members to ssc_web' 'unexpected table privilege SELECT for ssc_web'
refuse_dump_after 'create function ssc.web_newer() returns int return 1' 'no file in functions/ defines ssc.web_newer()'

# Concurrent restore.sh fails immediately under flock -n (root-owned lock under /run/ssc-db).
in_box bash -c '
  set -euo pipefail
  install -d -m 0700 -o root -g root /run/ssc-db
  exec 9>/run/ssc-db/restore.lock
  flock 9
  set +e
  out=$(bash /opt/ssc-db/deploy/restore.sh "'"$restore_dump"'" --replace 2>&1)
  rc=$?
  set -e
  [ "$rc" -ne 0 ]
  printf "%s\n" "$out" | grep -q "already in progress"
' || fail "flock -n did not reject concurrent restore.sh"

step "restore.sh rollback restores ssc and PostgREST on swap failure, and reports swap on post-swap install.sh failure"
# Add a 4th member after the dump so pre-restore live DB (4 members) is distinguishable from restored ssc (3 members).
in_box runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -d ssc \
  -c "select ssc.ax_register_member('U0SYNTH04', 'four@example.com', 'Four', 'U0SYNTH01')" >/dev/null
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.sessions')" = 1 ] || fail "expected 1 pre-restore session"

# Inject a failure during the atomic rename transaction (after PostgREST is stopped and connections are blocked).
# Also record ssc.sessions row count inside the staging DB right before the rename so moving TRUNCATE
# after the swap causes this test to fail deterministically.
docker exec -i "$BOX" bash -c 'mkdir -p /tmp/fail-swap && cat > /tmp/fail-swap/runuser && chmod 0755 /tmp/fail-swap/runuser' <<'EOF'
#!/bin/sh
# Intercept the stdin-driven rename transaction (psql call with no -c or -f flag); pass all other calls through.
is_psql=0
has_c=0
for arg in "$@"; do
  [ "$arg" = "psql" ] && is_psql=1
  [ "$arg" = "-c" ] || [ "$arg" = "-f" ] && has_c=1
done
if [ "$is_psql" = 1 ] && [ "$has_c" = 0 ]; then
  stage_db=$(/usr/sbin/runuser -u postgres -- /usr/bin/psql -X -q -At -d postgres \
    -c "select datname from pg_database where datname like 'ssc_restore_%' and datname not like 'ssc_restore_check_%' limit 1")
  /usr/sbin/runuser -u postgres -- /usr/bin/psql -X -q -At -d "$stage_db" \
    -c "select count(*) from ssc.sessions" > /tmp/fail-swap/stage_sessions
  echo "injected rename transaction failure" >&2
  exit 1
fi
exec /usr/sbin/runuser "$@"
EOF
set +e
swapfail_out=$(in_box env PATH=/tmp/fail-swap:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin bash "$SRC/deploy/restore.sh" "$restore_dump" --replace 2>&1)
swapfail_rc=$?
set -e
stage_sessions_before_swap=$(in_box cat /tmp/fail-swap/stage_sessions 2>/dev/null || echo missing)
in_box rm -rf /tmp/fail-swap
[ "$swapfail_rc" -ne 0 ] || fail "injected swap failure did not fail restore.sh"
[ "$stage_sessions_before_swap" = 0 ] || fail "ssc.sessions was not truncated on staging BEFORE swap (got $stage_sessions_before_swap)"
printf '%s\n' "$swapfail_out" | grep -q 'swapped=0' || fail "swap failure did not report swapped=0: $swapfail_out"
[ "$(in_box systemctl is-active ssc-postgrest)" = active ] || fail "cleanup did not restart ssc-postgrest after failed swap"
[ "$(in_box runuser -u postgres -- psql -X -At -d postgres -c "select datallowconn from pg_database where datname = 'ssc'")" = t ] \
  || fail "cleanup did not re-enable connections on ssc after failed swap"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.members')" = 4 ] || fail "failed swap altered live ssc"
[ -z "$(in_box runuser -u postgres -- psql -X -At -d postgres -c "select datname from pg_database where datname like 'ssc_old_%'")" ] \
  || fail "failed swap left ssc_old_ behind"
[ -z "$(in_box runuser -u postgres -- psql -X -At -d postgres -c "select datname from pg_database where datname like 'ssc_restore_%' and datname not like 'ssc_restore_check_%'")" ] \
  || fail "failed swap left staging DB behind"

# Inject an install.sh failure AFTER swap completes (fail systemctl start ssc-postgrest):
# output must announce the swap and ssc_old_*, and restored ssc must already have 0 sessions.
docker exec -i "$BOX" bash -c 'mkdir -p /tmp/fail-postswap && cat > /tmp/fail-postswap/systemctl && chmod 0755 /tmp/fail-postswap/systemctl' <<'EOF'
#!/bin/sh
if [ "$1" = "start" ] && [ "$2" = "ssc-postgrest.service" ]; then
  echo "injected post-swap PostgREST start failure" >&2
  exit 1
fi
exec /usr/bin/systemctl "$@"
EOF
set +e
postfail_out=$(in_box env PATH=/tmp/fail-postswap:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin bash "$SRC/deploy/restore.sh" "$restore_dump" --replace 2>&1)
postfail_rc=$?
set -e
in_box rm -rf /tmp/fail-postswap
[ "$postfail_rc" -ne 0 ] || fail "injected post-swap install.sh failure did not fail restore.sh"
printf '%s\n' "$postfail_out" | grep -q 'restore: swapped ssc -> ssc_old_' || fail "post-swap failure did not announce swap: $postfail_out"
printf '%s\n' "$postfail_out" | grep -q 'swapped=1' || fail "post-swap abort summary did not report swapped=1: $postfail_out"
printf '%s\n' "$postfail_out" | grep -q 'preserved old DBs: ssc_old_' || fail "post-swap abort summary did not list ssc_old_*: $postfail_out"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.members')" = 3 ] || fail "post-swap ssc member count mismatch"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.sessions')" = 0 ] || fail "sessions were not truncated BEFORE swap"
old_db=$(in_box runuser -u postgres -- psql -X -At -d postgres -c \
  "select datname from pg_database where datname like 'ssc_old_%' order by datname desc limit 1")
[ -n "$old_db" ] || fail "post-swap did not preserve ssc_old_<ts>"
[ "$(in_box runuser -u postgres -- psql -X -At -d postgres -c "select datallowconn from pg_database where datname = '$old_db'")" = t ] \
  || fail "$old_db does not allow connections"
[ "$(in_box runuser -u postgres -- psql -X -At -d "$old_db" -c 'select count(*) from ssc.members')" = 4 ] || fail "$old_db does not hold pre-restore 4 members"
# Recover cleanly with install.sh and confirm PostgREST + verify.py pass.
in_box bash "$SRC/deploy/install.sh" >/dev/null || fail "install.sh recovery after post-swap failure failed"
verify >/dev/null || fail "verify.py failed after post-swap install.sh recovery"

step "restore.sh --replace swaps via staging DB, preserves ssc_old_<ts>, truncates ssc.sessions, and upgrades older dumps"
# Normal --replace with an already-existing ssc_old_* must list all preserved ssc_old_* DBs.
restore_out=$(in_box bash "$SRC/deploy/restore.sh" "$restore_dump" --replace) || fail "restore.sh --replace failed"
printf '%s\n' "$restore_out" | grep -q 'restore: swapped ssc -> ssc_old_' || fail "restore output missing swap line: $restore_out"
printf '%s\n' "$restore_out" | grep -q 'preserved previous database(s): ssc_old_' || fail "restore output missing ssc_old_* list: $restore_out"
[ "$(in_box runuser -u postgres -- psql -X -At -d postgres -c "select count(*) from pg_database where datname like 'ssc_old_%'")" = 2 ] \
  || fail "expected 2 preserved ssc_old_* DBs"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.members')" = 3 ] || fail "restored ssc does not hold dumped 3 members"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.sessions')" = 0 ] || fail "restore.sh did not truncate ssc.sessions"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'show server_encoding')" = UTF8 ] || fail "restored ssc is not UTF8"
[ "$(in_box runuser -u postgres -- psql -X -At -d postgres -c "select datcollate from pg_database where datname = 'ssc'")" = "C.UTF-8" ] || fail "restored ssc is not C.UTF-8"
in_box runuser -u postgres -- "$SRC/.venv/bin/python" "$SRC/deploy/backup_lib.py" verify-privileges --database ssc >/dev/null \
  || fail "restored ssc failed privilege invariants"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c "select ssc.ax_register_member('U0SYNTH05', 'five@example.com', 'Five', 'U0SYNTH01')")" = created ] \
  || fail "sequence did not continue after restore"
verify >/dev/null || fail "verify.py failed after restore.sh --replace"
in_box bash "$SRC/deploy/install.sh" >/dev/null || fail "follow-up install.sh failed after restore"

# Older dump (0002-only, with sibling .counts and .sha256): restore-check.sh must pass (no false exit 20
# from missing 0003 role ssc_tcad), and restore.sh --replace must give it the new tables and functions.
in_box runuser -u postgres -- bash -c "
  set -euo pipefail
  createdb --encoding=UTF8 --locale=C.UTF-8 --template=template0 ssc_older_0002
  psql -X -q -v ON_ERROR_STOP=1 -d ssc_older_0002 -c 'create schema if not exists ssc; create table ssc.schema_migrations (name text primary key, applied_at timestamptz not null default now()); revoke all on ssc.schema_migrations from public;'
  psql -X -q -v ON_ERROR_STOP=1 -d ssc_older_0002 -f '$SRC/migrations/0001_members.sql'
  psql -X -q -v ON_ERROR_STOP=1 -d ssc_older_0002 -f '$SRC/migrations/0002_no_default_function_execute.sql'
  psql -X -q -v ON_ERROR_STOP=1 -d ssc_older_0002 -c \"insert into ssc.schema_migrations (name) values ('0001_members.sql'), ('0002_no_default_function_execute.sql')\"
  psql -X -q -v ON_ERROR_STOP=1 -d ssc_older_0002 -c \"select ssc.ax_register_member('U0OLD02', 'old02@example.com', 'Old Two', 'test')\" >/dev/null
  rm -rf /tmp/older-0002 && mkdir -m 0700 /tmp/older-0002
  '$SRC/.venv/bin/python' '$SRC/deploy/backup_lib.py' snapshot-dump \
    --database ssc_older_0002 --socket /run/postgresql \
    --dump /tmp/older-0002/ssc-db-20261227T030000Z.dump \
    --manifest /tmp/older-0002/ssc-db-20261227T030000Z.counts >/dev/null
  (cd /tmp/older-0002 && sha256sum ssc-db-20261227T030000Z.dump > ssc-db-20261227T030000Z.sha256)
  dropdb --force ssc_older_0002
"
in_box bash "$SRC/deploy/restore-check.sh" /tmp/older-0002/ssc-db-20261227T030000Z.dump >/dev/null \
  || fail "restore-check.sh failed on 0002-only dump"
in_box bash "$SRC/deploy/restore.sh" /tmp/older-0002/ssc-db-20261227T030000Z.dump --replace >/dev/null \
  || fail "restore.sh failed on 0002-only dump"
in_box rm -rf /tmp/older-0002
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.members')" = 1 ] || fail "0002 dump member count mismatch"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c "select count(*) from ssc.schema_migrations where name = '0003_machine_reservations.sql'")" = 1 ] \
  || fail "0002 dump did not apply pending migration 0003"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c "select count(*) from ssc.resources where machine_id = 'pc'")" = 7 ] \
  || fail "0002 dump upgrade did not seed pc resources"
in_box runuser -u postgres -- "$SRC/.venv/bin/python" "$SRC/deploy/backup_lib.py" verify-privileges --database ssc >/dev/null \
  || fail "upgraded 0002 dump failed privilege invariants"

# The runner on that database: another run changes nothing in it, and after one changed line in functions/ only
# that line of that function differs.
dump_ssc() { in_box runuser -u postgres -- pg_dump --restrict-key=test ssc; }
upgraded=$(dump_ssc)
grep -q '^CREATE TABLE ssc.takeovers' <<<"$upgraded" || fail "0002 dump upgrade made no table takeovers"
grep -q '^CREATE FUNCTION ssc.tcad_sync' <<<"$upgraded" || fail "0002 dump upgrade made no function tcad_sync"
in_box bash "$SRC/deploy/install.sh" >/dev/null || fail "install.sh failed after the 0002 dump upgrade"
[ "$upgraded" = "$(dump_ssc)" ] || fail "another run of the migration runner changed the database"
in_box sed -i "s/interval '90 days'/interval '91 days'/" "$SRC/functions/requests.sql"
in_box bash "$SRC/deploy/install.sh" >/dev/null || fail "install.sh failed after a changed function file"
in_box sed -i "s/interval '91 days'/interval '90 days'/" "$SRC/functions/requests.sql"
edited=$(dump_ssc)
changed=$(diff <(echo "$upgraded") <(echo "$edited") || true)
[ "$(grep '^>' <<<"$changed")" = ">     select id from ssc.requests where started_at < now() - interval '91 days'" ] \
  && [ "$(grep -c '^<' <<<"$changed")" = 1 ] || fail "one changed line in functions/ changed this: $changed"

# Older dump (0001-only, owned 0600 root:root in /root, no sibling .sha256/.counts): announces skipped checks and upgrades through 0003 before swap.
in_box runuser -u postgres -- bash -c "
  set -euo pipefail
  createdb --encoding=UTF8 --locale=C.UTF-8 --template=template0 ssc_older_src
  psql -X -q -v ON_ERROR_STOP=1 -d ssc_older_src -c 'create schema if not exists ssc; create table ssc.schema_migrations (name text primary key, applied_at timestamptz not null default now()); revoke all on ssc.schema_migrations from public;'
  psql -X -q -v ON_ERROR_STOP=1 -d ssc_older_src -f '$SRC/migrations/0001_members.sql'
  psql -X -q -v ON_ERROR_STOP=1 -d ssc_older_src -c \"insert into ssc.schema_migrations (name) values ('0001_members.sql')\"
  psql -X -q -v ON_ERROR_STOP=1 -d ssc_older_src -c \"select ssc.ax_register_member('U0OLD01', 'old@example.com', 'Old', 'test')\" >/dev/null
  pg_dump --format=custom --file=/tmp/older-0001.dump ssc_older_src
  dropdb --force ssc_older_src
"
in_box bash -c "mv /tmp/older-0001.dump /root/older-0001.dump && chown root:root /root/older-0001.dump && chmod 0600 /root/older-0001.dump"
older_out=$(in_box bash "$SRC/deploy/restore.sh" /root/older-0001.dump --replace) || fail "restore.sh failed on older 0001-only dump"
printf '%s\n' "$older_out" | grep -q 'skipping checksum verification' || fail "missing skipped checksum note: $older_out"
printf '%s\n' "$older_out" | grep -q 'skipping manifest row-count verification' || fail "missing skipped counts note: $older_out"
in_box rm -f /root/older-0001.dump
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.members')" = 1 ] || fail "older dump member count mismatch"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c "select count(*) from ssc.schema_migrations where name = '0002_no_default_function_execute.sql'")" = 1 ] \
  || fail "older dump did not apply pending migration 0002"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c "select count(*) from ssc.schema_migrations where name = '0003_machine_reservations.sql'")" = 1 ] \
  || fail "older dump did not apply pending migration 0003"
in_box runuser -u postgres -- "$SRC/.venv/bin/python" "$SRC/deploy/backup_lib.py" verify-privileges --database ssc >/dev/null \
  || fail "upgraded older dump failed privilege invariants"
leftover_stage=$(in_box runuser -u postgres -- psql -X -At -d postgres -c \
  "select datname from pg_database where datname like 'ssc_restore_%' and datname not like 'ssc_restore_check_%'")
[ -z "$leftover_stage" ] || fail "restore left staging DBs: $leftover_stage"
in_box runuser -u postgres -- bash -c "
  set -euo pipefail
  for db in \$(psql -X -At -d postgres -c \"select datname from pg_database where datname like 'ssc_old_%'\"); do
    dropdb --force \"\$db\"
  done
"

step "encrypted export logs skip when no cert is installed, rejects broken cert without hiding exit 20 or leaving .tmp"
[ "$(in_box stat -c '%a %U:%G' /var/backups/ssc-db)" = "755 root:root" ] || fail "bad mode/owner on /var/backups/ssc-db"
[ "$(in_box stat -c '%a %U:%G' /var/backups/ssc-db/export)" = "2750 postgres:ssc-backup" ] || fail "bad mode/owner on /var/backups/ssc-db/export"
[ "$(in_box stat -c '%a %U:%G' /etc/ssh/sshd_config.d)" = "700 root:root" ] || fail "bad mode/owner on /etc/ssh/sshd_config.d"
if in_box bash -c 'id -nG postgres | tr " " "\n" | grep -qx ssc-backup'; then fail "postgres must not be in group ssc-backup"; fi
exported() { in_box find /var/backups/ssc-db/export -type f ! -path '*/files/removed'; }
[ -z "$(exported)" ] || fail "export/ is not empty without recipient cert"
nocert_out=$(in_box bash "$SRC/deploy/backup.sh" 2>&1) || fail "backup.sh failed without recipient cert: $nocert_out"
printf '%s\n' "$nocert_out" | grep -q 'skipping encrypted export' || fail "backup.sh did not note skipped export: $nocert_out"
in_box bash -c 'printf "not-a-cert\n" > /etc/ssc-db/backup-recipient.crt && chmod 0644 /etc/ssc-db/backup-recipient.crt'
if in_box bash "$SRC/deploy/backup.sh" >/dev/null 2>&1; then fail "backup.sh accepted a broken recipient cert"; fi
[ -z "$(exported)" ] || fail "broken cert left files or .tmp in export/"
# Broken cert must not mask exit code 20 on privilege-only drift.
in_box runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -d ssc -c "grant execute on function ssc.web_logout(bytea) to public"
set +e
in_box bash "$SRC/deploy/backup.sh" >/dev/null 2>&1
broken_priv_rc=$?
set -e
in_box runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -d ssc -c "revoke execute on function ssc.web_logout(bytea) from public"
[ "$broken_priv_rc" -eq 20 ] || fail "broken cert masked exit code 20 (got $broken_priv_rc)"
in_box rm -f /etc/ssc-db/backup-recipient.crt

step "GCM DER encrypted export, 0640 setgid permissions, sshd rollback/reload, SFTP chroot boundary, and verified stdin restore"
# Seed clean synthetic members + session so we verify no plaintext email leaks and stdin restore truncates sessions.
docker exec -i "$BOX" runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -d ssc <<'SQL'
select ssc._change_members(null, 'test', '[{"slack_user_id": "U0EXP01", "email": "export.one@example.com", "display_name": "Export One", "role": "superadmin"}]');
select ssc.ax_register_member('U0EXP02', 'export.two@example.com', 'Export Two', 'U0EXP01');
select ssc.web_login('export.one@example.com', 'sub-exp-1', decode(repeat('22', 32), 'hex'), '7 days');
SQL
# Generate synthetic RSA-3072 recipient cert + a second wrong keypair; install ONLY public cert on the machine.
in_box bash -c '
  set -euo pipefail
  rm -rf /tmp/cms-keys && mkdir -m 0700 /tmp/cms-keys
  openssl req -x509 -newkey rsa:3072 -nodes -days 7 -subj "/CN=ssc-backup-test" \
    -keyout /tmp/cms-keys/backup.key -out /tmp/cms-keys/backup.crt >/dev/null 2>&1
  openssl req -x509 -newkey rsa:3072 -nodes -days 7 -subj "/CN=ssc-backup-wrong" \
    -keyout /tmp/cms-keys/wrong.key -out /tmp/cms-keys/wrong.crt >/dev/null 2>&1
  install -m 0644 -o root -g root /tmp/cms-keys/backup.crt /etc/ssc-db/backup-recipient.crt
'
run_backup_service
latest_local=$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | sort | tail -n 1')
latest_cms=$(in_box bash -c 'ls -1 /var/backups/ssc-db/export/ssc-db-*.dump.cms | sort | tail -n 1')
[ -n "$latest_cms" ] || fail "backup service produced no encrypted export"
for f in "$latest_cms" "${latest_cms}.sha256"; do
  [ "$(in_box stat -c '%a %U:%G' "$f")" = "640 postgres:ssc-backup" ] || fail "bad mode/owner on $f"
done
in_box bash -c "cd /var/backups/ssc-db/export && sha256sum -c --quiet '$(basename "${latest_cms}.sha256")'" \
  || fail "export .sha256 check failed"
if in_box grep -a -q 'export.one@example.com' "$latest_cms"; then fail "plaintext email found in encrypted export!"; fi

# Injected sha256sum failure inside export_encrypted_copy must fail backup.sh and leave no new export or .tmp files.
docker exec -i "$BOX" bash -c 'mkdir -p /tmp/bad-exp-sha && cat > /tmp/bad-exp-sha/sha256sum && chmod 0755 /tmp/bad-exp-sha/sha256sum' <<'EOF'
#!/bin/sh
for arg in "$@"; do
  case "$arg" in
    *.dump.cms.*.tmp)
      echo "injected export sha256sum failure" >&2
      exit 1
      ;;
  esac
done
exec /usr/bin/sha256sum "$@"
EOF
exp_before_sha_fail=$(in_box bash -c 'ls -1 /var/backups/ssc-db/export/ssc-db-*.dump.cms | wc -l')
if in_box runuser -u postgres -- env PATH=/tmp/bad-exp-sha:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin bash "$SRC/deploy/backup.sh" >/dev/null 2>&1; then
  in_box rm -rf /tmp/bad-exp-sha
  fail "backup.sh exited 0 despite export sha256sum failure"
fi
in_box rm -rf /tmp/bad-exp-sha
[ "$(in_box bash -c 'ls -1 /var/backups/ssc-db/export/ssc-db-*.dump.cms | wc -l')" = "$exp_before_sha_fail" ] \
  || fail "failed export sha256sum left a new .dump.cms in export/"
[ "$(in_box bash -c 'ls -1 /var/backups/ssc-db/export/ssc-db-*.dump.cms.sha256 | wc -l')" = "$exp_before_sha_fail" ] \
  || fail "failed export sha256sum left a new .sha256 in export/"
[ -z "$(in_box bash -c 'ls -1a /var/backups/ssc-db/export/.*.tmp 2>/dev/null || true')" ] \
  || fail "failed export sha256sum left .tmp files in export/"

# Privilege-only failure (exit 20) still writes encrypted export without pruning existing exports.
in_box runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -d ssc -c "grant execute on function ssc.web_logout(bytea) to public"
exp_before=$(in_box bash -c 'ls -1 /var/backups/ssc-db/export/ssc-db-*.dump.cms | wc -l')
set +e
in_box bash "$SRC/deploy/backup.sh" >/dev/null 2>&1
exp_priv_rc=$?
set -e
in_box runuser -u postgres -- psql -X -q -v ON_ERROR_STOP=1 -d ssc -c "revoke execute on function ssc.web_logout(bytea) from public"
[ "$exp_priv_rc" -eq 20 ] || fail "expected exit 20 for privilege drift with export cert, got $exp_priv_rc"
exp_after=$(in_box bash -c 'ls -1 /var/backups/ssc-db/export/ssc-db-*.dump.cms | wc -l')
[ "$exp_after" -eq $((exp_before + 1)) ] || fail "exit 20 did not preserve encrypted export copy"

# Export retention keeps 14 encrypted exports.
in_box runuser -u postgres -- bash -c "
  set -euo pipefail
  rm -f /var/backups/ssc-db/export/ssc-db-*.dump.cms /var/backups/ssc-db/export/ssc-db-*.dump.cms.sha256
  for day in \$(seq -w 1 14); do
    s=ssc-db-202601\${day}T030000Z
    cp '$latest_local' /var/backups/ssc-db/export/\${s}.dump.cms
    chmod 0640 /var/backups/ssc-db/export/\${s}.dump.cms
    printf '00  %s.dump.cms\n' \"\$s\" > /var/backups/ssc-db/export/\${s}.dump.cms.sha256
    chmod 0640 /var/backups/ssc-db/export/\${s}.dump.cms.sha256
  done
"
run_backup_service
[ "$(in_box bash -c 'ls -1 /var/backups/ssc-db/export/ssc-db-*.dump.cms | wc -l')" = 14 ] || fail "export retention did not keep 14"
if in_box test -e /var/backups/ssc-db/export/ssc-db-20260101T030000Z.dump.cms; then fail "oldest export was not pruned"; fi
latest_local=$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | sort | tail -n 1')
latest_cms=$(in_box bash -c 'ls -1 /var/backups/ssc-db/export/ssc-db-*.dump.cms | sort | tail -n 1')

# Install openssh-server, verify deferred sshd reload recovery (SSHD_RELOAD_PENDING), and verify sshd -t rollback.
in_box bash -c '
  set -euo pipefail
  dnf -q -y install openssh-server openssh-clients >/dev/null
  ssh-keygen -A >/dev/null 2>&1
  systemctl start sshd
'
sshd_d_mode_before=$(in_box stat -c '%a %U:%G' /etc/ssh/sshd_config.d)
[ "$sshd_d_mode_before" = "700 root:root" ] || fail "unexpected sshd_config.d mode after openssh-server install: $sshd_d_mode_before"
# Fail the deferred reload once and verify SSHD_RELOAD_PENDING causes the next install.sh to reload sshd.
docker exec -i "$BOX" bash -c 'mkdir -p /tmp/sshd-fault && cat > /tmp/sshd-fault/systemctl && chmod 0755 /tmp/sshd-fault/systemctl' <<'EOF'
#!/bin/sh
if [ "$1" = "reload" ] && [ "$2" = "sshd" ]; then
  if [ ! -e /tmp/sshd-fault/failed_once ]; then
    touch /tmp/sshd-fault/failed_once
    exit 1
  fi
  touch /tmp/sshd-fault/reloaded
fi
exec /usr/bin/systemctl "$@"
EOF
if in_box env PATH=/tmp/sshd-fault:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin bash "$SRC/deploy/install.sh" >/dev/null 2>&1; then
  fail "injected sshd reload fault did not stop install.sh"
fi
in_box test -e /tmp/sshd-fault/failed_once || fail "install.sh did not attempt deferred sshd reload"
in_box test -e /etc/ssc-db/sshd-reload-pending || fail "sshd-reload-pending marker was cleared despite failed reload"
in_box env PATH=/tmp/sshd-fault:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin bash "$SRC/deploy/install.sh" >/dev/null \
  || fail "follow-up install.sh did not recover deferred sshd reload"
in_box test -e /tmp/sshd-fault/reloaded || fail "follow-up install.sh skipped deferred sshd reload"
if in_box test -e /etc/ssc-db/sshd-reload-pending; then fail "sshd-reload-pending marker remained after successful reload"; fi
in_box rm -rf /tmp/sshd-fault

# Verify sshd -t rollback: (a) existing good config restored, (b) absent prior config removed.
in_box cp -p "$SRC/deploy/50-ssc-backup.conf" /tmp/good-50-ssc-backup.conf
good_conf_sha=$(in_box sha256sum /tmp/good-50-ssc-backup.conf | awk '{print $1}')
in_box bash -c "printf 'BogusInvalidDirective yes\n' >> '$SRC/deploy/50-ssc-backup.conf'"
if in_box bash "$SRC/deploy/install.sh" >/dev/null 2>&1; then fail "install.sh accepted invalid sshd config"; fi
[ "$(in_box sha256sum /etc/ssh/sshd_config.d/50-ssc-backup.conf | awk '{print $1}')" = "$good_conf_sha" ] \
  || fail "install.sh did not restore previous 50-ssc-backup.conf on sshd -t failure"
in_box sshd -t || fail "sshd -t failed after config rollback (existing)"
in_box rm -f /etc/ssh/sshd_config.d/50-ssc-backup.conf
if in_box bash "$SRC/deploy/install.sh" >/dev/null 2>&1; then fail "install.sh accepted invalid sshd config (fresh)"; fi
if in_box test -e /etc/ssh/sshd_config.d/50-ssc-backup.conf; then fail "install.sh left invalid 50-ssc-backup.conf behind on fresh sshd -t failure"; fi
in_box sshd -t || fail "sshd -t failed after config rollback (fresh)"
in_box mv /tmp/good-50-ssc-backup.conf "$SRC/deploy/50-ssc-backup.conf"
in_box bash "$SRC/deploy/install.sh" >/dev/null || fail "install.sh failed after restoring valid 50-ssc-backup.conf"
[ "$(in_box stat -c '%a %U:%G' /etc/ssh/sshd_config.d)" = "$sshd_d_mode_before" ] || fail "install.sh changed /etc/ssh/sshd_config.d mode"
sshd_effective=$(in_box sshd -T -C user=ssc-backup,host=localhost,addr=127.0.0.1)
for want in "disableforwarding yes" "allowagentforwarding no" "x11forwarding no" "permittty no" "passwordauthentication no" "chrootdirectory /var/backups/ssc-db" "forcecommand internal-sftp -R"; do
  printf '%s\n' "$sshd_effective" | grep -qx "$want" || fail "sshd -T missing '$want' for ssc-backup"
done

# Issue #12: both install.sh and verify.py must fail when sshd ignores 50-ssc-backup.conf
# (missing Include line in /etc/ssh/sshd_config or earlier Match block overriding a directive).
in_box cp -p /etc/ssh/sshd_config /tmp/sshd_config.orig
in_box sed -i '/^[[:space:]]*[Ii]nclude[[:space:]].*sshd_config\.d/d' /etc/ssh/sshd_config
if in_box bash "$SRC/deploy/install.sh" >/dev/null 2>&1; then
  in_box mv /tmp/sshd_config.orig /etc/ssh/sshd_config
  fail "install.sh passed even though /etc/ssh/sshd_config dropped Include sshd_config.d"
fi
if verify >/dev/null 2>&1; then
  in_box mv /tmp/sshd_config.orig /etc/ssh/sshd_config
  fail "verify.py passed even though /etc/ssh/sshd_config dropped Include sshd_config.d"
fi
in_box mv /tmp/sshd_config.orig /etc/ssh/sshd_config

in_box bash -c 'printf "Match User ssc-backup\n    AllowAgentForwarding yes\n" > /etc/ssh/sshd_config.d/00-shadow-test.conf && chmod 0644 /etc/ssh/sshd_config.d/00-shadow-test.conf'
if in_box bash "$SRC/deploy/install.sh" >/dev/null 2>&1; then
  in_box rm -f /etc/ssh/sshd_config.d/00-shadow-test.conf
  fail "install.sh passed even though earlier Match overrode AllowAgentForwarding"
fi
if verify >/dev/null 2>&1; then
  in_box rm -f /etc/ssh/sshd_config.d/00-shadow-test.conf
  fail "verify.py passed even though earlier Match overrode AllowAgentForwarding"
fi
in_box rm -f /etc/ssh/sshd_config.d/00-shadow-test.conf
in_box bash "$SRC/deploy/install.sh" >/dev/null || fail "install.sh failed after restoring sshd Include"
verify >/dev/null || fail "verify.py failed after restoring sshd Include"
in_box timeout 60 systemctl start ssc-db-verify.service || fail "the daily check failed where sshd runs"

# Live sshd SFTP chroot test (positive /export get + 8 negative checks using explicit if-then-exit assertions).
docker exec -i "$BOX" bash -s -- "$(basename "$latest_cms")" "$(basename "$latest_local")" <<'EOF'
set -euo pipefail
cms_base=$1
local_base=$2
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
ssh-keygen -q -t ed25519 -N "" -f "$work/pull_key"
install -m 0644 -o root -g root "$work/pull_key.pub" /etc/ssh/authorized_keys/ssc-backup
SSH_OPTS="-i $work/pull_key -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes -o IdentitiesOnly=yes"

printf 'ls /export\n' | sftp $SSH_OPTS -b - ssc-backup@127.0.0.1 2>/dev/null | grep -q "$cms_base"
printf 'get /export/%s %s/got.cms\nget /export/%s.sha256 %s/got.sha256\n' "$cms_base" "$work" "$cms_base" "$work" \
  | sftp $SSH_OPTS -b - ssc-backup@127.0.0.1 >/dev/null 2>&1
[ "$(sha256sum "$work/got.cms" | awk '{print $1}')" = "$(sha256sum "/var/backups/ssc-db/export/$cms_base" | awk '{print $1}')" ]
[ "$(sha256sum "$work/got.sha256" | awk '{print $1}')" = "$(sha256sum "/var/backups/ssc-db/export/${cms_base}.sha256" | awk '{print $1}')" ]

if printf 'ls /local\n' | sftp $SSH_OPTS -b - ssc-backup@127.0.0.1 >/dev/null 2>&1; then
  printf 'FAIL: sftp ls /local succeeded\n' >&2; exit 1
fi
if printf 'get /local/%s %s/stolen.dump\n' "$local_base" "$work" | sftp $SSH_OPTS -b - ssc-backup@127.0.0.1 >/dev/null 2>&1; then
  printf 'FAIL: sftp get /local succeeded\n' >&2; exit 1
fi
printf 'bad\n' > "$work/up.txt"
if printf 'put %s/up.txt /export/up.txt\n' "$work" | sftp $SSH_OPTS -b - ssc-backup@127.0.0.1 >/dev/null 2>&1; then
  printf 'FAIL: sftp put /export succeeded\n' >&2; exit 1
fi
if printf 'rm /export/%s\n' "$cms_base" | sftp $SSH_OPTS -b - ssc-backup@127.0.0.1 >/dev/null 2>&1; then
  printf 'FAIL: sftp rm /export succeeded\n' >&2; exit 1
fi
if printf 'get /etc/passwd %s/passwd\n' "$work" | sftp $SSH_OPTS -b - ssc-backup@127.0.0.1 >/dev/null 2>&1; then
  printf 'FAIL: sftp get /etc/passwd succeeded\n' >&2; exit 1
fi
if ssh $SSH_OPTS ssc-backup@127.0.0.1 "id" >/dev/null 2>&1; then
  printf 'FAIL: ssh remote command succeeded\n' >&2; exit 1
fi

ssh $SSH_OPTS -N -L 127.0.0.1:13000:127.0.0.1:22 ssc-backup@127.0.0.1 2>"$work/fwd.err" &
fwd_pid=$!
sleep 1
banner=$(timeout 2 bash -c 'exec 3<>/dev/tcp/127.0.0.1/13000 && head -c 20 <&3' 2>/dev/null || true)
kill "$fwd_pid" 2>/dev/null || true
wait "$fwd_pid" 2>/dev/null || true
[ -z "$banner" ]
grep -qi 'administratively prohibited' "$work/fwd.err" || journalctl -u sshd --no-pager -n 20 | grep -qi 'refused local port forward'
if ssh $SSH_OPTS -N -R 127.0.0.1:13001:127.0.0.1:22 -o ExitOnForwardFailure=yes ssc-backup@127.0.0.1 >/dev/null 2>&1; then
  printf 'FAIL: ssh remote port forward succeeded\n' >&2; exit 1
fi
EOF

# Decrypt offline with -recip + -inkey, verify SHA-256 + wrong-key/1-bit-tamper rejection, and test restore.sh - --sha256.
docker exec -i "$BOX" bash -s -- "$latest_cms" "$latest_local" "$SRC" <<'EOF'
set -euo pipefail
cms=$1
local_dump=$2
src=$3
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

openssl cms -decrypt -binary -inform DER \
  -recip /tmp/cms-keys/backup.crt -inkey /tmp/cms-keys/backup.key \
  -in "$cms" -out "$work/plain.dump"
plain_sha=$(sha256sum "$work/plain.dump" | awk '{print $1}')
[ "$plain_sha" = "$(sha256sum "$local_dump" | awk '{print $1}')" ]

# Wrong key (both wrong cert and right cert + wrong key) must fail.
if openssl cms -decrypt -binary -inform DER \
  -recip /tmp/cms-keys/wrong.crt -inkey /tmp/cms-keys/wrong.key \
  -in "$cms" -out "$work/bad1.dump" >/dev/null 2>&1; then
  printf 'FAIL: wrong cert+key decrypted CMS\n' >&2; exit 1
fi
if openssl cms -decrypt -binary -inform DER \
  -recip /tmp/cms-keys/backup.crt -inkey /tmp/cms-keys/wrong.key \
  -in "$cms" -out "$work/bad2.dump" >/dev/null 2>&1; then
  printf 'FAIL: right cert + wrong key decrypted CMS\n' >&2; exit 1
fi

# 1-bit tamper in ciphertext must fail GCM auth tag check.
"$src/.venv/bin/python" -c 'import sys; b = bytearray(open(sys.argv[1], "rb").read()); b[-64] ^= 0x01; open(sys.argv[2], "wb").write(b)' "$cms" "$work/tampered.cms"
if openssl cms -decrypt -binary -inform DER \
  -recip /tmp/cms-keys/backup.crt -inkey /tmp/cms-keys/backup.key \
  -in "$work/tampered.cms" -out "$work/bad3.dump" >/dev/null 2>&1; then
  printf 'FAIL: tampered CMS passed GCM decryption\n' >&2; exit 1
fi

# restore.sh - without --sha256 must be refused immediately.
if bash "$src/deploy/restore.sh" - --replace < "$work/plain.dump" >/dev/null 2>&1; then
  printf 'FAIL: restore.sh - succeeded without --sha256\n' >&2; exit 1
fi

# Simulate OpenSSL < 3.5.7 outputting a 1-byte tampered plaintext stream: --sha256 rejects before pg_restore.
"$src/.venv/bin/python" -c 'import sys; b = bytearray(open(sys.argv[1], "rb").read()); b[-16] ^= 0x01; open(sys.argv[2], "wb").write(b)' "$work/plain.dump" "$work/tampered.dump"
if bash "$src/deploy/restore.sh" - --sha256 "$plain_sha" --replace < "$work/tampered.dump" >/dev/null 2>&1; then
  printf 'FAIL: tampered stdin stream passed restore.sh --sha256\n' >&2; exit 1
fi

# Confirm tampered stdin attempts left live ssc, sessions, ssc_old_*, and /run/ssc-db/ untouched.
[ "$(runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.members')" = 3 ]
[ "$(runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.sessions')" = 1 ]
[ -z "$(runuser -u postgres -- psql -X -At -d postgres -c "select datname from pg_database where datname like 'ssc_old_%'")" ]
[ -z "$(ls -1 /run/ssc-db/stdin-restore.* 2>/dev/null || true)" ]

# Verified offline-decrypted dump -> restore.sh - --sha256 <hash> --replace succeeds, announces skipped .counts,
# preserves ssc_old_, truncates ssc.sessions, and cleans up the /run/ssc-db/ buffer file.
stream_out=$(bash "$src/deploy/restore.sh" - --sha256 "$plain_sha" --replace < "$work/plain.dump")
printf '%s\n' "$stream_out" | grep -q "stdin SHA-256 verified ($plain_sha)"
printf '%s\n' "$stream_out" | grep -q 'skipping manifest row-count verification'
printf '%s\n' "$stream_out" | grep -q 'restore: swapped ssc -> ssc_old_'
[ -z "$(ls -1 /run/ssc-db/stdin-restore.* 2>/dev/null || true)" ]
EOF
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.members')" = 3 ] || fail "streaming restore member count mismatch"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select count(*) from ssc.sessions')" = 0 ] || fail "streaming restore did not truncate ssc.sessions"
[ -n "$(in_box runuser -u postgres -- psql -X -At -d postgres -c "select datname from pg_database where datname like 'ssc_old_%' limit 1")" ] \
  || fail "streaming restore did not preserve ssc_old_<ts>"
verify >/dev/null || fail "verify.py failed after streaming restore"

step "files of the records: the disk, the signed addresses, the backup and a restoration (deploy/test-files.py)"
in_box "$SRC/.venv/bin/python" "$SRC/deploy/test-files.py" /tmp/cms-keys/backup.key /tmp/cms-keys/backup.crt \
  || fail "deploy/test-files.py failed"

step "a restoration does not silence the bot (deploy/test-restoration.py)"
in_box "$SRC/.venv/bin/python" "$SRC/deploy/test-restoration.py" || fail "deploy/test-restoration.py failed"

# Clean up test keys, sshd, and ssc_old_* before push.sh/reboot steps.
in_box bash -c '
  systemctl stop sshd >/dev/null 2>&1 || true
  rm -rf /tmp/cms-keys /etc/ssc-db/backup-recipient.crt /etc/ssh/authorized_keys/ssc-backup
'
in_box runuser -u postgres -- bash -c "
  set -euo pipefail
  for db in \$(psql -X -At -d postgres -c \"select datname from pg_database where datname like 'ssc_old_%'\"); do
    dropdb --force \"\$db\"
  done
"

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

step "push.sh refuses a commit that is older than the database"
in_box runuser -u postgres -- psql -X -q -d ssc -c "insert into ssc.schema_migrations (name) values ('9999_newer.sql')"
! older=$(push 2>&1) || fail "push.sh sent a commit that is older than the database"
[[ "$older" == *9999_newer.sql* ]] || fail "push.sh stopped for another reason: $older"
[ "$tree_before" = "$(tree_on_the_machine)" ] || fail "the refused push changed the tree on the machine"
in_box runuser -u postgres -- psql -X -q -d ssc -c "delete from ssc.schema_migrations where name = '9999_newer.sql'"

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

step "all services and timers come back after a reboot"
docker restart "$BOX" >/dev/null
wait_for 60 booted
wait_for 30 verify
verify
[ "$(in_box systemctl is-active $units | sort -u)" = active ] || fail "a service or timer is not active after reboot"

step "none of the local ports answer from another machine (including port 80)"
address=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$BOX")
docker exec -d "$BOX" python3 -m http.server "$OPEN_PORT" --bind 0.0.0.0
wait_for 20 reachable_from_another_machine "$OPEN_PORT" || fail "the probe cannot reach an open port, so it proves nothing"
for port in 80 3000 3001 5432 8080; do
  if reachable_from_another_machine "$port"; then
    fail "port $port answers from another machine"
  fi
done

step "DE-P1b: PostgreSQL TLS 1.3 role-scoped access, cert hot-reload, members.sh, restore, and TLS perf"
# 1. Generate synthetic CA, two leaf certs with SAN DNS:db-test.example.invalid, a mismatched key, and an encrypted key.
in_box bash -c '
  set -euo pipefail
  rm -rf /tmp/pg-tls-test && mkdir -m 0700 /tmp/pg-tls-test
  cd /tmp/pg-tls-test
  openssl req -x509 -newkey rsa:2048 -nodes -days 7 -subj "/CN=ssc-db-test-ca" \
    -keyout ca.key -out ca.crt >/dev/null 2>&1
  printf "subjectAltName=DNS:db-test.example.invalid\nextendedKeyUsage=serverAuth\n" > ext.cnf
  for n in 1 2; do
    openssl req -newkey rsa:2048 -nodes -subj "/CN=db-test.example.invalid" \
      -keyout "server${n}.key" -out "server${n}.csr" >/dev/null 2>&1
    openssl x509 -req -in "server${n}.csr" -CA ca.crt -CAkey ca.key -CAcreateserial \
      -out "server${n}.crt" -days 7 -extfile ext.cnf >/dev/null 2>&1
  done
  openssl genrsa -aes256 -passout pass:testpass 2048 > enc.key 2>/dev/null
'

# set-certificate.sh rejects mismatched cert/key and passphrase-protected keys before touching disk.
if in_box bash "$SRC/deploy/set-certificate.sh" /tmp/pg-tls-test/server1.crt /tmp/pg-tls-test/server2.key >/dev/null 2>&1; then
  fail "set-certificate.sh accepted mismatched cert and key"
fi
if in_box bash "$SRC/deploy/set-certificate.sh" /tmp/pg-tls-test/server1.crt /tmp/pg-tls-test/enc.key >/dev/null 2>&1; then
  fail "set-certificate.sh accepted passphrase-protected key"
fi
in_box bash "$SRC/deploy/set-certificate.sh" /tmp/pg-tls-test/server1.crt /tmp/pg-tls-test/server1.key >/dev/null \
  || fail "set-certificate.sh failed for valid cert1"
[ "$(in_box stat -c '%a %U:%G' /etc/ssc-db/pg-tls/server.crt)" = "644 root:postgres" ] || fail "bad server.crt perms"
[ "$(in_box stat -c '%a %U:%G' /etc/ssc-db/pg-tls/server.key)" = "640 root:postgres" ] || fail "bad server.key perms"

# Start a separate client container with psql (libpq) on the same Docker network.
docker run -d --name "$CLIENT" --entrypoint /bin/sleep "$IMAGE" 600 >/dev/null
client_created=1
client_ip=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' "$CLIENT")
[ -n "$client_ip" ] || fail "could not determine client container IP"
docker exec "$CLIENT" bash -c '
  set -euo pipefail
  if dnf -q module list postgresql >/dev/null 2>&1; then dnf -q -y module enable postgresql:16 >/dev/null; fi
  dnf -q -y install postgresql openssl python3 >/dev/null
'
in_box cat /tmp/pg-tls-test/ca.crt | docker exec -i "$CLIENT" sh -c 'cat > /tmp/ca.crt && chmod 0644 /tmp/ca.crt'

# set-pg-access.sh fails fast on unassigned listen IP or missing password-out on first creation.
if in_box bash "$SRC/deploy/set-pg-access.sh" \
  --ax-listen-ip 192.0.2.99 --ax-client-ip "$client_ip" --ax-password-out /root/bad.pw >/dev/null 2>&1; then
  fail "set-pg-access.sh accepted unassigned listen IP"
fi
if in_box bash "$SRC/deploy/set-pg-access.sh" \
  --ax-listen-ip "$address" --ax-client-ip "$client_ip" >/dev/null 2>&1; then
  fail "set-pg-access.sh created ssc_ax_app without --ax-password-out"
fi

# Configure role-scoped TLS 1.3 access for both ssc_ax_app and ssc_tcad_app.
in_box bash "$SRC/deploy/set-pg-access.sh" \
  --ax-listen-ip "$address" --ax-client-ip "$client_ip" --ax-password-out /root/ax-app.pw \
  --control-listen-ip "$address" --control-pc-ip "$client_ip" --control-laptop-ip 192.0.2.33 \
  --tcad-listen-ip "$address" --tcad-client-ip "$client_ip" --tcad-password-out /root/tcad-app.pw >/dev/null \
  || fail "set-pg-access.sh failed"
[ "$(in_box stat -c '%a %U:%G' /root/ax-app.pw)" = "600 root:root" ] || fail "bad ax-app.pw perms"
[ "$(in_box stat -c '%a %U:%G' /root/tcad-app.pw)" = "600 root:root" ] || fail "bad tcad-app.pw perms"
ax_pw=$(in_box cat /root/ax-app.pw)
tcad_pw=$(in_box cat /root/tcad-app.pw)

# Second identical run is idempotent: preserves PostgreSQL PID and existing passwords.
pg_pid_before=$(in_box systemctl show -p MainPID --value postgresql)
in_box bash "$SRC/deploy/set-pg-access.sh" \
  --ax-listen-ip "$address" --ax-client-ip "$client_ip" \
  --control-listen-ip "$address" --control-pc-ip "$client_ip" --control-laptop-ip 192.0.2.33 \
  --tcad-listen-ip "$address" --tcad-client-ip "$client_ip" >/dev/null \
  || fail "idempotent second set-pg-access.sh failed"
[ "$(in_box systemctl show -p MainPID --value postgresql)" = "$pg_pid_before" ] \
  || fail "second set-pg-access.sh restarted PostgreSQL"

a_link_gives_nothing_away /var/lib/pgsql/data/conf.d bash "$SRC/deploy/set-pg-access.sh" \
  --ax-listen-ip "$address" --ax-client-ip "$client_ip" \
  --control-listen-ip "$address" --control-pc-ip "$client_ip" --control-laptop-ip 192.0.2.33 \
  --tcad-listen-ip "$address" --tcad-client-ip "$client_ip"

# A run that dies before PostgreSQL has read the new files is made up for by the next one (issue #32).
control_pc_comes_in() {
  in_box cat /root/ssc-db-access/control-pc | docker exec -i "$CLIENT" bash -c '
    read -r PGPASSWORD; export PGPASSWORD
    psql "host=db-test.example.invalid hostaddr=$1 dbname=ssc user=ssc_control_pc sslmode=verify-full sslrootcert=/tmp/ca.crt" -XAtq -c "select 1"
  ' _ "$address" >/dev/null 2>&1
}
docker exec -i "$BOX" bash -c 'mkdir /tmp/cut && cat > /tmp/cut/systemctl && chmod +x /tmp/cut/systemctl' <<'EOF'
#!/bin/sh
case "$*" in "reload postgresql" | "restart postgresql") kill -KILL "$PPID"; exit 1 ;; esac
exec /usr/bin/systemctl "$@"
EOF
cut_path=/tmp/cut:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin
without_the_pc=(bash "$SRC/deploy/set-pg-access.sh" --ax-listen-ip "$address" --ax-client-ip "$client_ip"
  --control-listen-ip "$address" --control-pc-ip 192.0.2.34 --control-laptop-ip 192.0.2.33
  --tcad-listen-ip "$address" --tcad-client-ip "$client_ip")
control_pc_comes_in || fail "the login of the PC does not work"
! in_box env PATH="$cut_path" "${without_the_pc[@]}" >/dev/null 2>&1 || fail "the run was not cut off"
control_pc_comes_in || fail "PostgreSQL has read the files, so this test shows nothing"
in_box "${without_the_pc[@]}" >/dev/null || fail "set-pg-access.sh failed after a run that was cut off"
! control_pc_comes_in || fail "a run after one that was cut off left the old rules in force"
[ "$(in_box systemctl show -p MainPID --value postgresql)" = "$pg_pid_before" ] || fail "new rules restarted PostgreSQL"

# The bot's login gets its time limit when it is made, and install.sh gives it to one from before.
ax_limit() {
  docker exec -e PGPASSWORD="$ax_pw" "$CLIENT" psql -X -q -At \
    "host=db-test.example.invalid hostaddr=$address dbname=ssc user=ssc_ax_app sslmode=verify-full sslrootcert=/tmp/ca.crt" \
    -c "show idle_in_transaction_session_timeout"
}
[ "$(ax_limit)" = 30s ] || fail "set-pg-access.sh gave the bot no time limit"
in_box runuser -u postgres -- psql -X -q -d ssc -c 'alter role ssc_ax_app reset all'
! verify >/dev/null 2>&1 || fail "verify.py passed although the bot has no time limit"
in_box bash "$SRC/deploy/install.sh" >/dev/null
[ "$(ax_limit)" = 30s ] || fail "install.sh gave the bot no time limit"

# Password rotation updates ssc_ax_app without restarting PostgreSQL or rotating ssc_tcad_app.
old_ax_pw=$ax_pw
in_box bash "$SRC/deploy/set-pg-access.sh" \
  --ax-listen-ip "$address" --ax-client-ip "$client_ip" --rotate-ax-password --ax-password-out /root/ax-app.pw \
  --control-listen-ip "$address" --control-pc-ip "$client_ip" --control-laptop-ip 192.0.2.33 \
  --tcad-listen-ip "$address" --tcad-client-ip "$client_ip" >/dev/null \
  || fail "set-pg-access.sh --rotate-ax-password failed"
[ "$(in_box systemctl show -p MainPID --value postgresql)" = "$pg_pid_before" ] \
  || fail "password rotation restarted PostgreSQL"
ax_pw=$(in_box cat /root/ax-app.pw)
[ "$ax_pw" != "$old_ax_pw" ] || fail "--rotate-ax-password did not change ssc_ax_app password"
if docker exec -e PGPASSWORD="$old_ax_pw" "$CLIENT" psql -X -q -At -v ON_ERROR_STOP=1 \
  "host=db-test.example.invalid hostaddr=$address port=5432 dbname=ssc user=ssc_ax_app sslmode=verify-full sslrootcert=/tmp/ca.crt" \
  -c "select 1" >/dev/null 2>&1; then
  fail "old ssc_ax_app password still worked after --rotate-ax-password"
fi

# A lost password file gives that login a new password, and leaves the other one alone.
lost=$(in_box sha256sum /root/ssc-db-access/control-pc) kept=$(in_box sha256sum /root/ssc-db-access/control-laptop)
in_box rm /root/ssc-db-access/control-pc
in_box bash "$SRC/deploy/set-pg-access.sh" \
  --ax-listen-ip "$address" --ax-client-ip "$client_ip" \
  --control-listen-ip "$address" --control-pc-ip "$client_ip" --control-laptop-ip 192.0.2.33 \
  --tcad-listen-ip "$address" --tcad-client-ip "$client_ip" >/dev/null || fail "set-pg-access.sh without a control password file"
[ "$(in_box sha256sum /root/ssc-db-access/control-pc)" != "$lost" ] || fail "the lost control password is the old one"
[ "$(in_box sha256sum /root/ssc-db-access/control-laptop)" = "$kept" ] || fail "the other control password changed"

# Read the disposable passwords over stdin. Each login can report only from its assigned host.
for machine in pc laptop; do
  path="/root/ssc-db-access/control-$machine"
  [ "$(in_box stat -c '%a %U:%G' "$path")" = "600 root:root" ] || fail "control service file permissions"
  in_box cat "$path" | docker exec -i "$CLIENT" bash -c '
    set -euo pipefail
    read -r PGPASSWORD
    export PGPASSWORD
    dsn="host=db-test.example.invalid hostaddr=$1 dbname=ssc user=ssc_control_$2 sslmode=verify-full sslrootcert=/tmp/ca.crt"
    if [[ $2 == pc ]]; then
      psql "$dsn" -XAtq -v ON_ERROR_STOP=1 -c "select ssc.control_sync(jsonb_build_object(\$\$programs\$\$,jsonb_build_array()))" >/dev/null
      if psql "$dsn" -XAtq -c "select * from ssc.members" >/dev/null 2>&1; then exit 1; fi
    else
      if psql "$dsn" -XAtq -c "select 1" >/dev/null 2>&1; then exit 1; fi
    fi
  ' _ "$address" "$machine" || fail "control login isolation"
done

# Verify cross-container TLS 1.3 verify-full + hostaddr without DNS, role isolation, and negative cases.
docker exec -i "$CLIENT" env PG_ADDR="$address" AX_PW="$ax_pw" TCAD_PW="$tcad_pw" python3 - <<'PY'
import os, statistics, subprocess, time

addr = os.environ["PG_ADDR"]
ax_pw = os.environ["AX_PW"]
tcad_pw = os.environ["TCAD_PW"]


def run_psql(user, pw, sql, *, host="db-test.example.invalid", sslmode="verify-full", extra=()):
    conn = f"host={host} hostaddr={addr} port=5432 dbname=ssc user={user} sslmode={sslmode}"
    if sslmode != "disable":
        conn += " sslrootcert=/tmp/ca.crt"
    for item in extra:
        conn += f" {item}"
    env = dict(os.environ, PGPASSWORD=pw)
    return subprocess.run(
        ["psql", "-X", "-q", "-At", "-v", "ON_ERROR_STOP=1", conn, "-c", sql],
        capture_output=True, text=True, env=env, timeout=15,
    )


# Positive: ssc_ax_app works over verify-full + hostaddr without DNS and sees TLSv1.3.
res = run_psql("ssc_ax_app", ax_pw, "select ssl, version from pg_stat_ssl where pid = pg_backend_pid()")
assert res.returncode == 0 and res.stdout.strip() == "t|TLSv1.3", f"ax TLS check failed: {res.stdout!r} {res.stderr!r}"
res = run_psql("ssc_ax_app", ax_pw, "select ssc.ax_register_member('U0TLS01', 'tls.one@example.com', 'TLS One', 'U0EXP01')")
assert res.returncode == 0 and res.stdout.strip() == "created", f"ax_register_member failed: {res.stdout!r} {res.stderr!r}"
res = run_psql("ssc_ax_app", ax_pw, "select count(*) from ssc.ax_members()")
assert res.returncode == 0 and int(res.stdout.strip()) >= 1, f"ax_members failed: {res.stdout!r} {res.stderr!r}"

# Role isolation for ssc_ax_app: direct table read, web_*, and tcad_* must all fail (42501 / permission denied).
for sql in (
    "select * from ssc.members",
    "select ssc.web_session(decode(repeat('00', 32), 'hex'))",
    "select ssc.tcad_machines('ssc01', now(), now() + interval '1 hour')",
):
    r = run_psql("ssc_ax_app", ax_pw, sql)
    assert r.returncode != 0 and "permission denied" in r.stderr.lower(), f"ax isolation failed for {sql}: {r.stderr!r}"

# Positive + isolation for ssc_tcad_app.
res = run_psql("ssc_tcad_app", tcad_pw, "select ssc.tcad_machines('ssc01', now(), now() + interval '1 hour')->>'result'")
assert res.returncode == 0 and res.stdout.strip() in ("ok", "no_account"), f"tcad_machines failed: {res.stdout!r} {res.stderr!r}"
for sql in ("select * from ssc.members", "select * from ssc.ax_members()"):
    r = run_psql("ssc_tcad_app", tcad_pw, sql)
    assert r.returncode != 0 and "permission denied" in r.stderr.lower(), f"tcad isolation failed for {sql}: {r.stderr!r}"

# Negative connection checks: wrong hostname, plaintext, TLS 1.2 cap, postgres TCP login, ssc_rest TCP login.
r = run_psql("ssc_ax_app", ax_pw, "select 1", host="wrong.example.invalid")
assert r.returncode != 0, "verify-full accepted mismatched hostname"
r = run_psql("ssc_ax_app", ax_pw, "select 1", sslmode="disable")
assert r.returncode != 0, "plaintext sslmode=disable was accepted"
r = run_psql("ssc_ax_app", ax_pw, "select 1", extra=("sslmaxprotocolversion=TLSv1.2",))
assert r.returncode != 0, "TLSv1.2 connection was accepted"
r = run_psql("postgres", ax_pw, "select 1")
assert r.returncode != 0, "postgres TCP login was accepted"
r = run_psql("ssc_rest", ax_pw, "select 1")
assert r.returncode != 0, "ssc_rest TCP login was accepted"

# Performance: 50 fresh TLS 1.3 connections calling ax_members(), p95 <= 100 ms, 0 errors.
times_ms = []
for _ in range(50):
    t0 = time.perf_counter()
    r = run_psql("ssc_ax_app", ax_pw, "select count(*) from ssc.ax_members()")
    times_ms.append((time.perf_counter() - t0) * 1000.0)
    assert r.returncode == 0, f"TLS perf iteration failed: {r.stderr!r}"
times_ms.sort()
p50 = statistics.median(times_ms)
p95 = times_ms[int(len(times_ms) * 0.95) - 1]
print(f"TLS 1.3 new-connection ax_members() perf (n=50): p50={p50:.2f}ms, p95={p95:.2f}ms")
assert p95 <= 100.0, f"TLS 1.3 p95 {p95:.2f}ms > 100.0ms"
PY

# Unauthorized 3rd container IP must be rejected by pg_hba.conf even over valid TLS 1.3.
docker run --rm --name "$OTHER" --entrypoint /usr/bin/python3 -i "$IMAGE" - "$address" <<'PY'
import socket, ssl, struct, sys

addr = sys.argv[1]
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
ctx.check_hostname = False
ctx.verify_mode = ssl.CERT_NONE
ctx.minimum_version = ssl.TLSVersion.TLSv1_3
with socket.create_connection((addr, 5432), timeout=5) as raw:
    raw.sendall(struct.pack("!II", 8, 80877103))  # SSLRequest
    assert raw.recv(1) == b"S", "server did not accept SSLRequest"
    with ctx.wrap_socket(raw, server_hostname="db-test.example.invalid") as tls:
        body = b"\x00\x03\x00\x00user\x00ssc_ax_app\x00database\x00ssc\x00\x00"
        tls.sendall(struct.pack("!I", len(body) + 4) + body)
        resp = tls.recv(4096)
        assert resp.startswith(b"E") and b"pg_hba.conf" in resp, f"expected pg_hba rejection, got {resp!r}"
PY

# 2. Certificate hot-reload via set-certificate.sh keeps the exact PostgreSQL PID and serves cert2.
cert1_fp=$(in_box openssl x509 -in /tmp/pg-tls-test/server1.crt -noout -fingerprint -sha256)
cert2_fp=$(in_box openssl x509 -in /tmp/pg-tls-test/server2.crt -noout -fingerprint -sha256)
[ "$cert1_fp" != "$cert2_fp" ] || fail "test cert1 and cert2 fingerprints unexpectedly matched"
in_box bash "$SRC/deploy/set-certificate.sh" /tmp/pg-tls-test/server2.crt /tmp/pg-tls-test/server2.key >/dev/null \
  || fail "set-certificate.sh cert2 hot-reload failed"
[ "$(in_box systemctl show -p MainPID --value postgresql)" = "$pg_pid_before" ] \
  || fail "set-certificate.sh changed PostgreSQL PID during reload"
served_remote_fp=$(docker exec "$CLIENT" bash -c \
  "timeout 5 openssl s_client -starttls postgres -connect '${address}:5432' </dev/null 2>/dev/null | openssl x509 -noout -fingerprint -sha256")
[ "$served_remote_fp" = "$cert2_fp" ] \
  || fail "remote client did not observe cert2 after reload (got '$served_remote_fp', want '$cert2_fp')"

# 3. Privilege invariants (backup_lib._check_privileges) report 0 errors.
in_box runuser -u postgres -- "$SRC/.venv/bin/python" "$SRC/deploy/backup_lib.py" verify-privileges --database ssc >/dev/null \
  || fail "backup_lib verify-privileges failed with ssc_ax_app/ssc_tcad_app present"
verify >/dev/null || fail "verify.py failed after DE-P1b configuration"

# 4. members.sh as root over the socket: atomic PII-safe import failure, --plan, idempotent import, list vs list --full,
#    set, the cli:<user> actor, and web_login -> op_members via nginx. The rules themselves are in tests/test_members*.py.
# (a) Reject malformed line atomically (no partial insert) and never echo email/name/Slack ID.
bad_tsv=$(printf 'U0BOOT01\tboot.top@example.com\tBoot Top\tssc01\tsuperadmin\nU0BAD99\tsecret.pii@example.com\tSecret Name\tbadacct\tmember\n')
set +e
bad_imp_out=$(printf '%s' "$bad_tsv" | docker exec -i "$BOX" bash "$SRC/deploy/members.sh" import 2>&1)
bad_imp_rc=$?
set -e
[ "$bad_imp_rc" -ne 0 ] || fail "members.sh import accepted malformed linux_account"
printf '%s\n' "$bad_imp_out" | grep -q 'line 2:' || fail "import error missing line number: $bad_imp_out"
if printf '%s\n' "$bad_imp_out" | grep -Eq 'secret\.pii@example\.com|Secret Name|U0BAD99'; then
  fail "members.sh import leaked PII in error output: $bad_imp_out"
fi
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c "select count(*) from ssc.members where slack_user_id = 'U0BOOT01'")" = 0 ] \
  || fail "failed atomic import partially committed line 1"

# (b) --plan reports creations without modifying DB or member_events.
roster_tsv=$(printf 'slack_user_id\temail\tdisplay_name\tlinux_account\trole\nU0BOOT01\tboot.top@example.com\tBoot Top\tssc01\tsuperadmin\nU0MEM01\tmem.one@example.com\tMember One\t\t\n')
plan_out=$(printf '%s' "$roster_tsv" | docker exec -i "$BOX" env SUDO_USER=ssc-admin bash "$SRC/deploy/members.sh" import --plan) \
  || fail "members.sh import --plan failed"
printf '%s\n' "$plan_out" | grep -q 'plan: created=2 updated=0 unchanged=0' || fail "unexpected --plan output: $plan_out"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c "select count(*) from ssc.members where slack_user_id in ('U0BOOT01','U0MEM01')")" = 0 ] \
  || fail "members.sh import --plan modified ssc.members"

# (c) Real import applies both rows, records cli:ssc-admin actor, leaves existing U0TLS01 untouched, and is idempotent.
imp1=$(printf '%s' "$roster_tsv" | docker exec -i "$BOX" env SUDO_USER=ssc-admin bash "$SRC/deploy/members.sh" import) \
  || fail "members.sh import failed"
printf '%s\n' "$imp1" | grep -q 'imported: created=2 updated=0 unchanged=0' || fail "unexpected import output: $imp1"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c "select count(*) from ssc.members where slack_user_id = 'U0TLS01'")" = 1 ] \
  || fail "members.sh import modified member absent from TSV"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c "select count(*) from ssc.member_events where actor = 'cli:ssc-admin'")" = 2 ] \
  || fail "members.sh import did not record cli:ssc-admin actor"
ev_before=$(in_box runuser -u postgres -- psql -X -At -d ssc -c "select count(*) from ssc.member_events")
imp2=$(printf '%s' "$roster_tsv" | docker exec -i "$BOX" env SUDO_USER=ssc-admin bash "$SRC/deploy/members.sh" import) \
  || fail "idempotent second members.sh import failed"
printf '%s\n' "$imp2" | grep -q 'imported: created=0 updated=0 unchanged=2' || fail "second import was not all unchanged: $imp2"
ev_after=$(in_box runuser -u postgres -- psql -X -At -d ssc -c "select count(*) from ssc.member_events")
[ "$ev_before" = "$ev_after" ] || fail "idempotent import created duplicate member_events ($ev_before -> $ev_after)"

# (d) list hides email and Slack ID unless --full is passed.
list_brief=$(in_box bash "$SRC/deploy/members.sh" list) || fail "members.sh list failed"
printf '%s\n' "$list_brief" | grep -q 'Boot Top' || fail "list missing display_name"
if printf '%s\n' "$list_brief" | grep -Eq 'boot\.top@example\.com|U0BOOT01'; then
  fail "members.sh list leaked email or Slack ID without --full"
fi
list_full=$(in_box bash "$SRC/deploy/members.sh" list --full) || fail "members.sh list --full failed"
printf '%s\n' "$list_full" | grep -q 'U0BOOT01.*boot\.top@example\.com.*Boot Top' || fail "list --full missing fields"

# (e) set changes a member, and fails for an account that is taken.
in_box env SUDO_USER=ssc-admin bash "$SRC/deploy/members.sh" set U0MEM01 --account ssc02 >/dev/null \
  || fail "members.sh set --account ssc02 failed"
if in_box env SUDO_USER=ssc-admin bash "$SRC/deploy/members.sh" set U0MEM01 --account ssc01 >/dev/null 2>&1; then
  fail "members.sh set allowed duplicate linux_account ssc01"
fi

docker exec -i "$BOX" "$SRC/.venv/bin/python" - <<'PY'
import base64, datetime, hashlib, json, re, sys, urllib.request, uuid
from pathlib import Path
sys.path.insert(0, "/opt/ssc-db")
from ssc_db.rest import token

jwks = json.loads(Path("/etc/ssc-db/jwt.jwks").read_text(encoding="utf-8"))
k = jwks["keys"][0]
secret = base64.urlsafe_b64decode(k["k"] + "=" * (-len(k["k"]) % 4))
m = re.search(r'"([0-9a-f]{64})"\s+1;', Path("/etc/ssc-db/nginx-site-key.map").read_text(encoding="utf-8"))
assert m, "site key missing"
site_key = m.group(1)
jwt_tok = token("ssc_web", secret, kid=k["kid"])


def call_nginx(path, payload):
    req = urllib.request.Request(
        f"http://127.0.0.1:8080{path}",
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type": "application/json",
            "X-SSC-Site-Key": site_key,
            "Authorization": f"Bearer {jwt_tok}",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=5) as r:
        return r.status, json.loads(r.read().decode())


tok_hash = "\\x" + hashlib.sha256(b"boot-top-session-1").hexdigest()
st, body = call_nginx("/rpc/web_login", {
    "p_email": "boot.top@example.com",
    "p_google_sub": "sub-boot-top",
    "p_token_hash": tok_hash,
    "p_ttl": "7 days",
})
assert st == 200 and body == "ok", f"imported superadmin web_login failed: {st} {body!r}"
st, rows = call_nginx("/rpc/op_members", {"p_token_hash": tok_hash})
assert st == 200 and any(
    r["email"] == "boot.top@example.com" and r["role"] == "superadmin" and r["linux_account"] == "ssc01"
    for r in rows
), f"op_members missing imported superadmin: {st} {rows!r}"

mem_hash = "\\x" + hashlib.sha256(b"mem-one-session-1").hexdigest()
st, body = call_nginx("/rpc/web_login", {
    "p_email": "mem.one@example.com",
    "p_google_sub": "sub-mem-one",
    "p_token_hash": mem_hash,
    "p_ttl": "7 days",
})
assert st == 200 and body == "ok", f"imported member web_login failed: {st} {body!r}"

# The ten functions of the FPGA boards (SPEC-0005) answer the site.
member_id = next(r["member_id"] for r in rows if r["email"] == "mem.one@example.com")


def boards(name, expected, who=mem_hash, **arguments):
    st, body = call_nginx(f"/rpc/{name}", {"p_token_hash": who, **arguments})
    assert (st, body["result"]) == (200, expected), f"{name}: {st} {body!r}"
    return body


boards("op_equipment_set_locker", "updated", tok_hash, p_locker="main", p_location="a shelf", p_passcode="synthetic-locker-code")
today = datetime.date.fromisoformat(boards("web_equipment", "ok", p_from="2026-01-01", p_to="2026-01-01")["today"])
first, second, days = {"p_id": str(uuid.uuid4())}, {"p_id": str(uuid.uuid4())}, {"p_starts_on": str(today), "p_ends_on": str(today)}
boards("web_equipment_reserve", "booked", **first, **days, p_item=1)
page = boards("web_equipment", "ok", p_from=str(today), p_to=str(today))
assert len(page["items"]) == 10 and page["my_reservations"][0]["locker"]["passcode"] == "synthetic-locker-code", page
boards("web_equipment_pickup", "picked_up", **first)
boards("web_equipment_extend", "extended", **first, p_ends_on=str(today + datetime.timedelta(1)))
boards("web_equipment_return", "returned", **first, p_has_cable=True, p_usable=True, p_note=None)
boards("web_equipment_cancel", "already_picked_up", **first)
boards("op_equipment_reserve", "booked", tok_hash, **second, **days, p_member_id=member_id, p_item=2, p_reason="a second board")
boards("op_equipment_resolve", "resolved", tok_hash, **second, p_action="cancel", p_has_cable=None, p_reason="not needed")
seen = next(board["updated_at"] for board in boards("web_equipment", "ok", tok_hash, p_from=str(today), p_to=str(today))["items"] if board["id"] == 2)
boards("op_equipment_update_item", "updated", tok_hash, p_item=2, p_condition="broken", p_has_cable=True, p_note="no power", p_asset_code=None,
       p_updated_at=seen)
PY
if in_box bash -c 'grep -rqs synthetic-locker-code /var/log/nginx /var/lib/pgsql/data/log || journalctl --no-pager | grep -q synthetic-locker-code'; then
  fail "the code of the locker is in a log"
fi

# A paper goes in parts through nginx to the disk, and its address opens. So does what deploy/papers.sh brings (SPEC-0007).
docker exec -i "$BOX" "$SRC/.venv/bin/python" - <<'PY' || fail "a paper did not come through"
import base64, hashlib, http.client, json, os, re, subprocess, sys, time, uuid
from pathlib import Path

sys.path[:0] = ["/opt/ssc-db", "/opt/ssc-db/deploy", "/opt/ssc-db/tests"]
import jwt_lib, verify
from papers import FIELDS, PART, pdf, webp
from ssc_db.file_link import signed_path
from ssc_db.rest import token

kid, secret = jwt_lib.primary_signing_key(jwt_lib.parse_jwks_text(Path("/etc/ssc-db/jwt.jwks").read_text(encoding="utf-8")))
headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token('ssc_web', secret, kid=kid)}",
           "X-SSC-Site-Key": jwt_lib.parse_site_keys(Path("/etc/ssc-db/nginx-site-key.map").read_text(encoding="utf-8"))[0]}
member = "\\x" + hashlib.sha256(b"mem-one-session-1").hexdigest()


def ask(method, path, body=None, headers={}):
    front = http.client.HTTPConnection("127.0.0.1", 8080, timeout=40)
    front.request(method, path, body=body, headers=headers)
    answer = front.getresponse()
    return answer.status, answer.read()


def call(name, who=member, **arguments):
    status, body = ask("POST", f"/rpc/{name}", json.dumps({"p_token_hash": who, **arguments}), headers)
    assert status == 200, (name, status, body[:200])
    return json.loads(body)


def opened(content, who=None):
    """The file as a browser gets it from the address that the site signs."""
    given = call("web_file", who, p_sha256=hashlib.sha256(content).hexdigest())
    assert given["result"] == "ok", given
    status, body = ask("GET", signed_path(verify.load_files_key(), hashlib.sha256(content).hexdigest(), name=given["name"],
                                          media_type=given["media_type"], expires=int(time.time()) + 60))
    return status == 200 and body == content and given["public"]


# Before the size is looked at, nobody without the key of the site gets in. More than a part does not either.
part, size = "/rpc/web_paper_upload_part", 3 * 1024 * 1024
assert ask("POST", part, b"{}", {**headers, "X-SSC-Site-Key": "0" * 64})[0] == 401
assert ask("GET", part, None, headers)[0] == 405
assert ask("POST", part, b" " * (size + 1), headers)[0] == 413
assert ask("POST", "/rpc/web_paper_upload", b" " * (300 * 1024), headers)[0] == 413

paper = call("web_paper_create", p_request=str(uuid.uuid4()), p_fields=FIELDS)["id"]
largest = b"%PDF-" + os.urandom(20 * 1024 * 1024 - 5)
for slot, content in (("pdf", largest), ("page", webp())):
    sha256 = hashlib.sha256(content).hexdigest()
    begun = call("web_paper_upload", p_paper=paper, p_slot=slot, p_name=f"{slot} 1", p_sha256=sha256, p_bytes=len(content))
    for number in range(1, begun["parts"] + 1):
        began = time.monotonic()
        last = call("web_paper_upload_part", p_paper=paper, p_slot=slot, p_sha256=sha256, p_part=number,
                    p_content=base64.b64encode(content[PART * (number - 1):PART * number]).decode())
    assert last["result"] == "saved", last
    print(f"{slot}: {begun['parts']} parts, the last one in {time.monotonic() - began:.1f} s")
assert call("web_paper_set_state", p_paper=paper, p_state="public")["result"] == "updated"
subprocess.run(["systemctl", "start", "ssc-db-files.service"], check=True)
assert opened(largest) and opened(webp())

folder = Path("/root/papers")
folder.mkdir(mode=0o700)
for name, content in (("a.pdf", pdf("by command")), ("a.webp", webp("by command")), ("paper.json", json.dumps(FIELDS).encode())):
    (folder / name).write_bytes(content)
    (folder / name).chmod(0o600)


def command(*arguments):
    done = subprocess.run(["bash", "/opt/ssc-db/deploy/papers.sh", *arguments], cwd=folder, capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return set(re.findall(r": (\w+)$", done.stdout, re.M))


add = ("add", "first", "--owner", "U0MEM01", "--fields", "paper.json", "--pdf", "a.pdf", "--page", "a.webp", "--state", "public")
picture = ("picture", "program-study", "a.webp", "--alt-ko", "글", "--alt-en", "text")
for given in (add, picture):
    planned = command(*given, "--plan")
    assert command(*given) == planned, planned
    assert command(*given) == {"unchanged"}
assert opened(pdf("by command")) and opened(webp("by command"))

# A run that has looked at the database already is under way: one that only sleeps, and brings nothing to the disk.
drop_in = Path("/run/systemd/system/ssc-db-files.service.d/slow.conf")
drop_in.parent.mkdir(parents=True)
drop_in.write_text("[Service]\nExecStart=\nExecStart=/bin/sleep 5\n")
subprocess.run(["systemctl", "stop", "ssc-db-files.timer"], check=True)
subprocess.run(["systemctl", "daemon-reload"], check=True)
subprocess.run(["systemctl", "start", "--no-block", "ssc-db-files.service"], check=True)
time.sleep(1)
drop_in.unlink()
subprocess.run(["systemctl", "daemon-reload"], check=True)
(folder / "a.webp").write_bytes(webp("during a run"))
assert command(*picture) == {"updated"}
assert opened(webp("during a run")), "papers.sh was done before the file was on the disk"
subprocess.run(["systemctl", "start", "ssc-db-files.timer"], check=True)
PY

# Deactivating U0MEM01 via members.sh set must delete their active session and clear account cleanly with --account none.
in_box env SUDO_USER=ssc-admin bash "$SRC/deploy/members.sh" set U0MEM01 --active no --account none >/dev/null \
  || fail "members.sh set --active no --account none failed"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c "select count(*) from ssc.sessions s join ssc.members m on m.id = s.member_id where m.slack_user_id = 'U0MEM01'")" = 0 ] \
  || fail "members.sh set --active no did not delete active sessions"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c "select coalesce(linux_account, 'NULL') from ssc.members where slack_user_id = 'U0MEM01'")" = NULL ] \
  || fail "members.sh set --account none did not clear linux_account"

# Re-importing a TSV containing an inactive member says active=no and does not bring them back.
inactive_plan=$(printf '%s' "$roster_tsv" | docker exec -i "$BOX" env SUDO_USER=ssc-admin bash "$SRC/deploy/members.sh" import --plan) \
  || fail "members.sh import --plan with inactive member failed"
printf '%s\n' "$inactive_plan" | grep -qx 'line 2: unchanged: role=superadmin, account=ssc01, active=yes' \
  || fail "unexpected line for the active member: $inactive_plan"
printf '%s\n' "$inactive_plan" | grep -qx 'line 3: unchanged: role=member, account=-, active=no' \
  || fail "unexpected line for the inactive member: $inactive_plan"
inactive_upd_tsv=$(printf 'slack_user_id\temail\tdisplay_name\tlinux_account\trole\nU0BOOT01\tboot.top@example.com\tBoot Top\tssc01\tsuperadmin\nU0MEM01\tmem.one@example.com\tMember One Renamed\t\t\n')
inactive_upd=$(printf '%s' "$inactive_upd_tsv" | docker exec -i "$BOX" env SUDO_USER=ssc-admin bash "$SRC/deploy/members.sh" import --plan) \
  || fail "members.sh import --plan update with inactive member failed"
printf '%s\n' "$inactive_upd" | grep -qx 'line 3: updated (display_name): role=member, account=-, active=no' \
  || fail "unexpected line for the renamed member: $inactive_upd"

# 5. restore.sh --replace preserves ssc_ax_app, ssc_tcad_app, TLS 1.3 remote access, and nginx.
run_backup_service
dep1b_dump=$(in_box bash -c 'ls -1 /var/backups/ssc-db/local/ssc-db-*.dump | sort | tail -n 1')
in_box bash "$SRC/deploy/restore.sh" "$dep1b_dump" --replace >/dev/null \
  || fail "restore.sh --replace failed with DE-P1b active"
docker exec -e PGPASSWORD="$ax_pw" "$CLIENT" psql -X -q -At -v ON_ERROR_STOP=1 \
  "host=db-test.example.invalid hostaddr=$address port=5432 dbname=ssc user=ssc_ax_app sslmode=verify-full sslrootcert=/tmp/ca.crt" \
  -c "select count(*) from ssc.ax_members()" | grep -Eq '^[1-9][0-9]*$' \
  || fail "ssc_ax_app remote TLS call failed after restore.sh --replace"
docker exec -e PGPASSWORD="$tcad_pw" "$CLIENT" psql -X -q -At -v ON_ERROR_STOP=1 \
  "host=db-test.example.invalid hostaddr=$address port=5432 dbname=ssc user=ssc_tcad_app sslmode=verify-full sslrootcert=/tmp/ca.crt" \
  -c "select ssc.tcad_machines('ssc01', now(), now() + interval '1 hour')->>'result'" | grep -qx 'ok' \
  || fail "ssc_tcad_app remote TLS call failed after restore.sh --replace"
[ "$(in_box curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8080/healthz)" = 200 ] \
  || fail "nginx /healthz failed after restore.sh --replace"
verify >/dev/null || fail "verify.py failed after DE-P1b restore.sh --replace"

# 6. ip_nonlocal_bind boot resilience:
#    (a) Any legacy ssc-network-wait.conf drop-in is removed by set-pg-access.sh.
#    (b) With a configured listen IP absent from the host, systemctl restart postgresql succeeds and Unix socket works.
#    (c) Once that IP is attached to the interface, remote TLS 1.3 succeeds WITHOUT restarting PostgreSQL.
in_box bash -c '
  set -euo pipefail
  command -v ip >/dev/null 2>&1 || dnf -q -y install iproute >/dev/null
  mkdir -p /etc/systemd/system/postgresql.service.d
  printf "[Service]\nExecStartPre=/bin/false\n" > /etc/systemd/system/postgresql.service.d/ssc-network-wait.conf
  systemctl daemon-reload
'
iface_cidr=$(in_box bash -c "ip -4 -o addr show | awk '\$4 ~ /^${address}\// {print \$2, \$4; exit}'")
box_iface=$(printf '%s\n' "$iface_cidr" | awk '{print $1}')
box_prefix=$(printf '%s\n' "$iface_cidr" | awk '{print $2}' | cut -d/ -f2)
[ -n "$box_iface" ] && [ -n "$box_prefix" ] || fail "could not determine box interface/prefix for $address"
late_ip="${address%.*}.250"
[ "$late_ip" != "$address" ] && [ "$late_ip" != "$client_ip" ] || late_ip="${address%.*}.249"

in_box ip addr add "${late_ip}/${box_prefix}" dev "$box_iface"
with_late_ip=(bash "$SRC/deploy/set-pg-access.sh"
  --ax-listen-ip "$address" --ax-client-ip "$client_ip"
  --control-listen-ip "$address" --control-pc-ip 192.0.2.33
  --control-listen-ip "$late_ip" --control-laptop-ip "$client_ip"
  --tcad-listen-ip "$late_ip" --tcad-client-ip "$client_ip")
# Here a run dies again. The new address needs a restart, which the next run has to make up for.
! in_box env PATH="$cut_path" "${with_late_ip[@]}" >/dev/null 2>&1 || fail "the run was not cut off"
in_box "${with_late_ip[@]}" >/dev/null || fail "set-pg-access.sh with secondary listen IP failed"
in_box rm -r /tmp/cut
in_box cat /root/ssc-db-access/control-laptop | docker exec -i "$CLIENT" bash -c '
  read -r PGPASSWORD; export PGPASSWORD
  psql "host=db-test.example.invalid hostaddr=$1 dbname=ssc user=ssc_control_laptop sslmode=verify-full sslrootcert=/tmp/ca.crt" \
    -XAtq -v ON_ERROR_STOP=1 -c "select 1"
' _ "$late_ip" | grep -qx 1 || fail "the laptop's login failed on the second control address"
if in_box test -e /etc/systemd/system/postgresql.service.d/ssc-network-wait.conf; then
  fail "set-pg-access.sh did not remove legacy ssc-network-wait.conf drop-in"
fi
[ "$(in_box cat /proc/sys/net/ipv4/ip_nonlocal_bind)" = 1 ] \
  || fail "net.ipv4.ip_nonlocal_bind is not 1"
# Confirm typo check still rejects an unassigned IP even with ip_nonlocal_bind = 1.
if in_box bash "$SRC/deploy/set-pg-access.sh" \
  --ax-listen-ip 192.0.2.99 --ax-client-ip "$client_ip" >/dev/null 2>&1; then
  fail "set-pg-access.sh accepted unassigned IP after ip_nonlocal_bind = 1"
fi

# Detach late_ip, restart PostgreSQL, and verify local socket + PostgREST work with late_ip absent.
in_box ip addr del "${late_ip}/${box_prefix}" dev "$box_iface"
in_box systemctl restart postgresql || fail "postgresql restart failed when secondary listen IP was absent"
[ "$(in_box runuser -u postgres -- psql -X -At -d ssc -c 'select 1')" = 1 ] \
  || fail "local Unix socket query failed while secondary listen IP was absent"
wait_for 30 verify
pg_pid_nonlocal=$(in_box systemctl show -p MainPID --value postgresql)

# Attach late_ip back WITHOUT restarting PostgreSQL and verify remote TLS 1.3 works on late_ip.
in_box ip addr add "${late_ip}/${box_prefix}" dev "$box_iface"
docker exec -e PGPASSWORD="$tcad_pw" "$CLIENT" psql -X -q -At -v ON_ERROR_STOP=1 \
  "host=db-test.example.invalid hostaddr=$late_ip port=5432 dbname=ssc user=ssc_tcad_app sslmode=verify-full sslrootcert=/tmp/ca.crt" \
  -c "select ssc.tcad_machines('ssc01', now(), now() + interval '1 hour')->>'result'" | grep -qx 'ok' \
  || fail "remote TLS 1.3 to newly attached IP failed without PostgreSQL restart"
[ "$(in_box systemctl show -p MainPID --value postgresql)" = "$pg_pid_nonlocal" ] \
  || fail "PostgreSQL PID changed unexpectedly"
in_box ip addr del "${late_ip}/${box_prefix}" dev "$box_iface"

printf '\nok: %s\n' "$IMAGE"
