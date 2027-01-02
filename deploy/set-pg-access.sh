#!/usr/bin/env bash
# Configure role-scoped PostgreSQL TLS 1.3 TCP access (ssc_ax_app and optional ssc_tcad_app),
# hostssl /32 pg_hba.conf, and net.ipv4.ip_nonlocal_bind = 1 so PostgreSQL boots cleanly even if
# a secondary/VPN interface comes up late. Pass every active caller's flags on each run;
# pg_hba.conf and ssc-pg-access.conf are rendered declaratively. Idempotent when re-run with
# the same flags (keeps passwords and PostgreSQL PID unless listen changed). A run that was cut off is made up for by the
# next one with the same flags.
#   sudo bash /opt/ssc-db/deploy/set-pg-access.sh \
#     --ax-listen-ip <ip> --ax-client-ip <ip> [--rotate-ax-password] [--ax-password-out <file>] \
#     [--tcad-listen-ip <ip> --tcad-client-ip <ip> [--rotate-tcad-password] [--tcad-password-out <file>]] \
#     [--control-listen-ip <ip>]... [--control-pc-ip <ip>] [--control-laptop-ip <ip>] [--control-worker-ip <ip>]
# The PC and the worker machine reach the internal address and the laptop the tailnet one, so --control-listen-ip repeats.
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
SYSCTL_FILE=/etc/sysctl.d/60-ssc-db-nonlocal-bind.conf
LEGACY_DROPIN_DIR=/etc/systemd/system/postgresql.service.d
LEGACY_DROPIN_FILE=$LEGACY_DROPIN_DIR/ssc-network-wait.conf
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
control_listen_ips=()
control_clients=()
declare -A control_ips=()
control_dir=/root/ssc-db-access

while [ "$#" -gt 0 ]; do
  case "$1" in
    --control-listen-ip) control_listen_ips+=("${2:?missing control listener}"); shift 2 ;;
    --control-pc-ip|--control-laptop-ip|--control-worker-ip)
      machine=${1#--control-}; machine=${machine%-ip}
      [[ -z ${control_ips[$machine]:-} ]] || die "duplicate control machine"
      control_clients+=("$machine")
      control_ips[$machine]=${2:?missing control client}
      shift 2 ;;
    --ax-listen-ip) [ "$#" -ge 2 ] || die "missing value for $1"; AX_LISTEN_IP=$2; shift 2 ;;
    --ax-client-ip) [ "$#" -ge 2 ] || die "missing value for $1"; AX_CLIENT_IP=$2; shift 2 ;;
    --rotate-ax-password) ROTATE_AX=1; shift ;;
    --ax-password-out) [ "$#" -ge 2 ] || die "missing value for $1"; AX_PW_OUT=$2; shift 2 ;;
    --tcad-listen-ip) [ "$#" -ge 2 ] || die "missing value for $1"; TCAD_LISTEN_IP=$2; shift 2 ;;
    --tcad-client-ip) [ "$#" -ge 2 ] || die "missing value for $1"; TCAD_CLIENT_IP=$2; shift 2 ;;
    --rotate-tcad-password) ROTATE_TCAD=1; shift ;;
    --tcad-password-out) [ "$#" -ge 2 ] || die "missing value for $1"; TCAD_PW_OUT=$2; shift 2 ;;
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
  --conf-out "$work/ssc-pg-access.conf"
  --hba-out "$work/pg_hba.conf"
  --sysctl-out "$work/60-ssc-db-nonlocal-bind.conf"
)
[ -z "$AX_LISTEN_IP" ] || render_args+=(--ax-listen-ip "$AX_LISTEN_IP" --ax-client-ip "$AX_CLIENT_IP")
[ -z "$TCAD_LISTEN_IP" ] || render_args+=(--tcad-listen-ip "$TCAD_LISTEN_IP" --tcad-client-ip "$TCAD_CLIENT_IP")
for ip in "${control_listen_ips[@]}"; do
  render_args+=(--control-listen-ip "$ip")
done
for machine in "${control_clients[@]}"; do
  render_args+=("--control-$machine-ip" "${control_ips[$machine]}")
done
"$PYTHON" "${render_args[@]}"

unique_listen_ips=$(printf '%s\n' "$AX_LISTEN_IP" "$TCAD_LISTEN_IP" "${control_listen_ips[@]}" | awk 'NF && !seen[$0]++')
# Catch typos up front by checking real interface addresses (works even when ip_nonlocal_bind = 1).
# shellcheck disable=SC2086
"$PYTHON" "$ROOT/deploy/entrance_lib.py" check-local-ips $unique_listen_ips \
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
for machine in "${control_clients[@]}"; do
  preflight_login_role "ssc_control_$machine" ssc_control 0 "$control_dir/control-$machine" "--control-$machine-ip"
done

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
for machine in "${control_clients[@]}"; do
  # Without its file nobody has the password any more: a run was cut off, or somebody deleted it to get a new one.
  rotate=0; [ -s "$control_dir/control-$machine" ] || rotate=1
  ensure_login_role "ssc_control_$machine" ssc_control "$rotate" "$control_dir/control-$machine"
done

# Back up existing PostgreSQL and sysctl files so a failed restart/reload leaves the service healthy.
mkdir -m 0700 "$work/prev"
had_pgconf_bak=0; cp -p "$PGCONF" "$work/prev/postgresql.conf" && had_pgconf_bak=1
had_pgaccess=0; [ -f "$PGACCESS_CONF" ] && cp -p "$PGACCESS_CONF" "$work/prev/ssc-pg-access.conf" && had_pgaccess=1
had_pghba=0; [ -f "$PGHBA" ] && cp -p "$PGHBA" "$work/prev/pg_hba.conf" && had_pghba=1
had_sysctl=0; [ -f "$SYSCTL_FILE" ] && cp -p "$SYSCTL_FILE" "$work/prev/60-ssc-db-nonlocal-bind.conf" && had_sysctl=1
prev_nonlocal=$(cat /proc/sys/net/ipv4/ip_nonlocal_bind 2>/dev/null || echo 0)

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
  if [ "$had_sysctl" = 1 ]; then
    install -m 0644 -o root -g root "$work/prev/60-ssc-db-nonlocal-bind.conf" "$SYSCTL_FILE"
  else
    rm -f "$SYSCTL_FILE"
  fi
  printf '%s\n' "$prev_nonlocal" > /proc/sys/net/ipv4/ip_nonlocal_bind 2>/dev/null || true
  systemctl restart postgresql >/dev/null 2>&1 || true
}

# Remove any legacy ExecStartPre wait drop-in so a missing secondary IP never blocks PostgreSQL boot.
if [ -e "$LEGACY_DROPIN_FILE" ]; then
  rm -f "$LEGACY_DROPIN_FILE"
  rmdir "$LEGACY_DROPIN_DIR" 2>/dev/null || true
  systemctl daemon-reload
fi

install -d -m 0755 -o root -g root "$(dirname "$SYSCTL_FILE")"
if ! same_content "$work/60-ssc-db-nonlocal-bind.conf" "$SYSCTL_FILE"; then
  install -m 0644 -o root -g root "$work/60-ssc-db-nonlocal-bind.conf" "$SYSCTL_FILE"
fi
if [ "$(cat /proc/sys/net/ipv4/ip_nonlocal_bind 2>/dev/null || echo 0)" != 1 ]; then
  if command -v sysctl >/dev/null 2>&1; then
    sysctl -q -p "$SYSCTL_FILE"
  else
    printf '1\n' > /proc/sys/net/ipv4/ip_nonlocal_bind
  fi
fi
[ "$(cat /proc/sys/net/ipv4/ip_nonlocal_bind 2>/dev/null || echo 0)" = 1 ] \
  || { rollback_pg_config; die "failed to enable net.ipv4.ip_nonlocal_bind = 1"; }

as_postgres install -d -m 0700 "$PGCONFD" # as root this would change the owner of what a link points to
if ! grep -Eq "^[[:space:]]*include_dir[[:space:]]*=[[:space:]]*'conf\.d'" "$PGCONF"; then
  printf "\ninclude_dir = 'conf.d'\n" >> "$PGCONF"
fi
same_content "$work/ssc-pg-access.conf" "$PGACCESS_CONF" \
  || install -m 0600 -o postgres -g postgres "$work/ssc-pg-access.conf" "$PGACCESS_CONF"
same_content "$work/pg_hba.conf" "$PGHBA" || install -m 0600 -o postgres -g postgres "$work/pg_hba.conf" "$PGHBA"

# PostgreSQL reads the files on every run, also when they are as they should be: a run that was cut off here has left
# files that the server never saw. That ends no connection. The server itself says what has to wait for a restart.
ask() { as_postgres psql -X -q -At -d ssc -c "$1" </dev/null; }
read_before=$(ask "select pg_conf_load_time()")
systemctl reload postgresql || { rollback_pg_config; die "systemctl reload postgresql failed (reverted config)"; }
restart="" # until the new configuration is read
for _ in $(seq 1 50); do
  restart=$(ask "select exists (select from pg_settings where pending_restart) where pg_conf_load_time() > '$read_before'") || true
  [ -z "$restart" ] || break
  sleep 0.2
done
[ -n "$restart" ] || { rollback_pg_config; die "postgresql did not take the new configuration (reverted config)"; }
if [ "$restart" = t ] && ! systemctl restart postgresql; then
  rollback_pg_config
  die "systemctl restart postgresql failed (reverted config)"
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

printf 'configured PostgreSQL TLS 1.3 access (restarted=%s)\n' "$restart"
