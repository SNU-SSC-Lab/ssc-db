"""Backup, restore-check, and role-check helpers for the DB machine.

Pure functions handle manifest formatting/parsing, filename validation, and
retention pruning. PostgreSQL subcommands connect over the local Unix socket
with peer authentication (no password).
"""
import argparse
import re
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DUMP_RE = re.compile(r"^(ssc-db-(\d{8}T\d{6}Z))\.dump$")
REQUIRED_ROLES = ("ssc_web", "ssc_ax", "web_anon", "ssc_rest")
CALLERS = {"web_": {"ssc_web"}, "op_": {"ssc_web"}, "ax_": {"ssc_ax"}, "_": set()}

EXECUTORS_SQL = """
    select f.oid::regprocedure::text, substring(f.proname from '^[^_]*_'), array(
             select 'public' where has_function_privilege('public', f.oid, 'execute')
             union all
             select r.rolname::text from pg_roles r
              where not r.rolsuper and exists (
                      select from aclexplode(f.proacl) a
                       where a.grantee <> 0 and (a.grantee = r.oid or not r.rolcanlogin
                                                 and pg_has_role(r.oid, a.grantee, 'member')))
             union all
             select a.grantee::regrole::text || ' with grant option' from aclexplode(f.proacl) a where a.is_grantable
             union all
             select 'owner ' || f.proowner::regrole::text
              where f.proowner <> (select nspowner from pg_namespace where oid = f.pronamespace))
      from pg_proc f where f.pronamespace = 'ssc'::regnamespace
"""

OUTSIDE_SQL = """
    select f.oid::regprocedure::text from pg_proc f
     where f.pronamespace <> 'ssc'::regnamespace and f.oid >= 16384
       and not exists (select from pg_depend
                        where classid = 'pg_proc'::regclass and objid = f.oid and deptype = 'e')
"""


def parse_backup_stem(filename: str) -> str | None:
    """Return the validated backup stem for a .dump filename, or None."""
    if not filename or "/" in filename or "\\" in filename or filename.startswith("."):
        return None
    match = DUMP_RE.match(filename)
    if not match:
        return None
    stem, stamp = match.group(1), match.group(2)
    try:
        datetime.strptime(stamp, "%Y%m%dT%H%M%SZ")
    except ValueError:
        return None
    return stem


def format_manifest(
    migrations: list[str],
    counts: dict[str, int],
    *,
    deployed_commit: str | None = None,
) -> str:
    """Format optional deployed commit, applied migrations, and per-table row counts."""
    lines: list[str] = []
    if deployed_commit:
        lines.append("# deployed_commit")
        lines.append(f"commit\t{deployed_commit.strip()}")
    lines.append("# schema_migrations")
    for name in sorted(migrations):
        lines.append(f"migration\t{name}")
    lines.append("# table_counts")
    for table in sorted(counts):
        value = counts[table]
        if type(value) is not int or value < 0:
            raise ValueError(f"invalid row count for {table}: {value!r}")
        lines.append(f"table\t{table}\t{value}")
    return "\n".join(lines) + "\n"


def parse_deployed_commit(text: str) -> str | None:
    """Return the optional deployed commit recorded in a .counts manifest, or None."""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if parts[0] == "commit" and len(parts) == 2 and parts[1]:
            return parts[1]
    return None


def parse_manifest(text: str) -> tuple[list[str], dict[str, int]]:
    """Parse a .counts manifest into (migrations, {schema.table: count})."""
    migrations: list[str] = []
    counts: dict[str, int] = {}
    commit_seen = False
    for lineno, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if parts[0] == "commit" and len(parts) == 2 and parts[1]:
            if commit_seen:
                raise ValueError(f"line {lineno}: duplicate commit entry")
            commit_seen = True
        elif parts[0] == "migration" and len(parts) == 2 and parts[1]:
            if parts[1] in migrations:
                raise ValueError(f"line {lineno}: duplicate migration {parts[1]!r}")
            migrations.append(parts[1])
        elif parts[0] == "table" and len(parts) == 3 and parts[1]:
            if parts[1] in counts:
                raise ValueError(f"line {lineno}: duplicate table {parts[1]!r}")
            try:
                value = int(parts[2])
            except ValueError as exc:
                raise ValueError(f"line {lineno}: non-integer count {parts[2]!r}") from exc
            if value < 0:
                raise ValueError(f"line {lineno}: negative count {value}")
            counts[parts[1]] = value
        else:
            raise ValueError(f"line {lineno}: malformed manifest entry {raw!r}")
    if not counts:
        raise ValueError("manifest contains no table counts")
    return sorted(migrations), counts


def diff_counts(expected: dict[str, int], actual: dict[str, int]) -> list[str]:
    """Return human-readable differences between expected and actual row counts."""
    diffs = []
    for table in sorted(set(expected) | set(actual)):
        if table not in actual:
            diffs.append(f"{table}: expected {expected[table]}, missing in restored DB")
        elif table not in expected:
            diffs.append(f"{table}: unexpected table in restored DB (got {actual[table]})")
        elif expected[table] != actual[table]:
            diffs.append(f"{table}: expected {expected[table]}, got {actual[table]}")
    return diffs


def diff_migrations(expected: list[str], actual: list[str]) -> list[str]:
    """Return differences between expected and actual applied migration names."""
    exp_set, act_set = set(expected), set(actual)
    diffs = []
    for name in sorted(exp_set - act_set):
        diffs.append(f"migration missing in restored DB: {name}")
    for name in sorted(act_set - exp_set):
        diffs.append(f"unexpected migration in restored DB: {name}")
    return diffs


def select_expired_stems(
    filenames: list[str],
    *,
    keep: int = 14,
    protect: str | None = None,
) -> list[str]:
    """Return oldest validated backup stems beyond `keep`, never returning `protect`."""
    if type(keep) is not int or keep < 1:
        raise ValueError(f"keep must be a positive integer, got {keep!r}")
    stems = sorted({stem for name in filenames if (stem := parse_backup_stem(name)) is not None})
    if len(stems) <= keep:
        return []
    candidates = [s for s in stems if s != protect]
    to_remove = len(stems) - keep
    return candidates[:to_remove]


def prune_backup_dir(
    directory: Path,
    *,
    keep: int = 14,
    protect: str | None = None,
    max_tmp_age: int = 86400,
    now: float | None = None,
) -> list[str]:
    """Remove expired backup triplets and stale dotfiles (.tmp) from `directory`."""
    entries = [p.name for p in directory.iterdir() if p.is_file()]
    expired = select_expired_stems(entries, keep=keep, protect=protect)
    for stem in expired:
        for ext in (".dump", ".counts", ".sha256"):
            target = directory / f"{stem}{ext}"
            if target.exists():
                target.unlink()

    cutoff = (time.time() if now is None else now) - max_tmp_age
    for path in directory.iterdir():
        if path.is_file() and path.name.startswith(".") and path.name.endswith(".tmp"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
            except FileNotFoundError:
                pass
    return expired


def check_backup_freshness(
    directory: Path,
    *,
    max_age_hours: float = 48.0,
    require_backup: bool = False,
    now: float | None = None,
) -> tuple[bool, str]:
    """Check that the newest valid .dump in `directory` is younger than `max_age_hours`."""
    valid = (
        [p for p in directory.iterdir() if p.is_file() and parse_backup_stem(p.name) is not None]
        if directory.is_dir()
        else []
    )
    if not valid:
        if require_backup:
            return False, f"no backup found in {directory}"
        return True, f"no backup yet in {directory}"
    newest = max(valid, key=lambda p: p.stat().st_mtime)
    age_hours = max(0.0, ((time.time() if now is None else now) - newest.stat().st_mtime) / 3600.0)
    if age_hours > max_age_hours:
        return False, f"latest backup {newest.name} is {age_hours:.1f}h old (limit {max_age_hours:g}h)"
    return True, f"latest backup {newest.name} is {age_hours:.1f}h old"


def query_table_counts(conn) -> dict[str, int]:
    """Return {schema.table: count(*)} for every non-system table."""
    from psycopg import sql

    tables = conn.execute(
        "select schemaname, tablename from pg_tables "
        "where schemaname not in ('pg_catalog', 'information_schema') "
        "order by schemaname, tablename"
    ).fetchall()
    counts: dict[str, int] = {}
    for schema, table in tables:
        ident = sql.Identifier(schema, table)
        value = conn.execute(sql.SQL("select count(*) from {}").format(ident)).fetchone()[0]
        counts[f"{schema}.{table}"] = int(value)
    return counts


def query_migrations(conn) -> list[str]:
    if conn.execute("select to_regclass('ssc.schema_migrations')").fetchone()[0] is None:
        return []
    return [row[0] for row in conn.execute("select name from ssc.schema_migrations order by name")]


def snapshot_and_dump(
    database: str,
    socket_dir: str,
    dump_path: Path,
    manifest_path: Path,
    *,
    on_snapshot: Callable[[str], None] | None = None,
) -> tuple[list[str], dict[str, int]]:
    """Export one REPEATABLE READ snapshot, record counts + migrations, and pg_dump that snapshot."""
    import psycopg

    conninfo = f"postgresql:///{database}?host={socket_dir}"
    with psycopg.connect(conninfo, autocommit=False) as conn:
        conn.execute("set transaction isolation level repeatable read, read only")
        snap = conn.execute("select pg_export_snapshot()").fetchone()[0]
        migrations = query_migrations(conn)
        counts = query_table_counts(conn)
        if on_snapshot is not None:
            on_snapshot(snap)
        subprocess.run(
            [
                "pg_dump",
                "--format=custom",
                f"--snapshot={snap}",
                f"--file={dump_path}",
                f"--host={socket_dir}",
                database,
            ],
            check=True,
        )
        conn.rollback()
    commit_file = ROOT / "DEPLOYED_COMMIT"
    deployed_commit = commit_file.read_text(encoding="utf-8").strip() if commit_file.is_file() else None
    manifest_path.write_text(
        format_manifest(migrations, counts, deployed_commit=deployed_commit),
        encoding="utf-8",
    )
    return migrations, counts


def cleanup_stale_check_dbs(socket_dir: str) -> list[str]:
    """Drop idle leftover ssc_restore_check_* databases from previously killed runs."""
    import psycopg
    from psycopg import sql

    dropped: list[str] = []
    conninfo = f"postgresql:///postgres?host={socket_dir}"
    with psycopg.connect(conninfo, autocommit=True) as conn:
        stale = [
            row[0]
            for row in conn.execute(
                "select d.datname from pg_database d "
                "where d.datname like 'ssc_restore_check_%' "
                "and not exists (select 1 from pg_stat_activity a where a.datname = d.datname)"
            )
        ]
        for name in stale:
            conn.execute(sql.SQL("drop database if exists {} with (force)").format(sql.Identifier(name)))
            dropped.append(name)
    return dropped


def verify_restored_split(
    database: str,
    socket_dir: str,
    manifest_path: Path,
) -> tuple[list[str], list[str]]:
    """Verify a restored DB and separate (content_errors, privilege_errors)."""
    import psycopg
    from ssc_db.migrate import migrate

    expected_migrations, expected_counts = parse_manifest(manifest_path.read_text(encoding="utf-8"))
    conninfo = f"postgresql:///{database}?host={socket_dir}"
    content_errors: list[str] = []
    privilege_errors: list[str] = []

    with psycopg.connect(conninfo, autocommit=False) as conn:
        content_errors.extend(diff_counts(expected_counts, query_table_counts(conn)))
        content_errors.extend(diff_migrations(expected_migrations, query_migrations(conn)))

        # RLS: enabled on every table in schema ssc except schema_migrations.
        rls_rows = conn.execute(
            "select c.relname, c.relrowsecurity from pg_class c "
            "join pg_namespace n on n.oid = c.relnamespace "
            "where n.nspname = 'ssc' and c.relkind in ('r', 'p') order by c.relname"
        ).fetchall()
        for relname, enabled in rls_rows:
            if relname == "schema_migrations":
                if enabled:
                    privilege_errors.append("ssc.schema_migrations unexpectedly has RLS enabled")
            elif not enabled:
                privilege_errors.append(f"ssc.{relname}: RLS is disabled")

        # Function execution privileges match the prefix contract and no PUBLIC execute exists.
        for func, prefix, roles in conn.execute(EXECUTORS_SQL):
            want = CALLERS.get(prefix)
            if set(roles) != want:
                privilege_errors.append(
                    f"function {func}: executors {sorted(roles)} != expected {sorted(want or ())}"
                )

        for (func,) in conn.execute(OUTSIDE_SQL):
            privilege_errors.append(f"unexpected function outside schema ssc: {func}")

        # Verify ALTER DEFAULT PRIVILEGES still blocks PUBLIC execute on new functions.
        with conn.transaction(force_rollback=True):
            conn.execute("create function ssc._restore_check_probe() returns int language sql as 'select 1'")
            if conn.execute(
                "select has_function_privilege('public', 'ssc._restore_check_probe()'::regprocedure, 'execute')"
            ).fetchone()[0]:
                privilege_errors.append("ALTER DEFAULT PRIVILEGES did not revoke PUBLIC execute on new functions")
        conn.rollback()

    pending = migrate(conninfo, plan=True, log=lambda _: None)
    if pending:
        content_errors.append(f"restored DB has pending migrations: {', '.join(pending)}")
    return content_errors, privilege_errors


def verify_restored(database: str, socket_dir: str, manifest_path: Path) -> list[str]:
    content_errors, privilege_errors = verify_restored_split(database, socket_dir, manifest_path)
    return content_errors + privilege_errors


def check_roles(socket_dir: str) -> list[str]:
    """Verify the roles created by migrations and deploy/install.sh already exist."""
    import psycopg

    conninfo = f"postgresql:///postgres?host={socket_dir}"
    errors: list[str] = []
    with psycopg.connect(conninfo, autocommit=True) as conn:
        present = {
            row[0]
            for row in conn.execute(
                "select rolname from pg_roles where rolname = any(%s)", (list(REQUIRED_ROLES),)
            )
        }
        missing = [role for role in REQUIRED_ROLES if role not in present]
        if missing:
            errors.append(
                f"missing database roles ({', '.join(missing)}); run deploy/install.sh first"
            )
            return errors
        for member_role in ("ssc_web", "web_anon"):
            if not conn.execute(
                "select pg_has_role('ssc_rest', %s, 'member')", (member_role,)
            ).fetchone()[0]:
                errors.append(f"role ssc_rest lacks membership in {member_role}; run deploy/install.sh first")
        if conn.execute("select pg_has_role('ssc_rest', 'ssc_ax', 'member')").fetchone()[0]:
            errors.append("role ssc_rest must not be a member of ssc_ax")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="backup_lib.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_dump = sub.add_parser("snapshot-dump")
    p_dump.add_argument("--database", default="ssc")
    p_dump.add_argument("--socket", default="/run/postgresql")
    p_dump.add_argument("--dump", required=True, type=Path)
    p_dump.add_argument("--manifest", required=True, type=Path)

    p_ver = sub.add_parser("verify-restored")
    p_ver.add_argument("--database", required=True)
    p_ver.add_argument("--socket", default="/run/postgresql")
    p_ver.add_argument("--manifest", required=True, type=Path)

    p_roles = sub.add_parser("check-roles")
    p_roles.add_argument("--socket", default="/run/postgresql")

    p_prune = sub.add_parser("prune")
    p_prune.add_argument("--dir", required=True, type=Path)
    p_prune.add_argument("--keep", type=int, default=14)
    p_prune.add_argument("--protect", default=None)

    p_clean = sub.add_parser("cleanup-stale-check-dbs")
    p_clean.add_argument("--socket", default="/run/postgresql")

    args = parser.parse_args(argv)
    if args.cmd == "snapshot-dump":
        _, counts = snapshot_and_dump(args.database, args.socket, args.dump, args.manifest)
        summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        print(f"snapshot-dump ok: {summary}")
        return 0
    if args.cmd == "verify-restored":
        content_errors, privilege_errors = verify_restored_split(args.database, args.socket, args.manifest)
        for err in content_errors:
            print(f"FAIL(content): {err}", file=sys.stderr)
        for err in privilege_errors:
            print(f"FAIL(privileges): {err}", file=sys.stderr)
        if content_errors:
            return 1
        if privilege_errors:
            return 2
        print(f"verify-restored ok: {args.database}")
        return 0
    if args.cmd == "check-roles":
        errors = check_roles(args.socket)
        if errors:
            for err in errors:
                print(f"restore: {err}", file=sys.stderr)
            return 1
        return 0
    if args.cmd == "prune":
        removed = prune_backup_dir(args.dir, keep=args.keep, protect=args.protect)
        if removed:
            print(f"pruned: {', '.join(removed)}")
        return 0
    if args.cmd == "cleanup-stale-check-dbs":
        dropped = cleanup_stale_check_dbs(args.socket)
        if dropped:
            print(f"cleaned stale scratch DBs: {', '.join(dropped)}")
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
