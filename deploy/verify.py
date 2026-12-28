"""Check the PostgREST and nginx reverse proxy that deploy/install.sh set up.
It only reads, and exits 0 when every check holds.

Run as root on the DB machine:
    /opt/ssc-db/.venv/bin/python /opt/ssc-db/deploy/verify.py
"""
import argparse
import os
import secrets
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

DEPLOY_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DEPLOY_DIR.parent))
sys.path.insert(0, str(DEPLOY_DIR))
import backup_lib  # noqa: E402
import jwt_lib  # noqa: E402
from ssc_db.rest import Rest, get, rpc, token  # noqa: E402

REST = "http://127.0.0.1:3000"
ADMIN = "http://127.0.0.1:3001"
NGINX = "http://127.0.0.1:8080"
SECRET_FILE = Path("/etc/ssc-db/postgrest.env")
JWKS_FILE = Path("/etc/ssc-db/jwt.jwks")
SITE_KEY_MAP = Path("/etc/ssc-db/nginx-site-key.map")
SECRET_NAME = "PGRST_JWT_SECRET"
BACKUP_LOCAL_DIR = Path(os.environ.get("SSC_DB_BACKUP_LOCAL_DIR", "/var/backups/ssc-db/local"))
BACKUP_MAX_AGE_HOURS = 48.0
READY_WITHIN_SECONDS = 30


def load_signing_key() -> tuple[str | None, bytes]:
    raw_value: str | None = None
    for line in SECRET_FILE.read_text(encoding="utf-8").splitlines():
        name, sep, value = line.partition("=")
        if sep and name == SECRET_NAME:
            raw_value = value.strip()
            break
    if not raw_value:
        raise SystemExit(f"{SECRET_FILE} has no {SECRET_NAME}")
    if raw_value.startswith("@"):
        jwks_path = Path(raw_value[1:])
        jwks = jwt_lib.parse_jwks_text(jwks_path.read_text(encoding="utf-8"))
        return jwt_lib.primary_signing_key(jwks)
    return None, raw_value.encode("utf-8")


def load_site_key() -> str:
    keys = jwt_lib.parse_site_keys(SITE_KEY_MAP.read_text(encoding="utf-8"))
    return keys[0]


def _raw_get(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()


def wait_until_ready() -> None:
    deadline = time.monotonic() + READY_WITHIN_SECONDS
    while True:
        try:
            if _raw_get(f"{ADMIN}/ready")[0] == 200 and _raw_get(f"{NGINX}/healthz")[0] == 200:
                return
        except OSError:
            pass
        if time.monotonic() > deadline:
            raise SystemExit(
                f"PostgREST ({ADMIN}/ready) or nginx ({NGINX}/healthz) is not ready after {READY_WITHIN_SECONDS}s"
            )
        time.sleep(0.5)


def checks(rest: Rest, front: Rest, *, kid: str | None, site_key: str):
    """Yield (what must hold, what the service answered, the answer that passes)."""
    unknown_session = {"p_token_hash": "\\x" + secrets.token_hex(32)}
    web = token("ssc_web", rest.jwt_secret, kid=kid)
    site_headers = {"X-SSC-Site-Key": site_key}

    # Direct PostgREST (127.0.0.1:3000) hardening checks.
    yield "PostgREST OpenAPI root is disabled without token", get(rest, "/", None)[0], 404
    yield "PostgREST OpenAPI root is disabled with ssc_web token", get(rest, "/", web)[0], 404
    yield "a call without a token is refused", rpc(rest, "web_session", None, unknown_session)[0], 401
    yield (
        "a token signed with another key is refused",
        rpc(rest, "web_session", token("ssc_web", "x" * 48, kid=kid), unknown_session)[0],
        401,
    )
    yield (
        "a token cannot claim the postgres role",
        rpc(rest, "web_session", token("postgres", rest.jwt_secret, kid=kid), unknown_session)[0],
        403,
    )
    # ssc_ax may call ax_members, so 403 here means PostgREST could not become ssc_ax at all.
    yield "PostgREST cannot act as ssc_ax", rpc(rest, "ax_members", token("ssc_ax", rest.jwt_secret, kid=kid), {})[0], 403
    # ssc_tcad may call tcad_machines, so 403 here means PostgREST could not become ssc_tcad at all.
    yield (
        "PostgREST cannot act as ssc_tcad",
        rpc(
            rest,
            "tcad_machines",
            token("ssc_tcad", rest.jwt_secret, kid=kid),
            {"p_linux_account": "ssc01", "p_from": "2026-01-01T00:00:00Z", "p_to": "2026-01-02T00:00:00Z"},
        )[0],
        403,
    )
    yield "ssc_web cannot read a table", get(rest, "/members", web)[0], 403
    yield "ssc_web can ask about a session", rpc(rest, "web_session", web, unknown_session), (200, [])

    # nginx reverse proxy (127.0.0.1:8080) boundary checks.
    health_status, health_body = _raw_get(f"{NGINX}/healthz")
    yield "nginx /healthz returns 200 with empty body", (health_status, len(health_body)), (200, 0)
    yield "nginx hides root /", get(front, "/", web, headers=site_headers)[0], 404
    yield "nginx hides table /members", get(front, "/members", web, headers=site_headers)[0], 404
    yield "nginx hides /rpc/ax_members", rpc(front, "ax_members", web, {}, headers=site_headers)[0], 404
    yield "nginx hides /rpc/tcad_machines", rpc(front, "tcad_machines", web, {}, headers=site_headers)[0], 404
    yield "nginx rejects GET on RPC path", get(front, "/rpc/web_session", web, headers=site_headers)[0], 405
    yield "nginx rejects missing X-SSC-Site-Key", rpc(front, "web_session", web, unknown_session)[0], 401
    yield (
        "nginx rejects wrong X-SSC-Site-Key",
        rpc(front, "web_session", web, unknown_session, headers={"X-SSC-Site-Key": "0" * 64})[0],
        401,
    )
    yield (
        "nginx rejects missing Bearer token",
        rpc(front, "web_session", None, unknown_session, headers=site_headers)[0],
        401,
    )
    yield (
        "nginx rejects malformed Bearer token",
        rpc(front, "web_session", "not-a-jwt", unknown_session, headers=site_headers)[0],
        401,
    )
    yield (
        "nginx proxies valid web_session RPC",
        rpc(front, "web_session", web, unknown_session, headers=site_headers),
        (200, []),
    )


UPDATE_SETTINGS = Path("/etc/dnf/automatic.conf")


def updates_install_themselves() -> bool:
    on = [["systemctl", state, "-q", "dnf-automatic.timer"] for state in ("is-enabled", "is-active")]
    return (
        UPDATE_SETTINGS.exists()
        and UPDATE_SETTINGS.read_bytes() == (DEPLOY_DIR / "dnf-automatic.conf").read_bytes()
        and all(subprocess.run(command, check=False).returncode == 0 for command in on)
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="verify.py")
    backup_mode = parser.add_mutually_exclusive_group()
    backup_mode.add_argument(
        "--require-backup",
        action="store_true",
        help="fail if no local backup exists yet (default fails only when existing backups are older than 48h)",
    )
    backup_mode.add_argument(
        "--warn-stale-backup",
        action="store_true",
        help="warn instead of failing when backup freshness fails (used by deploy/install.sh)",
    )
    args = parser.parse_args(argv)

    kid, secret_bytes = load_signing_key()
    site_key = load_site_key()
    rest = Rest(rest_url=REST, jwt_secret=secret_bytes)
    front = Rest(rest_url=NGINX, jwt_secret=secret_bytes)
    wait_until_ready()
    failed = 0
    for name, answer, passing in checks(rest, front, kid=kid, site_key=site_key):
        if answer == passing:
            print(f"ok    {name}")
        else:
            failed += 1
            print(f"FAIL  {name}: got {answer}, want {passing}")
    if updates_install_themselves():
        print("ok    security updates install themselves")
    else:
        failed += 1
        print("FAIL  security updates do not install themselves; run deploy/install.sh")
    fresh, msg = backup_lib.check_backup_freshness(
        BACKUP_LOCAL_DIR,
        max_age_hours=BACKUP_MAX_AGE_HOURS,
        require_backup=args.require_backup,
    )
    if fresh:
        print(f"ok    backup freshness ({msg})")
    elif args.warn_stale_backup:
        print(f"WARN  backup freshness: {msg}")
    else:
        failed += 1
        print(f"FAIL  backup freshness: {msg}")

    if shutil.which("sshd") and (
        subprocess.run(["systemctl", "is-active", "-q", "sshd"], check=False).returncode == 0
        or any(Path("/etc/ssh").glob("ssh_host_*_key"))
    ):
        sshd_errors = backup_lib.verify_sshd_backup_effective(DEPLOY_DIR / "50-ssc-backup.conf")
        if sshd_errors:
            failed += 1
            for err in sshd_errors:
                print(f"FAIL  {err}")
        else:
            print("ok    sshd applies 50-ssc-backup.conf for ssc-backup")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
