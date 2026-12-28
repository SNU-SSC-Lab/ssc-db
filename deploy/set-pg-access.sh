#!/usr/bin/env bash
# Configure role-scoped PostgreSQL TLS 1.3 TCP access (ssc_ax_app and optional ssc_tcad_app),
# hostssl /32 pg_hba.conf, and boot-time interface wait drop-in. Pass every active caller's flags
# on each run; pg_hba.conf and ssc-pg-access.conf are rendered declaratively. Idempotent when
# re-run with the same flags (keeps passwords and PostgreSQL PID unless listen/ssl changed).
#   sudo bash /opt/ssc-db/deploy/set-pg-access.sh \
#     --ax-listen-ip <ip> --ax-client-ip <ip> [--rotate-ax-password] [--ax-password-out <file>] \
#     [--tcad-listen-ip <ip> --tcad-client-ip <ip> [--rotate-tcad-password] [--tcad-password-out <file>]] \
#     [--wait-tailscale]
set -euo pipefail
umask 077
ROOT=$(cd "$(dirname "$0")/.." && pwd)

PGDATA=${SSC_DB_PGDATA:-/var/lib/pgsql/data}
PGCONF=$PGDATA/postgresql.conf
PGCONFD=$PGDATA/conf.d
PGACCESS_CONF=$PGCONFD/ssc-pg-access.conf
PGHBA=$PGDATA/pg_hba.conf
TLS_CERT=/etc/ssc-db/pg-tls/server.crt
TLS_KEY=/etc/ssc-db/pg-tls/server.key
DROPIN_DIR=/etc/systemd/system/postgresql.service.d
DROPIN_FILE=$DROPIN_DIR/ssc-network-wait.conf
LOCK_DIR=/run/ssc-db
LOCK_FILE=$LOCK_DIR/set-pg-access.lock
PYTHON="$ROOT/.venv/bin/python"

die() { printf 'set-pg-access: %s\n' "$*" >&2; exit 1; }
as_postgres() { runuser -u postgres -- "$@"; }
same_content() { [ -f "$2" ] && [ "$(sha256sum < "$1")" = "$(sha256sum < "$2")" ]; }

[ "$(id -u)" = 0 ] || die "run as root"
[ -x "$PYTHON" ] || die "run deploy/install.sh first ($PYTHON missing)"

AX_LISTEN_IP=""
AX_CLIENT_IP=""
ROTATE_AX=0
AX_PW_OUT=""
TCAD_LISTEN_IP=""
TCAD_CLIENT_IP=""
ROTATE_TCAD=0
TCAD_PW_OUT=""
WAIT_TAILSCALE=0

while [ "$#" -gt 0 ]; do
  case "$1" in
    --ax-listen-ip) [ "$#" -ge 2 ] || die "missing value for $1"; AX_LISTEN_IP=$2; shift 2 ;;
    --ax-client-ip) [ "$#" -ge 2 ] || die "missing value for $1"; AX_CLIENT_IP=$2; shift 2 ;;
    --rotate-ax-password) ROTATE_AX=1; shift ;;
    --ax-password-out) [ "$#" -ge 2 ] || die "missing value for $1"; AX_PW_OUT=$2; shift 2 ;;
    --tcad-listen-ip) [ "$#" -ge 2 ] || die "missing value for $1"; TCAD_LISTEN_IP=$2; shift 2 ;;
    --tcad-client-ip) [ "$#" -ge 2 ] || die "missing value for $1"; TCAD_CLIENT_IP=$2; shift 2 ;;
    --rotate-tcad-password) ROTATE_TCAD=1; shift ;;
    --tcad-password-out) [ "$#" -ge 2 ] || die "missing value for $1"; TCAD_PW_OUT=$2; shift 2 ;;
    --wait-tailscale) WAIT_TAILSCALE=1; shift ;;
    *) die "unknown argument: $1" ;;
  esac
done

[ -f "$TLS_CERT" ] && [ -f "$TLS_KEY" ] \
  || die "TLS certificate/key missing ($TLS_CERT, $TLS_KEY); run deploy/set-certificate.sh first"

install -d -m 0700 -o root -g root "$LOCK_DIR"
exec 9>"$LOCK_FILE"
flock -n 9 || die "another set-pg-access run is already in progress"

work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

render_args=(
  "$ROOT/deploy/entrance_lib.py" render-pg-access
  --python-bin "$PYTHON"
  --script-path "$ROOT/deploy/entrance_lib.py"
  --conf-out "$work/ssc-pg-access.conf"
  --hba-out "$work/pg_hba.conf"
  --dropin-out "$work/ssc-network-wait.conf"
)
[ -z "$AX_LISTEN_IP" ] || render_args+=(--ax-listen-ip "$AX_LISTEN_IP" --ax-client-ip "$AX_CLIENT_IP")
[ -z "$TCAD_LISTEN_IP" ] || render_args+=(--tcad-listen-ip "$TCAD_LISTEN_IP" --tcad-client-ip "$TCAD_CLIENT_IP")
[ "$WAIT_TAILSCALE" = 0 ] || render_args+=(--wait-tailscale)
"$PYTHON" "${render_args[@]}"

unique_listen_ips=$(printf '%s\n' "$AX_LISTEN_IP" "$TCAD_LISTEN_IP" | awk 'NF && !seen[$0]++')
# shellcheck disable=SC2086
"$PYTHON" "$ROOT/deploy/entrance_lib.py" wait-ips --timeout 0 $unique_listen_ips \
  || die "one or more listen IPs are not assigned to any interface on this host"

preflight_login_role() { # preflight_login_role <login_role> <group_role> <rotate_flag> <out_file> <flag_name>
  local login_role=$1 group_role=$2 rotate_flag=$3 out_file=$4 flag_name=$5
  local has_group has_login
  has_group=$(as_postgres psql -X -q -At -d ssc -c "select 1 from pg_roles where rolname = '$group_role'")
  [ "$has_group" = 1 ] || die "group role $group_role does not exist in PostgreSQL; run migrations first"
  has_login=$(as_postgres psql -X -q -At -d ssc -c "select 1 from pg_roles where rolname = '$login_role'")
  if [ "$has_login" != 1 ] || [ "$rotate_flag" = 1 ]; then
    [ -n "$out_file" ] || die "pass $flag_name <file> when creating or rotating $login_role"
  fi
}

[ -z "$AX_LISTEN_IP" ] || preflight_login_role ssc_ax_app ssc_ax "$ROTATE_AX" "$AX_PW_OUT" --ax-password-out
[ -z "$TCAD_LISTEN_IP" ] || preflight_login_role ssc_tcad_app ssc_tcad "$ROTATE_TCAD" "$TCAD_PW_OUT" --tcad-password-out

write_secret_file() { # write_secret_file <dest_path> <secret>
  local dest=$1 secret=$2 parent tmp_pw
  parent=$(dirname "$dest")
  [ -d "$parent" ] || install -d -m 0700 -o root -g root "$parent"
  tmp_pw=$(umask 077 && mktemp "$parent/.ssc-pw.XXXXXX")
  chmod 0600 "$tmp_pw"
  printf '%s\n' "$secret" > "$tmp_pw"
  mv -f "$tmp_pw" "$dest"
}

ensure_login_role() { # ensure_login_role <login_role> <group_role> <rotate_flag> <out_file>
  local login_role=$1 group_role=$2 rotate_flag=$3 out_file=$4
  local has_login pw
  has_login=$(as_postgres psql -X -q -At -d ssc -c "select 1 from pg_roles where rolname = '$login_role'")
  if [ "$has_login" != 1 ] || [ "$rotate_flag" = 1 ]; then
    pw=$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')
    printf '%s' "$pw" | as_postgres "$PYTHON" "$ROOT/deploy/entrance_lib.py" ensure-login-role \
      --socket /run/postgresql --database ssc \
      --login-role "$login_role" --group-role "$group_role" --set-password-stdin
    write_secret_file "$out_file" "$pw"
    printf 'set password for %s (written to %s with mode 0600)\n' "$login_role" "$out_file"
  else
    as_postgres "$PYTHON" "$ROOT/deploy/entrance_lib.py" ensure-login-role \
      --socket /run/postgresql --database ssc \
      --login-role "$login_role" --group-role "$group_role"
  fi
}

[ -z "$AX_LISTEN_IP" ] || ensure_login_role ssc_ax_app ssc_ax "$ROTATE_AX" "$AX_PW_OUT"
[ -z "$TCAD_LISTEN_IP" ] || ensure_login_role ssc_tcad_app ssc_tcad "$ROTATE_TCAD" "$TCAD_PW_OUT"

# Back up existing PostgreSQL and systemd files so a failed restart/reload leaves the service healthy.
mkdir -m 0700 "$work/prev"
had_pgconf_bak=0; cp -p "$PGCONF" "$work/prev/postgresql.conf" && had_pgconf_bak=1
had_pgaccess=0; [ -f "$PGACCESS_CONF" ] && cp -p "$PGACCESS_CONF" "$work/prev/ssc-pg-access.conf" && had_pgaccess=1
had_pghba=0; [ -f "$PGHBA" ] && cp -p "$PGHBA" "$work/prev/pg_hba.conf" && had_pghba=1
had_dropin=0; [ -f "$DROPIN_FILE" ] && cp -p "$DROPIN_FILE" "$work/prev/ssc-network-wait.conf" && had_dropin=1

rollback_pg_config() {
  [ "$had_pgconf_bak" = 1 ] && install -m 0600 -o postgres -g postgres "$work/prev/postgresql.conf" "$PGCONF"
  if [ "$had_pgaccess" = 1 ]; then
    install -m 0600 -o postgres -g postgres "$work/prev/ssc-pg-access.conf" "$PGACCESS_CONF"
  else
    rm -f "$PGACCESS_CONF"
  fi
  if [ "$had_pghba" = 1 ]; then
    install -m 0600 -o postgres -g postgres "$work/prev/pg_hba.conf" "$PGHBA"
  fi
  if [ "$had_dropin" = 1 ]; then
    install -m 0644 -o root -g root "$work/prev/ssc-network-wait.conf" "$DROPIN_FILE"
  else
    rm -f "$DROPIN_FILE"
  fi
  systemctl daemon-reload >/dev/null 2>&1 || true
  systemctl restart postgresql >/dev/null 2>&1 || true
}

pg_need_restart=0
pg_need_reload=0

install -d -m 0700 -o postgres -g postgres "$PGCONFD"
if ! grep -Eq "^[[:space:]]*include_dir[[:space:]]*=[[:space:]]*'conf\.d'" "$PGCONF"; then
  printf "\ninclude_dir = 'conf.d'\n" >> "$PGCONF"
  pg_need_restart=1
fi
if ! same_content "$work/ssc-pg-access.conf" "$PGACCESS_CONF"; then
  install -m 0600 -o postgres -g postgres "$work/ssc-pg-access.conf" "$PGACCESS_CONF"
  pg_need_restart=1
fi
if ! same_content "$work/pg_hba.conf" "$PGHBA"; then
  install -m 0600 -o postgres -g postgres "$work/pg_hba.conf" "$PGHBA"
  pg_need_reload=1
fi

install -d -m 0755 -o root -g root "$DROPIN_DIR"
if ! same_content "$work/ssc-network-wait.conf" "$DROPIN_FILE"; then
  install -m 0644 -o root -g root "$work/ssc-network-wait.conf" "$DROPIN_FILE"
  systemctl daemon-reload
fi

if [ "$pg_need_restart" = 1 ]; then
  if ! systemctl restart postgresql; then
    rollback_pg_config
    die "systemctl restart postgresql failed (reverted config)"
  fi
elif [ "$pg_need_reload" = 1 ]; then
  if ! systemctl reload postgresql; then
    rollback_pg_config
    die "systemctl reload postgresql failed (reverted config)"
  fi
fi

ready=0
for _ in $(seq 1 30); do
  if as_postgres pg_isready -q -h /run/postgresql -d ssc; then
    ready=1
    break
  fi
  sleep 0.5
done
if [ "$ready" != 1 ]; then
  rollback_pg_config
  die "postgresql did not become ready (reverted config)"
fi

ssl_on=$(as_postgres psql -X -q -At -d ssc -c "show ssl")
ssl_min=$(as_postgres psql -X -q -At -d ssc -c "show ssl_min_protocol_version")
if [ "$ssl_on" != on ] || [ "$ssl_min" != TLSv1.3 ]; then
  rollback_pg_config
  die "unexpected PostgreSQL TLS settings (ssl=$ssl_on, min=$ssl_min; reverted config)"
fi

# Verify TLS 1.3 handshake responds on each unique configured listen IP.
for ip in $unique_listen_ips; do
  proto=""
  for _ in $(seq 1 10); do
    proto=$(timeout 5 openssl s_client -starttls postgres -connect "${ip}:5432" </dev/null 2>/dev/null \
      | awk '/^[[:space:]]*Protocol[[:space:]]*:/ {print $NF; exit}' || true)
    [ "$proto" = "TLSv1.3" ] && break
    sleep 0.25
  done
  if [ "$proto" != "TLSv1.3" ]; then
    rollback_pg_config
    die "expected TLSv1.3 on ${ip}:5432, got '${proto:-none}' (reverted config)"
  fi
done

printf 'configured PostgreSQL TLS 1.3 access (restart=%s reload=%s)\n' "$pg_need_restart" "$pg_need_reload"
