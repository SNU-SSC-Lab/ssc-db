"""Check the PostgREST that deploy/install.sh set up. It only reads, and exits 0 when every check holds.

Run as root on the DB machine:
    /opt/ssc-db/.venv/bin/python /opt/ssc-db/deploy/verify.py
"""
import argparse
import os
import secrets
import sys
import time
from pathlib import Path

DEPLOY_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(DEPLOY_DIR.parent))
sys.path.insert(0, str(DEPLOY_DIR))
import backup_lib  # noqa: E402
from ssc_db.rest import Rest, get, rpc, token  # noqa: E402

REST = "http://127.0.0.1:3000"
SECRET_FILE = Path("/etc/ssc-db/postgrest.env")
SECRET_NAME = "PGRST_JWT_SECRET"
BACKUP_LOCAL_DIR = Path(os.environ.get("SSC_DB_BACKUP_LOCAL_DIR", "/var/backups/ssc-db/local"))
BACKUP_MAX_AGE_HOURS = 48.0
READY_WITHIN_SECONDS = 30


def jwt_secret() -> str:
    for line in SECRET_FILE.read_text().splitlines():
        name, _, value = line.partition("=")
        if name == SECRET_NAME:
            return value
    raise SystemExit(f"{SECRET_FILE} has no {SECRET_NAME}")


def wait_until_ready(rest: Rest) -> None:
    deadline = time.monotonic() + READY_WITHIN_SECONDS
    while True:
        try:
            if get(rest, "/", None)[0] == 200:
                return
        except OSError:
            pass
        if time.monotonic() > deadline:
            raise SystemExit(f"PostgREST at {REST} is not ready after {READY_WITHIN_SECONDS} seconds")
        time.sleep(0.5)


def checks(rest: Rest):
    """Yield (what must hold, what PostgREST answered, the answer that passes)."""
    unknown_session = {"p_token_hash": "\\x" + secrets.token_hex(32)}
    web = token("ssc_web", rest.jwt_secret)
    yield "a call without a token is refused", rpc(rest, "web_session", None, unknown_session)[0], 401
    yield ("a token signed with another key is refused",
           rpc(rest, "web_session", token("ssc_web", "x" * 48), unknown_session)[0], 401)
    yield ("a token cannot claim the postgres role",
           rpc(rest, "web_session", token("postgres", rest.jwt_secret), unknown_session)[0], 403)
    # ssc_ax may call ax_members, so 403 here means PostgREST could not become ssc_ax at all.
    yield "PostgREST cannot act as ssc_ax", rpc(rest, "ax_members", token("ssc_ax", rest.jwt_secret), {})[0], 403
    # ssc_tcad may call tcad_machines, so 403 here means PostgREST could not become ssc_tcad at all.
    yield (
        "PostgREST cannot act as ssc_tcad",
        rpc(
            rest,
            "tcad_machines",
            token("ssc_tcad", rest.jwt_secret),
            {"p_linux_account": "ssc01", "p_from": "2026-01-01T00:00:00Z", "p_to": "2026-01-02T00:00:00Z"},
        )[0],
        403,
    )
    yield "ssc_web cannot read a table", get(rest, "/members", web)[0], 403
    yield "ssc_web can ask about a session", rpc(rest, "web_session", web, unknown_session), (200, [])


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

    rest = Rest(rest_url=REST, jwt_secret=jwt_secret())
    wait_until_ready(rest)
    failed = 0
    for name, answer, passing in checks(rest):
        if answer == passing:
            print(f"ok    {name}")
        else:
            failed += 1
            print(f"FAIL  {name}: got {answer}, want {passing}")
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
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
