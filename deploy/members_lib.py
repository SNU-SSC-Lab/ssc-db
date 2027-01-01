"""The commands of deploy/members.sh: list, import and set.

ssc._change_members judges and writes every change, as it does for the site and AX. This file reads the arguments and
the roster, and says what became of them. An error names a line and a reason, and quotes nothing from the roster.
"""
import argparse
import re
import sys
from collections import Counter

import psycopg
from psycopg.rows import namedtuple_row
from psycopg.types.json import Jsonb

ROLES = ("member", "owner", "admin", "superadmin")
# The columns of a roster in their order, and what a value looks like. The first three must have one.
COLUMNS = {
    "slack_user_id": r"[UW][A-Z0-9]{2,}",
    "email": r"(?!.{255})[^\s@]+@[^\s@]+\.[^\s@]+",
    "display_name": r".{1,200}",
    "linux_account": r"ssc[0-9]{2}",
    "role": "|".join(ROLES),
    "division": r".{1,50}",
    "generation": r"[1-9][0-9]?",
}
REQUIRED = 3
TAKEN = {"email_taken": "email", "account_taken": "linux_account"}


def read_value(column: str, text: str) -> str:
    value = text.strip()
    if column in ("email", "linux_account", "role"):
        value = value.lower()
    if not re.fullmatch(COLUMNS[column], value):
        raise ValueError(f"invalid {column}")
    return value


def read_line(line: str) -> dict[str, str]:
    """The change that a line of the roster asks for. An empty optional cell leaves the column as it is."""
    cells = line.split("\t")
    if not REQUIRED <= len(cells) <= len(COLUMNS):
        raise ValueError(f"expected {REQUIRED} to {len(COLUMNS)} tab-separated columns (got {len(cells)})")
    return {column: read_value(column, cell)
            for place, (column, cell) in enumerate(zip(COLUMNS, cells)) if place < REQUIRED or cell.strip()}


def read_roster(text: str) -> dict[str, dict[str, str]]:
    """The changes that a roster asks for, by the name of their line."""
    changes, seen = {}, {}
    for number, line in enumerate(text.removeprefix("\ufeff").splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith(("#", "slack_user_id\t")):
            continue
        try:
            changes[f"line {number}"] = change = read_line(line)
            for column in ("slack_user_id", "email", "linux_account"):
                first = seen.setdefault((column, change.get(column, number)), number)
                if first != number:
                    raise ValueError(f"duplicate {column} (first seen on line {first})")
        except ValueError as error:
            raise ValueError(f"line {number}: {error}") from None
    if not changes:
        raise ValueError("the roster has no member")
    return changes


def show(value: object) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    return "-" if value is None else str(value)


def describe(name: str, outcome) -> str:
    if outcome.result == "last_operator":
        raise ValueError("an active superadmin has to remain")
    if outcome.result in TAKEN:
        raise ValueError(f"{name}: {TAKEN[outcome.result]} belongs to another member")
    fields = f" ({', '.join(outcome.fields)})" if outcome.fields else ""
    return (f"{name}: {outcome.result}{fields}: role={outcome.role}, account={show(outcome.linux_account)}, "
            f"active={show(outcome.active)}")


def change_members(conn: psycopg.Connection, user: str, changes: dict[str, dict], *, plan: bool = False) -> Counter:
    """Make all of the named changes or none, and say what became of each. A plan makes them and takes them back."""
    outcomes = conn.execute(
        "select result, fields, (member).role, (member).linux_account, (member).active "
        "from ssc._change_members(null, %s, %s)", (f"cli:{user}", Jsonb(list(changes.values())))).fetchall()
    lines = [describe(name, outcome) for name, outcome in zip(changes, outcomes, strict=True)]
    if plan:
        conn.rollback()
    else:
        conn.commit()
    print(*lines, sep="\n")
    return Counter(outcome.result for outcome in outcomes)


def list_members(conn: psycopg.Connection, args: argparse.Namespace) -> None:
    private = "slack_user_id, email, " if args.full else ""
    rows = conn.execute(
        f"select {private}display_name, role, linux_account, division, generation, active, "
        "google_sub is not null as google from ssc.members "
        "order by active desc, linux_account nulls first, display_name, id")
    print("\t".join(column.name for column in rows.description))
    for row in rows:
        print("\t".join(map(show, row)))


def import_roster(conn: psycopg.Connection, args: argparse.Namespace) -> None:
    counts = change_members(conn, args.user, read_roster(sys.stdin.read()), plan=args.plan)
    summary = " ".join(f"{result}={counts[result]}" for result in ("created", "updated", "unchanged"))
    print(f"plan: {summary} (nothing was changed)" if args.plan else f"imported: {summary}")


def set_member(conn: psycopg.Connection, args: argparse.Namespace) -> None:
    change: dict[str, object] = {}
    if args.account:
        change["linux_account"] = None if args.account == "none" else read_value("linux_account", args.account)
    if args.role:
        change["role"] = args.role
    if args.active:
        change["active"] = args.active == "yes"
    if args.unlink_google:
        change["google_sub"] = None
    if not change:
        raise ValueError("name at least one of --account, --role, --active and --unlink-google")
    if not conn.execute("select from ssc.members where slack_user_id = %s", (args.slack_user_id,)).rowcount:
        raise ValueError(f"{args.slack_user_id} is not a member")
    change_members(conn, args.user, {args.slack_user_id: {"slack_user_id": args.slack_user_id, **change}})


def arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="members.sh")
    parser.add_argument("--url", required=True, help=argparse.SUPPRESS)      # members.sh gives these two
    parser.add_argument("--user", required=True, help=argparse.SUPPRESS)
    commands = parser.add_subparsers(required=True, metavar="list|import|set")
    command = commands.add_parser("list")
    command.add_argument("--full", action="store_true", help="show emails and Slack IDs too")
    command.set_defaults(run=list_members)
    command = commands.add_parser("import")
    command.add_argument("--plan", action="store_true", help="say what the import would do, and change nothing")
    command.set_defaults(run=import_roster)
    command = commands.add_parser("set")
    command.add_argument("slack_user_id")
    command.add_argument("--account", type=str.lower, metavar="sscNN|none")
    command.add_argument("--role", type=str.lower, choices=ROLES)
    command.add_argument("--active", type=str.lower, choices=("yes", "no"))
    command.add_argument("--unlink-google", action="store_true",
                         help="forget the Google account and end the sessions; the next login links the account that comes")
    command.set_defaults(run=set_member)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = arguments(argv)
    try:
        with psycopg.connect(args.url, row_factory=namedtuple_row) as conn:
            args.run(conn, args)
        return 0
    except ValueError as error:
        reason = str(error)
    except psycopg.Error as error:                                   # its own message may quote a row
        reason = f"{type(error).__name__} (sqlstate={error.sqlstate})"
    print(f"members: {reason}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
