"""Apply the numbered SQL files in migrations/ to one database, each file once, and functions/ on every run.

The tracking table has the same name and shape as the one the website's runner
created, so a database that runner migrated is read as already migrated.
"""
import argparse
import os
import re
import sys
from collections.abc import Callable
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parent.parent
MIGRATIONS = ROOT / "migrations"
NAME = re.compile(r"^\d{4}_.+\.sql$")
_NOT_STATEMENTS = re.compile(
    r"--[^\n]*"                                      # line comment
    r"|/\*.*?\*/"                                    # block comment
    r"|[eE]'(?:[^'\\]|\\.|'')*'"                     # escape string
    r"|'(?:[^']|'')*'"                               # string
    r'|"(?:[^"]|"")*"'                               # quoted identifier
    r"|(\$(?:[A-Za-z_][A-Za-z_0-9]*)?\$).*?\1",      # dollar-quoted body
    re.S,
)
_ENDS_THE_TRANSACTION = re.compile(
    r"\s*(begin|start\s+transaction|commit|end|abort|rollback(?!\s+to\b)|prepare\s+transaction)\b", re.I)


class CannotConnect(Exception):
    """A failed connection, reported without the driver's message.

    That message can quote parts of the connection string, the password included.
    """


class Refused(ValueError):
    """One of this runner's checks failed. main() prints the message."""


def _connect(url: str) -> psycopg.Connection:
    try:
        return psycopg.connect(url, autocommit=True)
    except psycopg.Error as error:
        raise CannotConnect(
            f"could not connect ({type(error).__name__}); check DATABASE_URL and percent-encode "
            "special characters in the password") from None


def pending(applied: set[str], directory: Path) -> list[Path]:
    files = sorted((p for p in directory.iterdir() if NAME.match(p.name)), key=lambda p: p.name)
    missing = applied - {p.name for p in files}
    if missing:
        raise Refused(f"applied but missing from {directory}: {', '.join(sorted(missing))}")
    return [p for p in files if p.name not in applied]


def transaction_control(sql: str) -> str | None:
    """Name the first top-level statement that starts or ends a transaction, or None.

    A `begin atomic ... end` function body is reported too; write such a body dollar-quoted.
    """
    for statement in _NOT_STATEMENTS.sub(" ", sql).split(";"):
        found = _ENDS_THE_TRANSACTION.match(statement)
        if found:
            return " ".join(found.group(1).lower().split())
    return None


def _applied(conn: psycopg.Connection) -> set[str]:
    if conn.execute("select to_regclass('ssc.schema_migrations')").fetchone()[0] is None:
        return set()
    return {row[0] for row in conn.execute("select name from ssc.schema_migrations")}


def _read(conn: psycopg.Connection, root: Path) -> tuple[list[Path], list[Path]]:
    """The migrations still to apply and the function files, once every one of them has passed the checks."""
    todo = pending(_applied(conn), root / "migrations")
    functions = sorted(path for path in (root / "functions").iterdir() if path.suffix == ".sql")
    for path in todo + functions:
        found = transaction_control(path.read_text(encoding="utf-8"))
        if found:
            raise Refused(
                f"{path.name} has a top-level '{found}': the runner opens and closes the transactions, "
                "so a file must not start or end one")
    return todo, functions


def _refuse_leftovers(conn: psycopg.Connection) -> None:
    """Fail if schema ssc has a function that this transaction did not write.

    `create or replace` keeps a function that left the files, and makes a second one when the arguments change.
    """
    leftovers = conn.execute(
        "select string_agg(oid::regprocedure::text, ', ') from pg_proc "
        "where pronamespace = 'ssc'::regnamespace and xmin <> pg_current_xact_id()::xid").fetchone()[0]
    if leftovers:
        raise Refused(f"no file in functions/ defines {leftovers}; drop it in a new migration, "
                      "or run the checkout that defines it")


def _apply(conn: psycopg.Connection, root: Path, log: Callable[[str], None]) -> list[Path]:
    # Session lock first: two runners that both reach `create schema if not exists` can collide.
    conn.execute("select pg_advisory_lock(hashtext('ssc.schema_migrations'))")
    conn.execute("create schema if not exists ssc")
    conn.execute(
        "create table if not exists ssc.schema_migrations "
        "(name text primary key, applied_at timestamptz not null default now())"
    )
    conn.execute("revoke all on ssc.schema_migrations from public")
    todo, functions = _read(conn, root)
    for path in todo:
        with conn.transaction():
            conn.execute(path.read_bytes())
            conn.execute("insert into ssc.schema_migrations (name) values (%s)", (path.name,))
        log(f"applied {path.name}")
    log("migrations up to date")
    with conn.transaction():
        # A function may call one of a later file, so the bodies are checked once all of them exist.
        for check in ("off", "on"):
            conn.execute(f"set local check_function_bodies = {check}")
            for path in functions:
                conn.execute(path.read_bytes())
        _refuse_leftovers(conn)
    for path in functions:
        log(f"applied functions/{path.name}")
    return todo


def _plan(conn: psycopg.Connection, root: Path, log: Callable[[str], None]) -> list[Path]:
    todo, functions = _read(conn, root)
    for path in todo:
        log(f"pending {path.name}")
    if not todo:
        log("migrations up to date")
    for path in functions:
        log(f"would apply functions/{path.name}")
    return todo


def migrate(url: str, root: Path = ROOT, *, plan: bool = False, log: Callable[[str], None] = print) -> list[str]:
    """Bring the database to the state of the checkout at root, or with plan=True only say what that would apply.

    Returns the names of the migrations. The function files run every time, so they are not among them.
    """
    with _connect(url) as conn:
        todo = (_plan if plan else _apply)(conn, root, log)
    return [path.name for path in todo]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ssc_db.migrate", description=__doc__.splitlines()[0])
    parser.add_argument("--plan", action="store_true", help="say what a run would apply, without changing the database")
    args = parser.parse_args(argv)
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set (owner connection)", file=sys.stderr)
        return 1
    try:
        migrate(url, plan=args.plan)
    except (CannotConnect, Refused) as error:
        print(error, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
