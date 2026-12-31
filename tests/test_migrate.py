import contextlib
import io
import os
import re
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import psycopg

from ssc_db import migrate as migrate_module
from ssc_db.migrate import MIGRATIONS, ROOT, Refused, main, migrate, pending, transaction_control
from stack import assert_test_database, scratch_database, stack

sys.path.insert(0, str(ROOT / "deploy"))
import backup_lib  # noqa: E402

ALL = [path.name for path in pending(set(), MIGRATIONS)]
FUNCTIONS = [path.name for path in sorted((ROOT / "functions").glob("*.sql"))]


def quiet(_line: str) -> None:
    pass


def checkout(migrations: dict[str, str] = {}, functions: dict[str, str] = {}) -> Path:
    """A directory like this repository, with the given files. Each argument is {name: sql}."""
    root = Path(tempfile.mkdtemp())
    for folder, files in (("migrations", migrations), ("functions", functions)):
        (root / folder).mkdir()
        for name, sql in files.items():
            (root / folder / name).write_text(sql, encoding="utf-8")
    return root


def returns(value: int, name: str = "f") -> str:
    return f"create or replace function ssc.{name}() returns int language sql as $$ select {value} $$;"


class PendingTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        for name in ("0002_b.sql", "0001_a.sql", "notes.txt"):
            (self.dir / name).write_text("select 1;", encoding="utf-8")

    def test_orders_by_name_and_ignores_other_files(self):
        self.assertEqual([p.name for p in pending(set(), self.dir)], ["0001_a.sql", "0002_b.sql"])

    def test_skips_applied(self):
        self.assertEqual([p.name for p in pending({"0001_a.sql"}, self.dir)], ["0002_b.sql"])

    def test_an_applied_name_missing_from_the_directory_is_an_error(self):
        with self.assertRaisesRegex(ValueError, "0000_gone.sql"):
            pending({"0000_gone.sql"}, self.dir)


class TransactionControlTest(unittest.TestCase):
    def test_names_a_statement_that_ends_the_transaction(self):
        self.assertEqual(transaction_control("create table t (i int); commit; select 1/0;"), "commit")
        self.assertEqual(transaction_control("BEGIN;\ncreate table t (i int);"), "begin")
        self.assertEqual(transaction_control("select 1;\n  Rollback ;"), "rollback")
        self.assertEqual(transaction_control("start  transaction; select 1;"), "start transaction")

    def test_ignores_function_bodies_strings_and_comments(self):
        sql = """
            -- commit;
            /* rollback; */
            create function f() returns void language plpgsql as $$ begin perform 1; end; $$;
            create procedure g() language plpgsql as $body$ begin commit; end; $body$;
            select 'commit; begin', "end", E'it\\'s; commit;';
        """
        self.assertIsNone(transaction_control(sql))

    def test_allows_savepoints(self):
        self.assertIsNone(transaction_control("savepoint a; rollback to savepoint a; release a;"))


class MigrateTest(unittest.TestCase):
    def setUp(self):
        self.url = scratch_database(stack())

    def scalar(self, sql: str):
        with psycopg.connect(self.url) as conn:
            return conn.execute(sql).fetchone()[0]

    def applied(self) -> list[str]:
        with psycopg.connect(self.url) as conn:
            return [r[0] for r in conn.execute("select name from ssc.schema_migrations order by name")]

    def apply_before(self, conn: psycopg.Connection, name: str) -> None:
        """Give the empty database the migrations before this one, and no functions of functions/."""
        conn.execute("create schema ssc; create table ssc.schema_migrations "
                     "(name text primary key, applied_at timestamptz not null default now())")
        for earlier in ALL[:ALL.index(name)]:
            conn.execute((MIGRATIONS / earlier).read_bytes())
            conn.execute("insert into ssc.schema_migrations (name) values (%s)", (earlier,))

    def test_second_run_applies_nothing(self):
        self.assertEqual(migrate(self.url, log=quiet), ALL)
        self.assertEqual(migrate(self.url, log=quiet), [])
        self.assertEqual(self.applied(), ALL)

    def test_plan_reads_only(self):
        self.assertEqual(migrate(self.url, plan=True, log=quiet), ALL)
        self.assertIsNone(self.scalar("select to_regnamespace('ssc')"))
        migrate(self.url, log=quiet)
        self.assertEqual(migrate(self.url, plan=True, log=quiet), [])

    def test_plan_says_up_to_date_only_when_nothing_is_pending(self):
        every_run = [f"would apply functions/{name}" for name in FUNCTIONS]
        lines: list[str] = []
        migrate(self.url, plan=True, log=lines.append)
        self.assertEqual(lines, [f"pending {name}" for name in ALL] + every_run)
        migrate(self.url, log=quiet)
        lines.clear()
        migrate(self.url, plan=True, log=lines.append)
        self.assertEqual(lines, ["migrations up to date"] + every_run)

    def test_a_database_of_0002_gets_the_new_tables_and_functions_and_keeps_its_members(self):
        with psycopg.connect(self.url) as conn:
            self.apply_before(conn, "0003_machine_reservations.sql")
            self.assertEqual(backup_lib._check_privileges(conn), [])        # a dump from then can still be checked
            conn.execute("select ssc.ax_register_member('U0OLD01', 'old@example.com', 'Old', 'test')")
            conn.execute("update ssc.members set role = 'operator', linux_account = 'ssc01'")
        self.assertEqual(migrate(self.url, log=quiet), ALL[2:])
        with psycopg.connect(self.url) as conn:
            self.assertEqual(backup_lib._check_privileges(conn), [])
            self.assertEqual(conn.execute("select ssc.tcad_cancel('ssc01', gen_random_uuid()) ->> 'result'").fetchone(), ("not_found",))
            self.assertEqual(conn.execute("select role::text from ssc.ax_members()").fetchall(), [("owner",)])

    def test_requests_of_a_tool_that_goes_go_with_it(self):
        with psycopg.connect(self.url) as conn:
            self.apply_before(conn, "0007_tools_in_use.sql")
            conn.execute("insert into ssc.members (slack_user_id, email, updated_by) values ('U0OLD01', 'old@example.com', 'test')")
            conn.execute("insert into ssc.requests (id, member_id, channel, tool) "
                         "select gen_random_uuid(), m.id, 'mcp', t from ssc.members m, unnest(array['reserve', 'slack_search']) t")
        migrate(self.url, log=quiet)
        with psycopg.connect(self.url) as conn:
            self.assertEqual(conn.execute("select tool from ssc.requests").fetchall(), [("slack_search",)])

    def test_a_database_of_0007_gets_the_ten_boards_once(self):
        rows = ("select jsonb_agg(i order by i.id)::text || (select jsonb_agg(l)::text from ssc.equipment_lockers l) "
                "from ssc.equipment_items i")
        with psycopg.connect(self.url) as conn:
            self.apply_before(conn, "0008_equipment.sql")
        self.assertEqual(migrate(self.url, log=quiet), ALL[ALL.index("0008_equipment.sql"):])
        with psycopg.connect(self.url) as conn:
            self.assertEqual(conn.execute("select model, case_label, has_cable, condition from ssc.equipment_items "
                                          "order by sort_order").fetchall(),
                             [("Arty A7-100T", label, label != "36", "available") for label in ("8", "9", "10", "11", "14", "36")]
                             + [("Nexys A7-100T", label, True, "available") for label in ("n3", "n4", "n12", "n13")])
            self.assertEqual(conn.execute("select id, location, passcode from ssc.equipment_lockers").fetchall(),
                             [("main", None, None)])
            self.assertEqual(backup_lib._check_privileges(conn), [])
        before = self.scalar(rows)
        self.assertEqual(migrate(self.url, log=quiet), [])
        self.assertEqual(self.scalar(rows), before)

    def test_a_database_of_0008_gets_the_cockpit_tables_once(self):
        with psycopg.connect(self.url) as conn:
            self.apply_before(conn, "0009_cockpit.sql")
            self.assertEqual(backup_lib._check_privileges(conn), [])
        self.assertEqual(migrate(self.url, log=quiet), ALL[ALL.index("0009_cockpit.sql"):])
        with psycopg.connect(self.url) as conn:
            self.assertEqual(
                conn.execute("select id, login, seen_at from ssc.cockpit_machines order by sort_order").fetchall(),
                [(name, f"ssc_control_{name}", None) for name in ("db", "pc", "laptop", "worker")],
            )
            self.assertEqual(backup_lib._check_privileges(conn), [])
        self.assertEqual(migrate(self.url, log=quiet), [])

    def test_a_database_of_0011_keeps_its_faults_and_takes_the_new_kind(self):
        fault = "insert into ssc.incidents (source, machine_id, kind, subject, label) values ('machine', 'db', %s, 'x', 'x')"
        with psycopg.connect(self.url) as conn:
            self.apply_before(conn, "0012_cockpit_applies.sql")
            for kind in ("program", "machine_silent"):
                conn.execute(fault, (kind,))
            conn.execute("insert into ssc.incidents (source, kind, subject, label) values ('bot', 'module_error', 'x', 'x')")
        self.assertEqual(migrate(self.url, log=quiet), ALL[ALL.index("0012_cockpit_applies.sql"):])
        with psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute(fault, ("apply",))
            for kind in ("module_error", "other"):                   # not of a machine, and none at all
                with self.subTest(kind=kind), self.assertRaises(psycopg.errors.CheckViolation):
                    conn.execute(fault, (kind,))
            self.assertEqual([kind for kind, in conn.execute("select kind from ssc.incidents order by id")],
                             ["program", "machine_silent", "module_error", "apply"])
            self.assertEqual(backup_lib._check_privileges(conn), [])

    def test_a_database_of_0012_gives_its_session_two_more_columns(self):
        with psycopg.connect(self.url) as conn:
            self.apply_before(conn, "0013_papers.sql")
            conn.execute("create function ssc.web_session(p_token_hash bytea) returns table (member_id bigint, display_name text, "
                         "email text, role ssc.member_role, linux_account text) language sql as "
                         "$$ select null::bigint, '', '', 'member'::ssc.member_role, '' $$")
        self.assertEqual(migrate(self.url, log=quiet), ALL[ALL.index("0013_papers.sql"):])
        with psycopg.connect(self.url) as conn:
            answer = conn.execute("select * from ssc.web_session(null)")
            self.assertEqual([column.name for column in answer.description],
                             ["member_id", "display_name", "email", "role", "linux_account", "division", "generation"])
            self.assertEqual(backup_lib._check_privileges(conn), [])

    def test_a_second_run_changes_no_table(self):
        columns = ("select string_agg(concat_ws(' ', attrelid::regclass, attname, atttypid::regtype, attnotnull), ', ' "
                   "order by attrelid, attnum) from pg_attribute join pg_class c on c.oid = attrelid "
                   "where relnamespace = 'ssc'::regnamespace and attnum > 0")
        rows = "select jsonb_agg(r order by r.sort_order) from ssc.resources r"
        migrate(self.url, log=quiet)
        before = self.scalar(columns), self.scalar(rows)
        migrate(self.url, log=quiet)
        self.assertEqual((self.scalar(columns), self.scalar(rows)), before)

    def test_a_run_is_applied_whole_or_not_at_all(self):
        reads = "create or replace function ssc.a() returns int language sql as $$ select {} from ssc.t1 $$;"
        root = checkout(migrations={"0001_t1.sql": "create table ssc.t1 (old int); insert into ssc.t1 values (7);"},
                        functions={"a.sql": reads.format("old")})
        migrate(self.url, root, log=quiet)
        renames = "alter table ssc.t1 rename old to fresh;"
        for files in ({"migrations/0002_bad.sql": renames + " select 1/0;"},
                      {"migrations/0002_ok.sql": renames},
                      {"migrations/0002_ok.sql": renames, "functions/b.sql": "select 1/0;"},
                      {"migrations/0002_breaks_the_record.sql": "drop table ssc.schema_migrations;"}):
            with self.subTest(files=list(files)):
                for name, text in files.items():
                    (root / name).write_text(text, encoding="utf-8")
                with self.assertRaises(psycopg.Error):
                    migrate(self.url, root, log=quiet)
                self.assertEqual((self.applied(), self.scalar("select ssc.a()")), (["0001_t1.sql"], 7))
                for name in files:
                    (root / name).unlink()

    def test_a_right_that_left_the_files_is_gone(self):
        grants = returns(1, "a") + " grant execute on function ssc.a() to {};"
        may = "select has_function_privilege('{}', 'ssc.a()', 'execute')"
        root = checkout(functions={"a.sql": grants.format("ssc_web, ssc_ax")})
        migrate(self.url, root, log=quiet)
        (root / "functions" / "a.sql").write_text(grants.format("ssc_web"), encoding="utf-8")
        migrate(self.url, root, log=quiet)
        self.assertEqual([self.scalar(may.format(role)) for role in ("ssc_web", "ssc_ax")], [True, False])

    def test_a_file_that_would_end_the_transaction_stops_the_run_before_any_file(self):
        ok, commits = "create table ssc.t4 (id int);", "create table ssc.t5 (id int); commit; select 1/0;"
        for root in (checkout(migrations={"0001_ok.sql": ok, "0002_commits.sql": commits}),
                     checkout(migrations={"0001_ok.sql": ok}, functions={"commits.sql": commits})):
            for plan in (True, False):
                with self.subTest(root=root, plan=plan):
                    with self.assertRaisesRegex(ValueError, "commits.sql.*commit"):
                        migrate(self.url, root, plan=plan, log=quiet)
                    self.assertIsNone(self.scalar("select to_regclass('ssc.t4')"))
                    self.assertIsNone(self.scalar("select to_regclass('ssc.t5')"))

    def test_functions_are_applied_on_every_run(self):
        root = checkout(migrations={"0001_ok.sql": "create table ssc.t6 (id int);"},
                        functions={"a.sql": returns(1, "a"), "b.sql": returns(1, "b")})
        migrate(self.url, root, log=quiet)
        (root / "functions" / "b.sql").write_text(returns(2, "b"), encoding="utf-8")
        self.assertEqual(migrate(self.url, root, plan=True, log=quiet), [])
        self.assertEqual(self.scalar("select ssc.b()"), 1)
        self.assertEqual(migrate(self.url, root, log=quiet), [])
        self.assertEqual((self.scalar("select ssc.a()"), self.scalar("select ssc.b()")), (1, 2))

    def test_the_function_files_commit_together(self):
        root = checkout(functions={"a.sql": returns(1, "a"), "b.sql": returns(1, "b")})
        migrate(self.url, root, log=quiet)
        (root / "functions" / "a.sql").write_text(returns(2, "a"), encoding="utf-8")
        (root / "functions" / "b.sql").write_text("select 1/0;", encoding="utf-8")
        with self.assertRaises(psycopg.Error):
            migrate(self.url, root, log=quiet)
        self.assertEqual(self.scalar("select ssc.a()"), 1)

    def test_a_function_may_call_one_of_a_later_file_but_not_one_of_none(self):
        calls_b = "create or replace function ssc.a() returns int language sql as $$ select ssc.b() $$;"
        with self.assertRaises(psycopg.errors.UndefinedFunction):
            migrate(self.url, checkout(functions={"a.sql": calls_b}), log=quiet)
        migrate(self.url, checkout(functions={"a.sql": calls_b, "b.sql": returns(7, "b")}), log=quiet)
        self.assertEqual(self.scalar("select ssc.a()"), 7)

    def test_a_function_that_no_file_defines_stops_the_run_until_a_file_drops_it(self):
        root = checkout(functions={"a.sql": returns(1, "a"), "b.sql": returns(1, "b")})
        migrate(self.url, root, log=quiet)
        (root / "functions" / "a.sql").write_text(returns(2, "a"), encoding="utf-8")
        (root / "functions" / "b.sql").write_text(returns(2, "b").replace("b()", "b(n int default 0)"), encoding="utf-8")
        with self.assertRaisesRegex(Refused, r"no file in functions/ defines ssc\.b\(\)"):
            migrate(self.url, root, log=quiet)
        self.assertEqual((self.scalar("select ssc.a()"), self.scalar("select ssc.b()")), (1, 1))
        (root / "functions" / "removed.sql").write_text("drop function if exists ssc.b();", encoding="utf-8")
        for _ in range(2):
            migrate(self.url, root, log=quiet)
            self.assertEqual((self.scalar("select ssc.a()"), self.scalar("select ssc.b()")), (2, 2))
        migrate(scratch_database(stack()), root, log=quiet)           # where b() never was

    def test_the_functions_of_earlier_commits_go_and_the_callers_of_then_still_work(self):
        removed = re.sub(r"--[^\n]*", "", (ROOT / "functions" / "removed.sql").read_text(encoding="utf-8"))
        signatures = re.findall(r"ssc\.\w+\([^)]*\)", removed)
        migrate(self.url, log=quiet)
        with psycopg.connect(self.url) as conn:
            for signature in signatures:
                conn.execute(f"create function {signature} returns int language sql as 'select 1'")
        migrate(self.url, log=quiet)
        with psycopg.connect(self.url, autocommit=True) as conn:
            self.assertEqual([s for s in signatures if conn.execute("select to_regprocedure(%s)", (s,)).fetchone()[0]], [])
            # Two functions that fit would be 42725. This is the session, so one was found.
            for more in ("", ", p_updated_at => now()"):
                with self.subTest(more=more), self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    conn.execute("select ssc.op_update_member(p_token_hash => '\\x00', p_member_id => 1, p_role => 'member', "
                                 f"p_linux_account => null, p_active => true, p_division => null, p_generation => null{more})")

    def test_the_command_reports_a_refusal_in_one_line_and_exits_1(self):
        migrate(self.url, log=quiet)
        with psycopg.connect(self.url) as conn:
            conn.execute("insert into ssc.schema_migrations (name) values ('0000_gone.sql')")
        for argv in ([], ["--plan"]):
            stderr = io.StringIO()
            with self.subTest(argv=argv), mock.patch.dict(os.environ, {"DATABASE_URL": self.url}), \
                    contextlib.redirect_stderr(stderr):
                self.assertEqual(main(argv), 1)
                self.assertRegex(stderr.getvalue(), r"\Aapplied but missing from .*: 0000_gone\.sql\n\Z")

    def test_the_command_reports_an_error_of_the_database_in_one_line(self):
        root = checkout(functions={"a.sql": "select 1/0;"})
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {"DATABASE_URL": self.url}), contextlib.redirect_stderr(stderr), \
                mock.patch.object(migrate_module, "migrate", lambda url, **options: migrate(url, root, log=quiet)):
            self.assertEqual(main([]), 1)
        self.assertEqual(stderr.getvalue(), "functions/a.sql: division by zero (nothing was changed)\n")

    def test_two_runners_apply_each_file_once(self):
        results, errors = [], []

        def run():
            try:
                results.append(migrate(self.url, log=quiet))
            except Exception as error:
                errors.append(error)

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(results), [[], ALL])


class GuardTest(unittest.TestCase):
    def test_refuses_a_database_not_named_ssc_test(self):
        with self.assertRaisesRegex(RuntimeError, "postgres"):
            assert_test_database("postgres")
        assert_test_database("ssc_test")
        assert_test_database("ssc_test_scratch")


class CommandLineTest(unittest.TestCase):
    def test_without_database_url_it_exits_1_and_says_why(self):
        environ = {k: v for k, v in os.environ.items() if k != "DATABASE_URL"}
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, environ, clear=True), contextlib.redirect_stderr(stderr):
            self.assertEqual(main([]), 1)
        self.assertIn("DATABASE_URL is not set", stderr.getvalue())

    def test_a_connection_error_does_not_quote_the_connection_string(self):
        for url in ("postgresql://owner:SYNTH pw@127.0.0.1:1/db", "postgresql://owner:SYNTH@pw/x@127.0.0.1:1/db"):
            stderr = io.StringIO()
            with self.subTest(url=url), mock.patch.dict(os.environ, {"DATABASE_URL": url}), \
                    contextlib.redirect_stderr(stderr):
                self.assertEqual(main(["--plan"]), 1)
                self.assertIn("could not connect", stderr.getvalue())
                self.assertNotIn("SYNTH", stderr.getvalue())
                self.assertNotIn("pw", stderr.getvalue())
