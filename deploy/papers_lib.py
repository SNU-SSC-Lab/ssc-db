"""The commands of deploy/papers.sh: add and picture (SPEC-0007).

The functions that the site calls judge and write here too. This file reads the arguments and the files, and says what
became of them. One command is one transaction, and a plan makes it and takes it back.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import uuid
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

SLOTS = ("pdf", "page", "thumbnail")


def become(user: str) -> None:
    """Goes on as another user of this machine. The files are read before, because this user may not see them."""
    import pwd
    entry = pwd.getpwnam(user)
    os.initgroups(user, entry.pw_gid)
    os.setgid(entry.pw_gid)
    os.setuid(entry.pw_uid)


def webp_size(content: bytes) -> tuple[int, int]:
    """The width and the height that a WebP says in its first chunk."""
    def number(first: int, size: int) -> int:
        return int.from_bytes(content[first:first + size], "little")

    if len(content) >= 30 and content[:4] + content[8:12] == b"RIFFWEBP":
        chunk = content[12:16]
        if chunk == b"VP8X":
            return number(24, 3) + 1, number(27, 3) + 1
        if chunk == b"VP8L" and content[20] == 0x2F:
            return (number(21, 4) & 0x3FFF) + 1, (number(21, 4) >> 14 & 0x3FFF) + 1
        if chunk == b"VP8 " and content[23:26] == b"\x9d\x01\x2a":
            return number(26, 2) & 0x3FFF, number(28, 2) & 0x3FFF
    raise ValueError("the picture is no WebP")


def tell(what: str, answer: dict) -> None:
    """Says what became of a part of the command, or stops it."""
    result = answer["result"]
    if result not in ("created", "updated", "unchanged", "saved"):
        why = answer.get("field") or ", ".join(answer.get("missing", []))
        raise ValueError(f"{what}: {result}" + (f" ({why})" if why else ""))
    print(f"{what}: {result}")


def add_paper(conn: psycopg.Connection, args: argparse.Namespace) -> None:
    actor = f"cli:{args.user}"
    request = uuid.uuid5(uuid.NAMESPACE_URL, f"ssc-db:paper:{args.key}")
    member = conn.execute("select id from ssc.members where slack_user_id = %s and active for no key update",
                          (args.owner,)).fetchone()
    if member is None:
        raise ValueError(f"{args.owner} is not an active member")
    if conn.execute("select from ssc.papers where request_id = %s and member_id <> %s", (request, member[0])).rowcount:
        raise ValueError(f"{args.key} is a paper of another member")
    created, = conn.execute("select ssc._create_paper(%s, %s, %s, %s)",
                            (member[0], request, Jsonb(args.given), actor)).fetchone()
    tell("fields", created)
    for slot, (name, content) in args.files.items():
        result, = conn.execute("select ssc._put_paper_file(%s, %s, %s, %s, %s)",
                               (created["id"], slot, name, hashlib.sha256(content).hexdigest(), content)).fetchone()
        tell(slot, {"result": result})
    if args.state:
        tell("state", conn.execute("select ssc._set_paper_state(p, %s, %s) from ssc.papers p where id = %s",
                                   (args.state, actor, created["id"])).fetchone()[0])
    if not args.plan:
        print(f"paper {created['id']}")


def set_picture(conn: psycopg.Connection, args: argparse.Namespace) -> None:
    width, height = webp_size(args.content)
    result, = conn.execute(
        "select ssc._set_site_picture(jsonb_populate_record(null::ssc.site_pictures, %s), %s)",
        (Jsonb({"name": args.name, "alt_ko": args.alt_ko, "alt_en": args.alt_en, "width": width, "height": height,
                "sha256": hashlib.sha256(args.content).hexdigest(), "updated_by": f"cli:{args.user}"}),
         args.content)).fetchone()
    tell(f"{args.name} ({width} x {height})", {"result": result})


def name_of_a_picture(text: str) -> str:
    if not re.fullmatch("[a-z0-9][a-z0-9-]{0,63}", text):
        raise argparse.ArgumentTypeError("a name has small letters, digits and -")
    return text


def some_text(text: str) -> str:
    if not text.strip():
        raise argparse.ArgumentTypeError("the text is empty")
    return text.strip()


def arguments(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="papers.sh")
    for hidden in ("--url", "--user"):                                       # papers.sh gives these three
        parser.add_argument(hidden, required=True, help=argparse.SUPPRESS)
    parser.add_argument("--become", help=argparse.SUPPRESS)
    commands = parser.add_subparsers(required=True, metavar="add|picture")
    command = commands.add_parser("add")
    command.add_argument("key", help="names the paper, so that the same command again changes the same one")
    command.add_argument("--owner", required=True, metavar="SLACK_ID")
    command.add_argument("--fields", required=True, type=Path, help="a JSON file with p_fields of SPEC-0007")
    for slot in SLOTS:
        command.add_argument(f"--{slot}", type=Path)
    command.add_argument("--state", choices=("draft", "members", "public"))
    command.set_defaults(run=add_paper)
    command = commands.add_parser("picture")
    command.add_argument("name", type=name_of_a_picture)
    command.add_argument("file", type=Path)
    command.add_argument("--alt-ko", required=True, type=some_text)
    command.add_argument("--alt-en", required=True, type=some_text)
    command.set_defaults(run=set_picture)
    for command in commands.choices.values():
        command.add_argument("--plan", action="store_true", help="say what would become of it, and change nothing")
    return parser.parse_args(argv)


def read_files(args: argparse.Namespace) -> None:
    if args.run is set_picture:
        args.content = args.file.read_bytes()
        return
    try:
        args.given = json.loads(args.fields.read_text(encoding="utf-8-sig"))
    except ValueError:
        raise ValueError(f"{args.fields} is no JSON") from None
    paths = {slot: getattr(args, slot) for slot in SLOTS if getattr(args, slot)}
    args.files = {slot: (path.name, path.read_bytes()) for slot, path in paths.items()}


def main(argv: list[str] | None = None) -> int:
    args = arguments(argv)
    try:
        read_files(args)
        if args.become:
            become(args.become)
        with psycopg.connect(args.url) as conn:
            args.run(conn, args)
            if args.plan:
                conn.rollback()
                print("plan: nothing was changed")
        return 0
    except (ValueError, OSError) as error:
        reason = str(error)
    except psycopg.Error as error:                                   # its own message may quote a row
        reason = f"{type(error).__name__} (sqlstate={error.sqlstate})"
    print(f"papers: {reason}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
