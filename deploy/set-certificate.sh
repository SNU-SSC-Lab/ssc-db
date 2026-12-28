#!/usr/bin/env bash
# Install or atomically rotate the PostgreSQL TLS certificate and private key, then reload
# PostgreSQL without restarting it and verify the served SHA-256 fingerprint via STARTTLS.
#   sudo bash /opt/ssc-db/deploy/set-certificate.sh <cert.pem> <key.pem>
set -euo pipefail
umask 077

TLS_DIR=${SSC_DB_PG_TLS_DIR:-/etc/ssc-db/pg-tls}
CERT_DEST=$TLS_DIR/server.crt
KEY_DEST=$TLS_DIR/server.key
LOCK_DIR=/run/ssc-db
LOCK_FILE=$LOCK_DIR/set-certificate.lock

die() { printf 'set-certificate: %s\n' "$*" >&2; exit 1; }
as_postgres() { runuser -u postgres -- "$@"; }

[ "$(id -u)" = 0 ] || die "run as root"
[ "$#" -eq 2 ] || die "usage: set-certificate.sh <cert_path> <key_path>"
CERT_SRC=$1
KEY_SRC=$2
[ -f "$CERT_SRC" ] || die "certificate file not found: $CERT_SRC"
[ -f "$KEY_SRC" ] || die "private key file not found: $KEY_SRC"

install -d -m 0700 -o root -g root "$LOCK_DIR"
exec 9>"$LOCK_FILE"
flock -n 9 || die "another set-certificate run is already in progress"

# Validate certificate, unencrypted private key, and matching public key before touching disk.
cert_pub=$(openssl x509 -in "$CERT_SRC" -pubkey -noout </dev/null 2>/dev/null) \
  || die "invalid X.509 certificate: $CERT_SRC"
key_pub=$(openssl pkey -in "$KEY_SRC" -passin pass: -pubout </dev/null 2>/dev/null) \
  || die "invalid or passphrase-protected private key: $KEY_SRC"
[ "$cert_pub" = "$key_pub" ] || die "certificate and private key do not match"
want_fp=$(openssl x509 -in "$CERT_SRC" -noout -fingerprint -sha256 </dev/null)

install -d -m 0750 -o root -g postgres "$TLS_DIR"
chown root:postgres "$TLS_DIR"
chmod 0750 "$TLS_DIR"

backup_dir=$(mktemp -d)
tmp_crt=""
tmp_key=""
cleanup() {
  rm -f "$tmp_crt" "$tmp_key"
  rm -rf "$backup_dir"
}
trap cleanup EXIT

had_prev=0
if [ -f "$CERT_DEST" ] && [ -f "$KEY_DEST" ]; then
  had_prev=1
  cp -p "$CERT_DEST" "$backup_dir/server.crt"
  cp -p "$KEY_DEST" "$backup_dir/server.key"
fi

restore_prev() {
  if [ "$had_prev" = 1 ]; then
    install -m 0644 -o root -g postgres "$backup_dir/server.crt" "$CERT_DEST"
    install -m 0640 -o root -g postgres "$backup_dir/server.key" "$KEY_DEST"
    systemctl reload postgresql >/dev/null 2>&1 || true
  fi
}

# Write temp files inside TLS_DIR with strict permissions before atomic rename.
tmp_crt=$(mktemp "$TLS_DIR/.server.crt.XXXXXX")
tmp_key=$(mktemp "$TLS_DIR/.server.key.XXXXXX")
install -m 0644 -o root -g postgres "$CERT_SRC" "$tmp_crt"
install -m 0640 -o root -g postgres "$KEY_SRC" "$tmp_key"
mv -f "$tmp_crt" "$CERT_DEST"
tmp_crt=""
mv -f "$tmp_key" "$KEY_DEST"
tmp_key=""

if ! systemctl is-active -q postgresql 2>/dev/null; then
  printf 'installed TLS certificate (%s); postgresql is not running yet\n' "$want_fp"
  exit 0
fi

ssl_on=$(as_postgres psql -X -q -At -d postgres -c "show ssl" 2>/dev/null || echo off)
if [ "$ssl_on" != on ]; then
  printf 'installed TLS certificate (%s); postgresql ssl is off (run deploy/set-pg-access.sh)\n' "$want_fp"
  exit 0
fi

if ! systemctl reload postgresql; then
  restore_prev
  die "systemctl reload postgresql failed (reverted previous certificate if present)"
fi

# Verify live PostgreSQL serves the newly installed certificate over STARTTLS on loopback.
served_fp=""
for _ in $(seq 1 20); do
  served_fp=$(timeout 5 openssl s_client -starttls postgres -connect 127.0.0.1:5432 </dev/null 2>/dev/null \
    | openssl x509 -noout -fingerprint -sha256 2>/dev/null || true)
  [ "$served_fp" = "$want_fp" ] && break
  sleep 0.25
done
if [ "$served_fp" != "$want_fp" ]; then
  restore_prev
  die "postgresql did not serve the new certificate after reload (got '${served_fp:-none}', want '$want_fp'; reverted)"
fi

printf 'reloaded postgresql with new TLS certificate (%s)\n' "$want_fp"
