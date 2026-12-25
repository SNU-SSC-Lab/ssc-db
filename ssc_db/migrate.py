"""Apply the numbered SQL files in migrations/ to one database, each file once.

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

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"
NAME = re.compile(r"^\d{4}_.+\.sql$")


def pending(applied: set[str], directory: Path) -> list[Path]:
    files = sorted((p for p in directory.iterdir() if NAME.match(p.name)), key=lambda p: p.name)
    missing = applied - {p.name for p in files}
    if missing:
        raise ValueError(f"applied but missing from {directory}: {', '.join(sorted(missing))}")
    return [p for p in files if p.name not in applied]


def _applied(conn: psycopg.Connection) -> set[str]:
    if conn.execute("select to_regclass('ssc.schema_migrations')").fetchone()[0] is None:
        return set()
    return {row[0] for row in conn.execute("select name from ssc.schema_migrations")}


def _apply(conn: psycopg.Connection, directory: Path, log: Callable[[str], None]) -> list[Path]:
    # Session lock first: two runners that both reach `create schema if not exists` can collide.
    conn.execute("select pg_advisory_lock(hashtext('ssc.schema_migrations'))")
    conn.execute("create schema if not exists ssc")
    conn.execute(
        "create table if not exists ssc.schema_migrations "
        "(name text primary key, applied_at timestamptz not null default now())"
    )
    conn.execute("revoke all on ssc.schema_migrations from public")
    todo = pending(_applied(conn), directory)
    for path in todo:
        with conn.transaction():
            conn.execute(path.read_bytes())
            conn.execute("insert into ssc.schema_migrations (name) values (%s)", (path.name,))
        log(f"applied {path.name}")
    log("migrations up to date")
    return todo


def _plan(conn: psycopg.Connection, directory: Path, log: Callable[[str], None]) -> list[Path]:
    todo = pending(_applied(conn), directory)
    for path in todo:
        log(f"pending {path.name}")
    if not todo:
        log("migrations up to date")
    return todo


def migrate(url: str, directory: Path = MIGRATIONS, *, plan: bool = False,
            log: Callable[[str], None] = print) -> list[str]:
    """Return the names applied, or with plan=True the names that would be, changing nothing."""
    with psycopg.connect(url, autocommit=True) as conn:
        todo = (_plan if plan else _apply)(conn, directory, log)
    return [path.name for path in todo]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m ssc_db.migrate", description=__doc__.splitlines()[0])
    parser.add_argument("--plan", action="store_true", help="list pending files without changing the database")
    args = parser.parse_args(argv)
    url = os.environ.get("DATABASE_URL")
    if not url:
        print("DATABASE_URL is not set (owner connection)", file=sys.stderr)
        return 1
    migrate(url, plan=args.plan)
    return 0


if __name__ == "__main__":
    sys.exit(main())
