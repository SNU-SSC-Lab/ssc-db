#!/usr/bin/env bash
# Install PostgreSQL 16 and PostgREST on the DB machine and apply this checkout's migrations and functions.
# Run as root from a checkout the postgres user can read:
#   sudo bash /opt/ssc-db/deploy/install.sh
# A second run leaves a finished install as it is. deploy/README.md lists what lands on the disk.
set -euo pipefail
umask 022
ROOT=$(cd "$(dirname "$0")/.." && pwd)

POSTGRES_MAJOR=16
POSTGREST_VERSION=16.8
POSTGREST_SHA256=b71a3d14938c9539d04080d14ecfb21bf2ee010feb8f20261abd38eabcaf2fac
UV_VERSION=0.14.0
UV_SHA256=5ef099434875a9c9178db4c6d058b829f9b0619aaf9258ee38dec848acc216b9

DATABASE=ssc
# PostgREST logs in over the Unix socket with peer authentication, which needs the system user and
# the database role to share one name. No database password exists.
REST_ROLE=ssc_rest
PGDATA=/var/lib/pgsql/data
SOCKET=/run/postgresql
SECRET_FILE=/etc/ssc-db/postgrest.env
JWKS_FILE=/etc/ssc-db/jwt.jwks
SITE_KEY_MAP=/etc/ssc-db/nginx-site-key.map
FILES_KEY_MAP=/etc/ssc-db/nginx-files-key.map
# This file exists while PostgREST still has to be restarted. It is written before a file that the
# service uses changes, so a run that dies before the restart leaves the restart to the next run.
RESTART_PENDING=/etc/ssc-db/restart-pending
NGINX_RELOAD_PENDING=/etc/ssc-db/nginx-reload-pending
SSHD_RELOAD_PENDING=/etc/ssc-db/sshd-reload-pending
UNIT=ssc-postgrest.service
NGINX_CONF=/etc/nginx/nginx.conf
NGINX_SITE_CONF=/etc/nginx/conf.d/ssc-db.conf
BACKUP_ROOT=/var/backups/ssc-db
BACKUP_LOCAL=$BACKUP_ROOT/local
BACKUP_EXPORT=$BACKUP_ROOT/export
BACKUP_USER=ssc-backup
BACKUP_SSHD_CONF=/etc/ssh/sshd_config.d/50-ssc-backup.conf
AUTH_KEYS_DIR=/etc/ssh/authorized_keys
BACKUP_SERVICE=ssc-db-backup.service
BACKUP_TIMER=ssc-db-backup.timer
FILES=/srv/ssc/files
FILES_SERVICE=ssc-db-files.service
FILES_TIMER=ssc-db-files.timer
VERIFY_SERVICE=ssc-db-verify.service
VERIFY_TIMER=ssc-db-verify.timer
PYTHON=/usr/bin/python3.12
UV=/usr/local/bin/uv
POSTGREST=/usr/local/bin/postgrest

die() { printf 'install: %s\n' "$*" >&2; exit 1; }
step() { printf '== %s\n' "$*"; }
as_postgres() { runuser -u postgres -- "$@"; }
sql() { as_postgres psql -X -q -At -v ON_ERROR_STOP=1 -d "$1" -c "$2"; }
new_key() { head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
version_of() { "$1" --version 2>/dev/null | awk 'NR == 1 {print $2}'; }
same_content() { [ -f "$2" ] && [ "$(sha256sum < "$1")" = "$(sha256sum < "$2")" ]; }
fetch() { # fetch <url> <sha256> <file>
  curl -fsSL --retry 3 -o "$3" "$1"
  echo "$2  $3" | sha256sum -c --quiet - || die "$1 does not match its pinned checksum"
}

[ "$(id -u)" = 0 ] || die "run as root"
[ "$(uname -m)" = x86_64 ] || die "the pinned PostgREST and uv builds are for x86_64"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

step "packages"
packages=()
if ! command -v postgresql-setup >/dev/null; then
  # Rocky 8 and 9 offer PostgreSQL as module streams. Rocky 10 ships 16 as its only version.
  if dnf -q module list postgresql >/dev/null 2>&1; then dnf -q -y module enable "postgresql:$POSTGRES_MAJOR"; fi
  packages+=(postgresql-server)
fi
[ -x "$PYTHON" ] || packages+=("$PYTHON")
for tool in curl tar xz openssl; do command -v "$tool" >/dev/null || packages+=("$tool"); done
command -v nginx >/dev/null || packages+=(nginx)
[ -e /usr/bin/dnf-automatic ] || packages+=(dnf-automatic)
[ "${#packages[@]}" -eq 0 ] || dnf -q -y install "${packages[@]}"
installed=$(postgres --version | awk '{print $NF}')
[ "${installed%%.*}" = "$POSTGRES_MAJOR" ] || die "PostgreSQL $installed is installed; the tests cover version $POSTGRES_MAJOR"

step "security updates"
same_content "$ROOT/deploy/dnf-automatic.conf" /etc/dnf/automatic.conf || install -m 0644 "$ROOT/deploy/dnf-automatic.conf" /etc/dnf/automatic.conf
systemctl enable -q --now dnf-automatic.timer

step "PostgreSQL cluster"
if [ ! -s "$PGDATA/PG_VERSION" ]; then
  # initdb takes the encoding from the locale. A machine with no locale set would get SQL_ASCII.
  PGSETUP_INITDB_OPTIONS="--encoding=UTF8 --locale=C.UTF-8" postgresql-setup --initdb >/dev/null
fi
[ "$(cat "$PGDATA/PG_VERSION")" = "$POSTGRES_MAJOR" ] || die "the cluster in $PGDATA is version $(cat "$PGDATA/PG_VERSION")"
systemctl enable -q --now postgresql

step "database $DATABASE"
[ "$(sql postgres "select 1 from pg_database where datname = '$DATABASE'")" = 1 ] \
  || as_postgres createdb --encoding=UTF8 --locale=C.UTF-8 --template=template0 "$DATABASE"
[ "$(sql "$DATABASE" "show server_encoding")" = UTF8 ] || die "database $DATABASE is not UTF8"

step "migrations"
if [ "$(version_of "$UV")" != "$UV_VERSION" ]; then
  fetch "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-x86_64-unknown-linux-gnu.tar.gz" "$UV_SHA256" "$work/uv.tar.gz"
  tar -xzf "$work/uv.tar.gz" -C "$work"
  install -m 0755 "$work/uv-x86_64-unknown-linux-gnu/uv" "$UV"
fi
cd "$ROOT"
UV_PYTHON=$PYTHON UV_PYTHON_DOWNLOADS=never "$UV" sync --frozen --no-dev --quiet
as_postgres test -r migrations.lock || die "the postgres user cannot read $ROOT; put the checkout under /opt"
# The owner connects as the postgres system user over the socket, so this address holds no secret.
as_postgres env DATABASE_URL="postgresql:///$DATABASE?host=$SOCKET" .venv/bin/python -m ssc_db.migrate

step "roles for PostgREST"
id -u "$REST_ROLE" >/dev/null 2>&1 || useradd --system --no-create-home --shell /sbin/nologin "$REST_ROLE"
as_postgres psql -X -q -v ON_ERROR_STOP=1 -d "$DATABASE" <<SQL
set client_min_messages = warning;
do \$\$ begin
  if not exists (select from pg_roles where rolname = 'web_anon') then create role web_anon nologin; end if;
  if not exists (select from pg_roles where rolname = '$REST_ROLE') then create role $REST_ROLE login noinherit; end if;
end \$\$;
-- PostgREST serves the site only. ax-server and the TCAD agent call their functions over a
-- PostgreSQL connection, so this login gets no membership in ssc_ax or ssc_tcad.
-- deploy/verify.py checks that it stays that way.
grant ssc_web, web_anon to $REST_ROLE;
SQL
as_postgres .venv/bin/python deploy/entrance_lib.py time-limits

step "PostgREST $POSTGREST_VERSION"
install -d -m 0755 "$(dirname "$SECRET_FILE")"
if [ "$(version_of "$POSTGREST")" != "$POSTGREST_VERSION" ]; then
  fetch "https://github.com/PostgREST/postgrest/releases/download/v$POSTGREST_VERSION/postgrest-v$POSTGREST_VERSION-linux-static-x86-64.tar.xz" \
    "$POSTGREST_SHA256" "$work/postgrest.tar.xz"
  tar -xJf "$work/postgrest.tar.xz" -C "$work"
  touch "$RESTART_PENDING"
  install -m 0755 "$work/postgrest" "$POSTGREST"
fi

step "JWT JWKS"
jwks_status=$("$ROOT/.venv/bin/python" "$ROOT/deploy/jwt_lib.py" init-or-migrate \
  --jwks "$JWKS_FILE" --env-file "$SECRET_FILE" --group "$REST_ROLE")
if [ "$jwks_status" != unchanged ]; then
  touch "$RESTART_PENDING"
fi
chown "root:$REST_ROLE" "$JWKS_FILE"
chmod 0640 "$JWKS_FILE"

printf 'PGRST_JWT_SECRET=@%s\n' "$JWKS_FILE" > "$work/postgrest.env"
if ! same_content "$work/postgrest.env" "$SECRET_FILE"; then
  touch "$RESTART_PENDING"
  (umask 077; install -m 0600 -o root -g root "$work/postgrest.env" "$SECRET_FILE")
fi
chown root:root "$SECRET_FILE"
chmod 0600 "$SECRET_FILE"

step "service"
if ! same_content "deploy/$UNIT" "/etc/systemd/system/$UNIT"; then
  touch "$RESTART_PENDING"
  install -m 0644 "deploy/$UNIT" "/etc/systemd/system/$UNIT"
fi
[ ! -e "$RESTART_PENDING" ] || systemctl daemon-reload
systemctl enable -q "$UNIT"
if ! systemctl is-active -q "$UNIT"; then
  systemctl start "$UNIT"
elif [ -e "$RESTART_PENDING" ]; then
  systemctl restart "$UNIT"
else
  # The steps above may have added functions and time limits. PostgREST reads the schema again on the first signal and
  # the settings of the roles on the second one, and goes on answering.
  systemctl reload "$UNIT"
  systemctl kill --signal=USR2 --kill-who=main "$UNIT"
fi
rm -f "$RESTART_PENDING"

step "nginx reverse proxy"
if [ ! -s "$SITE_KEY_MAP" ]; then
  touch "$NGINX_RELOAD_PENDING"
  site_key=$(new_key)
  (
    umask 077
    cat > "$work/nginx-site-key.map" <<EOF
# Site boundary key(s) checked by nginx before limit_req.
# To rotate without downtime, add a second line, reload nginx, update the site, then remove the old line.
"$site_key" 1;
EOF
    install -m 0640 -o root -g nginx "$work/nginx-site-key.map" "$SITE_KEY_MAP"
  )
fi
if [ ! -s "$FILES_KEY_MAP" ]; then
  touch "$NGINX_RELOAD_PENDING"
  files_key=$(new_key)
  (
    umask 077
    cat > "$work/nginx-files-key.map" <<EOF
# The key that signs the addresses of the files. The site has the same one.
# To rotate, remove this file, run install.sh and update the site. Addresses signed before stop working.
default "$files_key";
EOF
    install -m 0640 -o root -g nginx "$work/nginx-files-key.map" "$FILES_KEY_MAP"
  )
fi
chown root:nginx "$SITE_KEY_MAP" "$FILES_KEY_MAP"
chmod 0640 "$SITE_KEY_MAP" "$FILES_KEY_MAP"

nginx_main_updated=0
nginx_site_updated=0
nginx_main_prev=""
nginx_site_prev=""
nginx_reload_was_pending=0
[ -e "$NGINX_RELOAD_PENDING" ] && nginx_reload_was_pending=1

if ! same_content "deploy/nginx.conf" "$NGINX_CONF"; then
  if [ -f "$NGINX_CONF" ]; then
    nginx_main_prev="$work/nginx.conf.prev"
    cp -p "$NGINX_CONF" "$nginx_main_prev"
  fi
  touch "$NGINX_RELOAD_PENDING"
  install -m 0644 -o root -g root "deploy/nginx.conf" "$NGINX_CONF"
  nginx_main_updated=1
fi
if ! same_content "deploy/nginx-ssc-db.conf" "$NGINX_SITE_CONF"; then
  if [ -f "$NGINX_SITE_CONF" ]; then
    nginx_site_prev="$work/ssc-db.conf.prev"
    cp -p "$NGINX_SITE_CONF" "$nginx_site_prev"
  fi
  touch "$NGINX_RELOAD_PENDING"
  install -m 0644 -o root -g root "deploy/nginx-ssc-db.conf" "$NGINX_SITE_CONF"
  nginx_site_updated=1
fi
if ! nginx_err=$(nginx -t 2>&1); then
  printf '%s\n' "$nginx_err" >&2
  if [ "$nginx_main_updated" = 1 ] || [ "$nginx_site_updated" = 1 ]; then
    if [ "$nginx_main_updated" = 1 ]; then
      if [ -n "$nginx_main_prev" ]; then cp -p "$nginx_main_prev" "$NGINX_CONF"; else rm -f "$NGINX_CONF"; fi
    fi
    if [ "$nginx_site_updated" = 1 ]; then
      if [ -n "$nginx_site_prev" ]; then cp -p "$nginx_site_prev" "$NGINX_SITE_CONF"; else rm -f "$NGINX_SITE_CONF"; fi
    fi
    [ "$nginx_reload_was_pending" = 1 ] || rm -f "$NGINX_RELOAD_PENDING"
    die "nginx -t failed after updating nginx config; reverted config"
  fi
  die "nginx -t failed (existing nginx config invalid)"
fi
if command -v selinuxenabled >/dev/null 2>&1 && selinuxenabled; then
  if command -v getsebool >/dev/null 2>&1 && command -v setsebool >/dev/null 2>&1; then
    if ! getsebool httpd_can_network_connect 2>/dev/null | grep -q -- '--> on$'; then
      setsebool -P httpd_can_network_connect 1
    fi
  fi
fi
systemctl enable -q nginx
if ! systemctl is-active -q nginx; then
  systemctl start nginx
elif [ -e "$NGINX_RELOAD_PENDING" ]; then
  systemctl reload nginx
fi
rm -f "$NGINX_RELOAD_PENDING"

step "backup, files of the records and the daily check"
id -u "$BACKUP_USER" >/dev/null 2>&1 || useradd --system --no-create-home --shell /sbin/nologin "$BACKUP_USER"
install -d -m 0755 -o root -g root "$BACKUP_ROOT"
install -d -m 0700 -o postgres -g postgres "$BACKUP_LOCAL"
# A name in a folder of postgres can be a link, and root would change the owner of what it points to. So postgres itself
# makes the folders there.
as_postgres install -d -m 0700 "$BACKUP_LOCAL/failed"
# Chown before chmod 2750 so the setgid bit stays set (postgres is not in group ssc-backup).
install -d -m 0750 -o postgres -g "$BACKUP_USER" "$BACKUP_EXPORT"
chown "postgres:$BACKUP_USER" "$BACKUP_EXPORT"
chmod 2750 "$BACKUP_EXPORT"
# files.py may run at this moment, so these two never lose their setgid bit. It gives the files their group.
# Only a member of the group keeps that bit, and postgres is one for this command.
runuser -u postgres -g postgres -G "$BACKUP_USER" -- install -d -m 2750 -g "$BACKUP_USER" "$BACKUP_EXPORT/files"
install -d -m 0755 -o root -g root "$(dirname "$FILES")"
install -d -m 2750 -o postgres -g nginx "$FILES"
if command -v selinuxenabled >/dev/null 2>&1 && selinuxenabled; then
  # Without this label nginx may not read under /srv. New files take the label of their folder.
  command -v semanage >/dev/null || dnf -q -y install policycoreutils-python-utils
  semanage fcontext --list --locallist | grep -F "$FILES(/.*)?" >/dev/null \
    || semanage fcontext --add --type httpd_sys_content_t "$FILES(/.*)?"
  restorecon -R "$FILES"
fi
install -d -m 0755 -o root -g root "$AUTH_KEYS_DIR"
[ -d /etc/ssh/sshd_config.d ] || install -d -m 0700 -o root -g root /etc/ssh/sshd_config.d
sshd_prev=""
sshd_updated=0
sshd_reload_was_pending=0
[ -e "$SSHD_RELOAD_PENDING" ] && sshd_reload_was_pending=1
if ! same_content "deploy/50-ssc-backup.conf" "$BACKUP_SSHD_CONF"; then
  if [ -f "$BACKUP_SSHD_CONF" ]; then
    sshd_prev="$work/50-ssc-backup.conf.prev"
    cp -p "$BACKUP_SSHD_CONF" "$sshd_prev"
  fi
  touch "$SSHD_RELOAD_PENDING"
  install -m 0644 -o root -g root "deploy/50-ssc-backup.conf" "$BACKUP_SSHD_CONF"
  sshd_updated=1
fi
if command -v sshd >/dev/null 2>&1; then
  sshd_can_test=0
  if systemctl is-active -q sshd 2>/dev/null || compgen -G '/etc/ssh/ssh_host_*_key' >/dev/null; then
    sshd_can_test=1
  fi
  if [ "$sshd_can_test" = 1 ]; then
    revert_sshd_conf() {
      if [ "$sshd_updated" = 1 ]; then
        if [ -n "$sshd_prev" ]; then
          cp -p "$sshd_prev" "$BACKUP_SSHD_CONF"
        else
          rm -f "$BACKUP_SSHD_CONF"
        fi
        [ "$sshd_reload_was_pending" = 1 ] || rm -f "$SSHD_RELOAD_PENDING"
        return 0
      fi
      return 1
    }
    if ! sshd -t; then
      if revert_sshd_conf; then
        die "sshd -t failed after installing $BACKUP_SSHD_CONF; reverted config"
      fi
      die "sshd -t failed (existing sshd config invalid; $BACKUP_SSHD_CONF was not changed)"
    fi
    if ! "$ROOT/.venv/bin/python" "$ROOT/deploy/backup_lib.py" check-sshd-effective \
      --conf "$ROOT/deploy/50-ssc-backup.conf" --user "$BACKUP_USER" >/dev/null; then
      if revert_sshd_conf; then
        die "sshd does not apply $BACKUP_SSHD_CONF for $BACKUP_USER (check Include or earlier Match); reverted config"
      fi
      die "sshd does not apply $BACKUP_SSHD_CONF for $BACKUP_USER (check Include /etc/ssh/sshd_config.d/*.conf or earlier Match)"
    fi
  fi
  if systemctl is-active -q sshd 2>/dev/null && [ -e "$SSHD_RELOAD_PENDING" ]; then
    systemctl reload sshd
    rm -f "$SSHD_RELOAD_PENDING"
  fi
fi
backup_reload=0
for unit in "$BACKUP_SERVICE" "$BACKUP_TIMER" "$FILES_SERVICE" "$FILES_TIMER" "$VERIFY_SERVICE" "$VERIFY_TIMER"; do
  if ! same_content "deploy/$unit" "/etc/systemd/system/$unit"; then
    install -m 0644 "deploy/$unit" "/etc/systemd/system/$unit"
    backup_reload=1
  fi
done
[ "$backup_reload" = 0 ] || systemctl daemon-reload
for timer in "$BACKUP_TIMER" "$FILES_TIMER" "$VERIFY_TIMER"; do
  if ! systemctl is-enabled -q "$timer" 2>/dev/null; then
    systemctl enable -q "$timer"
  fi
  if ! systemctl is-active -q "$timer" 2>/dev/null; then
    systemctl start "$timer"
  fi
done

step "checks"
.venv/bin/python deploy/verify.py --warn-stale-backup
echo "installed: PostgreSQL $installed, PostgREST $POSTGREST_VERSION, database $DATABASE"
