"""Member directory administration helpers for deploy/members.sh.

Pure functions parse and validate TSV imports and set-command arguments without requiring
PostgreSQL, while DB subcommands connect over the local Unix socket using peer auth.
Error messages report line numbers and reasons only and never echo row contents or PII.
"""
import argparse
import re
import sys
from dataclasses import dataclass

SLACK_USER_ID_RE = re.compile(r"^[UW][A-Z0-9]{2,}$")
LINUX_ACCOUNT_RE = re.compile(r"^ssc[0-9]{2}$")
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
ACTOR_RE = re.compile(r"^cli:[a-zA-Z0-9._-]{1,64}$")
VALID_ROLES = ("member", "operator")


@dataclass(frozen=True)
class ImportRow:
    line_no: int
    slack_user_id: str
    email: str
    display_name: str
    linux_account: str | None  # None means omitted/blank in TSV
    role: str | None           # None means omitted/blank in TSV


def validate_actor(actor: str) -> str:
    val = (actor or "").strip()
    if not ACTOR_RE.match(val):
        raise ValueError("invalid actor (expected cli:<linux_user>)")
    return val


def validate_slack_id(value: str) -> str:
    sid = (value or "").strip()
    if not SLACK_USER_ID_RE.match(sid):
        raise ValueError("invalid slack_user_id format")
    return sid


def parse_account_arg(value: str | None) -> tuple[bool, str | None]:
    """Parse --account value: returns (is_set, normalized_account_or_none)."""
    if value is None:
        return False, None
    raw = value.strip().lower()
    if raw == "none":
        return True, None
    if not LINUX_ACCOUNT_RE.match(raw):
        raise ValueError("invalid --account (expected sscNN or none)")
    return True, raw


def parse_role_arg(value: str | None) -> str | None:
    if value is None:
        return None
    raw = value.strip().lower()
    if raw not in VALID_ROLES:
        raise ValueError("invalid --role (expected member or operator)")
    return raw


def parse_active_arg(value: str | None) -> bool | None:
    if value is None:
        return None
    raw = value.strip().lower()
    if raw == "yes":
        return True
    if raw == "no":
        return False
    raise ValueError("invalid --active (expected yes or no)")


def parse_import_tsv(text: str) -> list[ImportRow]:
    """Parse and validate TSV member rows. Never includes row text or PII in errors."""
    if text.startswith("\ufeff"):
        text = text[1:]
    rows: list[ImportRow] = []
    seen_slack: dict[str, int] = {}
    seen_email: dict[str, int] = {}
    seen_acct: dict[str, int] = {}
    saw_data_or_header = False

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.rstrip("\r")
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        cols = line.split("\t")
        if not saw_data_or_header:
            saw_data_or_header = True
            if (
                len(cols) >= 2
                and cols[0].strip().lower() == "slack_user_id"
                and cols[1].strip().lower() == "email"
            ):
                continue

        if len(cols) < 3 or len(cols) > 5:
            raise ValueError(f"line {line_no}: expected 3 to 5 tab-separated columns (got {len(cols)})")

        while len(cols) < 5:
            cols.append("")

        sid = cols[0].strip()
        if not SLACK_USER_ID_RE.match(sid):
            raise ValueError(f"line {line_no}: invalid slack_user_id format")

        mail = cols[1].strip().lower()
        if not EMAIL_RE.match(mail) or len(mail) > 254:
            raise ValueError(f"line {line_no}: invalid email format")

        name = cols[2].strip()
        if not name or len(name) > 200:
            raise ValueError(f"line {line_no}: display_name must be 1..200 characters")

        acct_raw = cols[3].strip().lower()
        acct: str | None = None
        if acct_raw:
            if not LINUX_ACCOUNT_RE.match(acct_raw):
                raise ValueError(f"line {line_no}: invalid linux_account format")
            acct = acct_raw

        role_raw = cols[4].strip().lower()
        role: str | None = None
        if role_raw:
            if role_raw not in VALID_ROLES:
                raise ValueError(f"line {line_no}: invalid role (expected member or operator)")
            role = role_raw

        if sid in seen_slack:
            raise ValueError(f"line {line_no}: duplicate slack_user_id (first seen on line {seen_slack[sid]})")
        seen_slack[sid] = line_no

        if mail in seen_email:
            raise ValueError(f"line {line_no}: duplicate email (first seen on line {seen_email[mail]})")
        seen_email[mail] = line_no

        if acct is not None:
            if acct in seen_acct:
                raise ValueError(f"line {line_no}: duplicate linux_account (first seen on line {seen_acct[acct]})")
            seen_acct[acct] = line_no

        rows.append(
            ImportRow(
                line_no=line_no,
                slack_user_id=sid,
                email=mail,
                display_name=name,
                linux_account=acct,
                role=role,
            )
        )

    if not rows:
        raise ValueError("import input contains no member rows")
    return rows


def format_import_action(line_no: int, kind: str, changed: list[str], rec: dict) -> str:
    """Format one import/plan summary line without PII, tagging inactive existing members."""
    suffix = "" if rec.get("active", True) else " (inactive)"
    if kind == "create":
        acct_lbl = rec["linux_account"] or "-"
        return f"line {line_no}: create (role={rec['role']}, account={acct_lbl})"
    if kind == "update":
        return f"line {line_no}: update ({', '.join(changed)}){suffix}"
    return f"line {line_no}: unchanged{suffix}"


def format_member_list(rows: list[tuple], *, full: bool = False) -> str:
    """Format DB member rows as tab-separated output; hide email and Slack ID unless full=True."""
    if full:
        header = "slack_user_id\temail\tdisplay_name\trole\tlinux_account\tactive\tgoogle"
    else:
        header = "display_name\trole\tlinux_account\tactive\tgoogle"
    lines = [header]
    for sid, mail, name, role, acct, active, google_linked in rows:
        acct_str = acct if acct else "-"
        active_str = "yes" if active else "no"
        google_str = "yes" if google_linked else "no"
        if full:
            lines.append(f"{sid}\t{mail}\t{name}\t{role}\t{acct_str}\t{active_str}\t{google_str}")
        else:
            lines.append(f"{name}\t{role}\t{acct_str}\t{active_str}\t{google_str}")
    return "\n".join(lines) + "\n"


def _cmd_list(conninfo: str, *, full: bool) -> int:
    import psycopg

    with psycopg.connect(conninfo, autocommit=True) as conn:
        rows = conn.execute(
            "select slack_user_id, email, display_name, role::text, linux_account, active, "
            "(google_sub is not null) "
            "from ssc.members "
            "order by active desc, linux_account nulls first, display_name, id"
        ).fetchall()
    sys.stdout.write(format_member_list(rows, full=full))
    return 0


def _cmd_import(conninfo: str, *, actor: str, plan: bool, tsv_text: str) -> int:
    import json
    import psycopg

    actor = validate_actor(actor)
    parsed = parse_import_tsv(tsv_text)

    with psycopg.connect(conninfo, autocommit=False) as conn:
        conn.execute("lock table ssc.members in share row exclusive mode")
        existing_rows = conn.execute(
            "select id, slack_user_id, email, display_name, role::text, linux_account, active, google_sub "
            "from ssc.members order by id"
        ).fetchall()

        by_slack: dict[str, dict] = {}
        final_state: dict[str, dict] = {}
        pre_active_ops = 0
        for mid, sid, mail, name, role, acct, active, gsub in existing_rows:
            rec = {
                "id": mid,
                "slack_user_id": sid,
                "email": mail,
                "display_name": name,
                "role": role,
                "linux_account": acct,
                "active": bool(active),
                "google_sub": gsub,
            }
            by_slack[sid] = rec
            final_state[sid] = dict(rec)
            if active and role == "operator":
                pre_active_ops += 1

        actions: list[tuple[ImportRow, str, list[str], dict]] = []
        for row in parsed:
            cur = by_slack.get(row.slack_user_id)
            if cur is None:
                new_rec = {
                    "id": None,
                    "slack_user_id": row.slack_user_id,
                    "email": row.email,
                    "display_name": row.display_name,
                    "role": row.role if row.role is not None else "member",
                    "linux_account": row.linux_account,
                    "active": True,
                    "google_sub": None,
                }
                final_state[row.slack_user_id] = new_rec
                actions.append((row, "create", [], new_rec))
            else:
                new_acct = row.linux_account if row.linux_account is not None else cur["linux_account"]
                new_role = row.role if row.role is not None else cur["role"]
                new_gsub = cur["google_sub"] if cur["email"] == row.email else None
                changed: list[str] = []
                if cur["email"] != row.email:
                    changed.append("email")
                if cur["display_name"] != row.display_name:
                    changed.append("display_name")
                if cur["linux_account"] != new_acct:
                    changed.append("linux_account")
                if cur["role"] != new_role:
                    changed.append("role")
                new_rec = {
                    "id": cur["id"],
                    "slack_user_id": row.slack_user_id,
                    "email": row.email,
                    "display_name": row.display_name,
                    "role": new_role,
                    "linux_account": new_acct,
                    "active": cur["active"],
                    "google_sub": new_gsub,
                }
                final_state[row.slack_user_id] = new_rec
                actions.append((row, "update" if changed else "unchanged", changed, new_rec))

        # Check email and linux_account uniqueness across the entire post-import member table.
        row_line_by_slack = {row.slack_user_id: row.line_no for row in parsed}
        email_owners: dict[str, str] = {}
        acct_owners: dict[str, str] = {}
        for sid, rec in final_state.items():
            em = rec["email"]
            if em in email_owners:
                offending = row_line_by_slack.get(sid) or row_line_by_slack.get(email_owners[em])
                conn.rollback()
                raise ValueError(f"line {offending}: email already belongs to another member")
            email_owners[em] = sid

            ac = rec["linux_account"]
            if ac is not None:
                if ac in acct_owners:
                    offending = row_line_by_slack.get(sid) or row_line_by_slack.get(acct_owners[ac])
                    conn.rollback()
                    raise ValueError(f"line {offending}: linux_account already belongs to another member")
                acct_owners[ac] = sid

        post_active_ops = sum(1 for rec in final_state.values() if rec["active"] and rec["role"] == "operator")
        if post_active_ops < 1:
            conn.rollback()
            if pre_active_ops == 0:
                raise ValueError("cannot import without at least one active operator in an empty-operator database")
            raise ValueError("cannot remove the last active operator")

        created = 0
        updated = 0
        unchanged = 0
        report_lines: list[str] = []

        if not plan:
            # Clear reassigned linux_accounts first so atomic swaps between rows do not trip the unique index.
            reassigned_ids = [
                rec["id"]
                for _, kind, changed, rec in actions
                if kind == "update" and "linux_account" in changed and rec["id"] is not None
            ]
            if reassigned_ids:
                conn.execute(
                    "update ssc.members set linux_account = null where id = any(%s)",
                    (reassigned_ids,),
                )

        for row, kind, changed, rec in actions:
            report_lines.append(format_import_action(row.line_no, kind, changed, rec))
            if kind == "create":
                created += 1
                if not plan:
                    mid = conn.execute(
                        "insert into ssc.members "
                        "(slack_user_id, email, display_name, role, linux_account, active, updated_by) "
                        "values (%s, %s, %s, %s::ssc.member_role, %s, true, %s) returning id",
                        (
                            rec["slack_user_id"],
                            rec["email"],
                            rec["display_name"],
                            rec["role"],
                            rec["linux_account"],
                            actor,
                        ),
                    ).fetchone()[0]
                    detail = json.dumps({"role": rec["role"], "linux_account": rec["linux_account"], "active": True})
                    conn.execute(
                        "insert into ssc.member_events (member_id, actor, action, detail) "
                        "values (%s, %s, 'imported', %s::jsonb)",
                        (mid, actor, detail),
                    )
            elif kind == "update":
                updated += 1
                if not plan:
                    conn.execute(
                        "update ssc.members "
                        "set email = %s, display_name = %s, role = %s::ssc.member_role, "
                        "linux_account = %s, google_sub = %s, updated_at = now(), updated_by = %s "
                        "where id = %s",
                        (
                            rec["email"],
                            rec["display_name"],
                            rec["role"],
                            rec["linux_account"],
                            rec["google_sub"],
                            actor,
                            rec["id"],
                        ),
                    )
                    detail = json.dumps(
                        {
                            "fields": changed,
                            "role": rec["role"],
                            "linux_account": rec["linux_account"],
                            "active": rec["active"],
                        }
                    )
                    conn.execute(
                        "insert into ssc.member_events (member_id, actor, action, detail) "
                        "values (%s, %s, 'imported_update', %s::jsonb)",
                        (rec["id"], actor, detail),
                    )
            else:
                unchanged += 1

        if plan:
            conn.rollback()
            report_lines.append(f"plan: created={created} updated={updated} unchanged={unchanged} (no changes applied)")
        else:
            conn.commit()
            report_lines.append(f"imported: created={created} updated={updated} unchanged={unchanged}")

    sys.stdout.write("\n".join(report_lines) + "\n")
    return 0


def _cmd_set(
    conninfo: str,
    *,
    actor: str,
    slack_user_id: str,
    account: str | None,
    role: str | None,
    active: str | None,
) -> int:
    import json
    import psycopg

    actor = validate_actor(actor)
    sid = validate_slack_id(slack_user_id)
    acct_set, new_acct_val = parse_account_arg(account)
    new_role_val = parse_role_arg(role)
    new_active_val = parse_active_arg(active)
    if not acct_set and new_role_val is None and new_active_val is None:
        raise ValueError("specify at least one of --account, --role, or --active")

    with psycopg.connect(conninfo, autocommit=False) as conn:
        conn.execute("lock table ssc.members in share row exclusive mode")
        row = conn.execute(
            "select id, role::text, linux_account, active from ssc.members where slack_user_id = %s",
            (sid,),
        ).fetchone()
        if row is None:
            conn.rollback()
            raise ValueError(f"member {sid} not found")
        mid, cur_role, cur_acct, cur_active = row
        cur_active = bool(cur_active)

        target_role = new_role_val if new_role_val is not None else cur_role
        target_acct = new_acct_val if acct_set else cur_acct
        target_active = new_active_val if new_active_val is not None else cur_active

        if target_role == cur_role and target_acct == cur_acct and target_active == cur_active:
            conn.commit()
            print(f"unchanged ({sid})")
            return 0

        if target_acct is not None and conn.execute(
            "select 1 from ssc.members where linux_account = %s and id <> %s",
            (target_acct, mid),
        ).fetchone():
            conn.rollback()
            raise ValueError(f"linux_account {target_acct} already belongs to another member")

        if cur_role == "operator" and cur_active and (target_role != "operator" or not target_active):
            other_ops = conn.execute(
                "select count(*) from ssc.members where role = 'operator' and active and id <> %s",
                (mid,),
            ).fetchone()[0]
            if other_ops == 0:
                conn.rollback()
                raise ValueError("cannot demote or deactivate the last active operator")

        conn.execute(
            "update ssc.members set role = %s::ssc.member_role, linux_account = %s, active = %s, "
            "updated_at = now(), updated_by = %s where id = %s",
            (target_role, target_acct, target_active, actor, mid),
        )
        if not target_active:
            conn.execute("delete from ssc.sessions where member_id = %s", (mid,))
        detail = json.dumps({"role": target_role, "linux_account": target_acct, "active": target_active})
        conn.execute(
            "insert into ssc.member_events (member_id, actor, action, detail) values (%s, %s, 'updated', %s::jsonb)",
            (mid, actor, detail),
        )
        conn.commit()
        print(f"updated ({sid}: role={target_role}, account={target_acct or '-'}, active={'yes' if target_active else 'no'})")
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="members_lib.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_list = sub.add_parser("list")
    p_list.add_argument("--socket", default="/run/postgresql")
    p_list.add_argument("--database", default="ssc")
    p_list.add_argument("--full", action="store_true")

    p_imp = sub.add_parser("import")
    p_imp.add_argument("--socket", default="/run/postgresql")
    p_imp.add_argument("--database", default="ssc")
    p_imp.add_argument("--actor", required=True)
    p_imp.add_argument("--plan", action="store_true")

    p_set = sub.add_parser("set")
    p_set.add_argument("--socket", default="/run/postgresql")
    p_set.add_argument("--database", default="ssc")
    p_set.add_argument("--actor", required=True)
    p_set.add_argument("slack_user_id")
    p_set.add_argument("--account", default=None)
    p_set.add_argument("--role", default=None)
    p_set.add_argument("--active", default=None)

    args = parser.parse_args(argv)
    conninfo = f"postgresql:///{args.database}?host={args.socket}"
    try:
        if args.cmd == "list":
            return _cmd_list(conninfo, full=args.full)
        if args.cmd == "import":
            return _cmd_import(conninfo, actor=args.actor, plan=args.plan, tsv_text=sys.stdin.read())
        if args.cmd == "set":
            return _cmd_set(
                conninfo,
                actor=args.actor,
                slack_user_id=args.slack_user_id,
                account=args.account,
                role=args.role,
                active=args.active,
            )
    except ValueError as exc:
        print(f"members: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"members: I/O error: {exc.strerror or exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        sqlstate = getattr(exc, "sqlstate", None)
        if sqlstate:
            print(f"members: database error (sqlstate={sqlstate})", file=sys.stderr)
        else:
            print(f"members: unexpected {type(exc).__name__}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
