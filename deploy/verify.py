"""Check the PostgREST and nginx reverse proxy that deploy/install.sh set up.
It only reads, and exits 0 when every check holds.

Run as root on the DB machine:
    /opt/ssc-db/.venv/bin/python /opt/ssc-db/deploy/verify.py
ssc-db-verify.timer runs it every morning, and the control module reports when that fails. It asks from inside the
machine and with the keys of the machine, so it does not see the way in from outside or a wrong key on the site.
"""
import argparse
import os
import re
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
from ssc_db.file_link import signed_path  # noqa: E402
from ssc_db.rest import Rest, get, rpc, token  # noqa: E402

REST = "http://127.0.0.1:3000"
ADMIN = "http://127.0.0.1:3001"
NGINX = "http://127.0.0.1:8080"
SECRET_FILE = Path("/etc/ssc-db/postgrest.env")
JWKS_FILE = Path("/etc/ssc-db/jwt.jwks")
SITE_KEY_MAP = Path("/etc/ssc-db/nginx-site-key.map")
FILES_KEY_MAP = Path("/etc/ssc-db/nginx-files-key.map")
FILES = Path("/srv/ssc/files")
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


def load_files_key() -> str:
    if key := re.search(r'^default "([0-9a-f]{64})";$', FILES_KEY_MAP.read_text(encoding="utf-8"), re.MULTILINE):
        return key[1]
    raise SystemExit(f"{FILES_KEY_MAP} has no key; remove the file and run deploy/install.sh")


def _raw_get(url: str, method: str = "GET") -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method=method), timeout=5) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as err:
        return err.code, err.read()


def health() -> tuple[int, int]:
    """The status and the length of the answer of nginx to /healthz. Anybody outside may ask that, and all share one
    limit: whoever is told 429 has an answer too. ADMIN says by itself whether PostgREST is ready."""
    status, body = _raw_get(f"{NGINX}/healthz")
    return (200, 0) if status == 429 else (status, len(body))


def wait_until_ready() -> None:
    deadline = time.monotonic() + READY_WITHIN_SECONDS
    while True:
        try:
            if _raw_get(f"{ADMIN}/ready")[0] == 200 and health()[0] == 200:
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
    # ssc_control may call control_sync, so 403 here means PostgREST could not become ssc_control at all.
    yield (
        "PostgREST cannot act as ssc_control",
        rpc(rest, "control_sync", token("ssc_control", rest.jwt_secret, kid=kid), {"p_payload": {"programs": []}})[0],
        403,
    )
    yield "ssc_web cannot read a table", get(rest, "/members", web)[0], 403
    yield "ssc_web can ask about a session", rpc(rest, "web_session", web, unknown_session), (200, [])

    # nginx reverse proxy (127.0.0.1:8080) boundary checks.
    yield "nginx /healthz answers, and with an empty body", health(), (200, 0)
    yield "nginx hides root /", get(front, "/", web, headers=site_headers)[0], 404
    yield "nginx hides table /members", get(front, "/members", web, headers=site_headers)[0], 404
    yield "nginx hides /rpc/ax_members", rpc(front, "ax_members", web, {}, headers=site_headers)[0], 404
    yield "nginx hides /rpc/tcad_machines", rpc(front, "tcad_machines", web, {}, headers=site_headers)[0], 404
    yield "nginx hides /rpc/control_sync", rpc(front, "control_sync", web, {}, headers=site_headers)[0], 404
    yield "nginx hides /rpc/control_take", rpc(front, "control_take", web, {}, headers=site_headers)[0], 404
    yield "nginx hides /rpc/control_finish", rpc(front, "control_finish", web, {}, headers=site_headers)[0], 404
    yield "nginx hides /rpc/control_apply_take", rpc(front, "control_apply_take", web, {}, headers=site_headers)[0], 404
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


def file_checks(files_key: str):
    """As checks(), for the files of the records."""
    def status(path: str, method: str = "HEAD") -> int:
        return _raw_get(NGINX + path, method)[0]

    def address(sha256: str, *, seconds: int = 300) -> str:
        return signed_path(
            files_key, sha256, name="check.bin", media_type="text/plain", expires=int(time.time()) + seconds
        )

    unknown, other = secrets.token_hex(32), secrets.token_hex(32)
    yield "a file needs a signed address", status(f"/files/{unknown}"), 403
    yield "the address of one file opens no other", status(address(unknown).replace(unknown, other)), 403
    yield "an old address of a file is refused", status(address(unknown, seconds=-1)), 410
    # 403 here would mean that nginx may not look into the folder.
    yield "a file that is not there is not found", status(address(unknown)), 404
    yield "nginx never writes a file", status(address(unknown), "PUT"), 405
    # The group of an original photo may not read it (files.py), so that not even a signed address opens it.
    for what, readable, passing in (
        ("nginx reads a file", True, 200),
        ("nginx cannot read an original photo", False, 403),
    ):
        files = (path for path in FILES.glob("??/[0-9a-f]*") if bool(path.stat().st_mode & 0o040) == readable)
        if file := next(files, None):
            yield what, status(address(file.name)), passing


UPDATE_SETTINGS = Path("/etc/dnf/automatic.conf")


def timer_is_on(timer: str) -> bool:
    return all(subprocess.run(["systemctl", state, "-q", timer], check=False).returncode == 0
               for state in ("is-enabled", "is-active"))


def updates_install_themselves() -> bool:
    return (
        UPDATE_SETTINGS.exists()
        and UPDATE_SETTINGS.read_bytes() == (DEPLOY_DIR / "dnf-automatic.conf").read_bytes()
        and timer_is_on("dnf-automatic.timer")
    )


def time_limits_hold() -> bool:
    return subprocess.run(
        ["runuser", "-u", "postgres", "--", sys.executable, DEPLOY_DIR / "entrance_lib.py", "time-limits", "--check"],
        cwd=DEPLOY_DIR, check=False).returncode == 0


def failed_services() -> list[str]:
    """Those whose last run failed. The backup also fails when a file is missing or damaged."""
    services = ("ssc-db-files.service", "ssc-db-backup.service")
    return [name for name in services
            if subprocess.run(["systemctl", "is-failed", "-q", name], check=False).returncode == 0]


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
        help="warn instead of failing when the last backup is old or failed (used by deploy/install.sh)",
    )
    backup_mode.add_argument(
        "--daily",
        action="store_true",
        help="as ssc-db-verify.timer runs it: warn instead of failing when the last run of another service failed, "
             "because the control module reports that by itself",
    )
    args = parser.parse_args(argv)

    kid, secret_bytes = load_signing_key()
    site_key = load_site_key()
    rest = Rest(rest_url=REST, jwt_secret=secret_bytes)
    front = Rest(rest_url=NGINX, jwt_secret=secret_bytes)
    wait_until_ready()
    failed = 0
    for name, answer, passing in (*checks(rest, front, kid=kid, site_key=site_key), *file_checks(load_files_key())):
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
    for timer, what in (("ssc-db-files.timer", "the files of the records move by themselves"),
                        ("ssc-db-verify.timer", "this check runs every morning")):
        if timer_is_on(timer):
            print(f"ok    {what}")
        else:
            failed += 1
            print(f"FAIL  {timer} is off; run deploy/install.sh")
    if time_limits_hold():
        print("ok    a caller that hangs loses its locks")
    else:
        failed += 1
        print("FAIL  a time limit is missing; run deploy/install.sh")
    only_warn = args.warn_stale_backup or args.daily
    for service in failed_services():
        failed += not only_warn
        print(f"{'WARN' if only_warn else 'FAIL'}  the last run of {service} failed; see journalctl -u {service}")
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
