"""Check the PostgREST that deploy/install.sh set up. It only reads, and exits 0 when every check holds.

Run as root on the DB machine:
    /opt/ssc-db/.venv/bin/python /opt/ssc-db/deploy/verify.py
"""
import secrets
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
from stack import Stack, get, rpc, token  # noqa: E402

REST = "http://127.0.0.1:3000"
SECRET_FILE = Path("/etc/ssc-db/postgrest.env")
SECRET_NAME = "PGRST_JWT_SECRET"
READY_WITHIN_SECONDS = 30


def jwt_secret() -> str:
    for line in SECRET_FILE.read_text().splitlines():
        name, _, value = line.partition("=")
        if name == SECRET_NAME:
            return value
    raise SystemExit(f"{SECRET_FILE} has no {SECRET_NAME}")


def wait_until_ready(stack: Stack) -> None:
    deadline = time.monotonic() + READY_WITHIN_SECONDS
    while True:
        try:
            if get(stack, "/", None)[0] == 200:
                return
        except OSError:
            pass
        if time.monotonic() > deadline:
            raise SystemExit(f"PostgREST at {REST} is not ready after {READY_WITHIN_SECONDS} seconds")
        time.sleep(0.5)


def checks(stack: Stack):
    """Yield (what must hold, what PostgREST answered, the answer that passes)."""
    unknown_session = {"p_token_hash": "\\x" + secrets.token_hex(32)}
    web = token("ssc_web", stack.jwt_secret)
    yield "a call without a token is refused", rpc(stack, "web_session", None, unknown_session)[0], 401
    yield ("a token signed with another key is refused",
           rpc(stack, "web_session", token("ssc_web", "x" * 48), unknown_session)[0], 401)
    yield ("a token cannot claim the postgres role",
           rpc(stack, "web_session", token("postgres", stack.jwt_secret), unknown_session)[0], 403)
    # ssc_ax may call ax_members, so 403 here means PostgREST could not become ssc_ax at all.
    yield "PostgREST cannot act as ssc_ax", rpc(stack, "ax_members", token("ssc_ax", stack.jwt_secret), {})[0], 403
    yield "ssc_web cannot read a table", get(stack, "/members", web)[0], 403
    yield "ssc_web can ask about a session", rpc(stack, "web_session", web, unknown_session), (200, [])


def main() -> int:
    stack = Stack(owner_url="", rest_url=REST, jwt_secret=jwt_secret())
    wait_until_ready(stack)
    failed = 0
    for name, answer, passing in checks(stack):
        if answer == passing:
            print(f"ok    {name}")
        else:
            failed += 1
            print(f"FAIL  {name}: got {answer}, want {passing}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
