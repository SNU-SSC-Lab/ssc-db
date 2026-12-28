"""The contract as a caller sees it over PostgREST, and the function privileges behind it.

The numbers beside the tests are acceptance rows of SPEC-0001.
"""
import time
import unittest

import psycopg

from ssc_db.rest import get, rpc, token
from stack import assert_test_database, digest, stack

MAIL = "synthetic.case@example.com"

# Who may execute a function of schema ssc, by the prefix of its name.
CALLERS = {"web_": {"ssc_web"}, "op_": {"ssc_web"}, "ax_": {"ssc_ax"}, "tcad_": {"ssc_tcad"}, "_": set()}
# What each role may call. A caller finds nothing else.
CONTRACT = {
    "ssc_web": {
        "web_login", "web_session", "web_logout",
        "web_machines", "web_reserve", "web_change_end", "web_cancel", "web_take_over",
        "op_members", "op_update_member", "op_cancel", "op_set_open", "op_set_resource", "op_stop_calculation"},
    "ssc_ax": {
        "ax_register_member", "ax_set_active", "ax_members",
        "ax_machines", "ax_reserve", "ax_change_end", "ax_cancel", "ax_take_over",
        "ax_my_reservations", "ax_reservation_events", "ax_begin_request", "ax_finish_request"},
    "ssc_tcad": {
        "tcad_machines", "tcad_reserve", "tcad_change_end", "tcad_cancel", "tcad_take_over",
        "tcad_stop_calculation", "tcad_sync"},
}
# Each function of schema ssc, its prefix, and every way a role other than a superuser holds it.
# A role that can log in counts only for a direct grant: ax-server's login is a member of ssc_ax, and that is no fault.
# Any other role counts as soon as it is a member of a grantee, because SET ROLE needs no inheritance.
EXECUTORS = """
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
# Functions made after the database was created (OID 16384 and up), outside schema ssc, that no extension owns.
OUTSIDE = """
    select f.oid::regprocedure::text from pg_proc f
     where f.pronamespace <> 'ssc'::regnamespace and f.oid >= 16384
       and not exists (select from pg_depend
                        where classid = 'pg_proc'::regclass and objid = f.oid and deptype = 'e')
"""


def wrong_executors(conn: psycopg.Connection) -> dict[str, list[str]]:
    return {function: roles for function, prefix, roles in conn.execute(EXECUTORS)
            if set(roles) != CALLERS.get(prefix)}


class ContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = stack()
        cls.ax = token("ssc_ax", cls.stack.jwt_secret)
        cls.web = token("ssc_web", cls.stack.jwt_secret)
        cls.tcad = token("ssc_tcad", cls.stack.jwt_secret)

    def setUp(self):
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            assert_test_database(conn.execute("select current_database()").fetchone()[0])
            conn.execute("truncate ssc.members restart identity cascade")

    def register(self, slack_id: str = "U0SYNTH01", email: str = MAIL):
        return rpc(self.stack, "ax_register_member", self.ax,
                   {"p_slack_user_id": slack_id, "p_email": email, "p_display_name": "synthetic", "p_actor": "test"})

    def login(self, email: str = MAIL, seed: str = "s1", ttl: str = "7 days", sub: str = "sub-1"):
        return rpc(self.stack, "web_login", self.web,
                   {"p_email": email, "p_google_sub": sub, "p_token_hash": digest(seed), "p_ttl": ttl})

    def session(self, seed: str = "s1", bearer: str | None = "web"):
        return rpc(self.stack, "web_session", self.web if bearer == "web" else bearer, {"p_token_hash": digest(seed)})

    def make_operator(self, slack_id: str):
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            conn.execute("update ssc.members set role = 'operator' where slack_user_id = %s", (slack_id,))

    def test_register_login_session(self):                                   # 01, 04
        self.assertEqual(self.register(), (200, "created"))
        self.assertEqual(self.login(), (200, "ok"))
        status, rows = self.session()
        self.assertEqual((status, len(rows), rows[0]["role"], rows[0]["email"]), (200, 1, "member", MAIL))

    def test_register_twice_is_unchanged(self):                              # 02
        self.register()
        self.assertEqual(self.register(), (200, "unchanged"))

    def test_email_is_normalised(self):                                      # 03
        self.assertEqual(self.register(email="  Synthetic.Case@Example.com "), (200, "created"))
        self.assertEqual(self.login(email=MAIL), (200, "ok"))

    def test_roles_cannot_call_each_others_functions(self):                  # 05, 06
        window = {"p_from": "2026-01-01T00:00:00Z", "p_to": "2026-01-02T00:00:00Z"}
        for fn, bearer, args in (
            ("ax_members", self.web, {}),
            ("ax_begin_request", self.web, {"p_id": "00000000-0000-0000-0000-000000000001", "p_channel": "mcp", "p_tool": "notion_search", "p_linux_account": "ssc01"}),
            ("ax_finish_request", self.web, {"p_id": "00000000-0000-0000-0000-000000000001", "p_outcome": "ok"}),
            ("op_members", self.ax, {"p_token_hash": digest("s1")}),
            ("tcad_machines", self.web, {"p_linux_account": "ssc01", **window}),
            ("tcad_machines", self.ax, {"p_linux_account": "ssc01", **window}),
            ("ax_members", self.tcad, {}),
            ("ax_begin_request", self.tcad, {"p_id": "00000000-0000-0000-0000-000000000001", "p_channel": "mcp", "p_tool": "notion_search", "p_linux_account": "ssc01"}),
            ("web_machines", self.tcad, {"p_token_hash": digest("s1"), **window}),
            ("op_members", self.tcad, {"p_token_hash": digest("s1")}),
        ):
            with self.subTest(fn=fn):
                status, body = rpc(self.stack, fn, bearer, args)
                self.assertEqual((status, body["code"]), (403, "42501"))

    def test_tables_are_not_readable(self):                                  # 07
        tables = (
            "members", "sessions", "member_events",
            "machines", "resources", "bundles", "reservations", "takeovers",
            "stop_requests", "reservation_events", "machine_samples",
            "request_limits", "tools", "requests",
        )
        for table in tables:
            for bearer in (self.web, self.ax, self.tcad):
                status, body = get(self.stack, f"/{table}", bearer)
                self.assertEqual(status, 403, f"{table} answered {body}")
                self.assertEqual(body["code"], "42501", table)

    def test_openapi_root_is_disabled(self):
        for bearer in (None, self.web, self.ax, self.tcad):
            status, _ = get(self.stack, "/", bearer)
            self.assertEqual(status, 404)

    def test_requests_without_a_valid_token_are_refused(self):               # 08, 09, 10, 11
        self.assertEqual(self.session(bearer=None)[0], 401)
        status, body = self.session(bearer=token("ssc_web", "x" * 48))
        self.assertEqual((status, body["code"]), (401, "PGRST301"))
        status, body = self.session(bearer=token("ssc_web", self.stack.jwt_secret, ttl=-60))
        self.assertEqual((status, body["code"]), (401, "PGRST303"))
        status, body = self.session(bearer=token("postgres", self.stack.jwt_secret))
        self.assertEqual((status, body["code"]), (403, "42501"))

    def test_expired_session_is_not_valid(self):                             # 12
        self.register()
        self.assertEqual(self.login(ttl="1 second"), (200, "ok"))
        time.sleep(1.6)
        self.assertEqual(self.session(), (200, []))

    def test_malformed_login_is_rejected(self):                              # 13
        self.register()
        status, body = rpc(self.stack, "web_login", self.web,
                           {"p_email": MAIL, "p_google_sub": "sub-1", "p_token_hash": "\\x00", "p_ttl": "7 days"})
        self.assertEqual((status, body["code"]), (400, "22023"))
        status, body = self.login(ttl="31 days")
        self.assertEqual((status, body["code"]), (400, "22023"))

    def test_unknown_email_cannot_log_in(self):                              # 14
        self.assertEqual(self.login(email="nobody@example.com"), (200, "not_registered"))

    def test_operator_deactivates_a_member(self):                            # 15, 16
        self.register("U0SYNTH01", MAIL)
        self.register("U0SYNTH02", "second@example.com")
        self.make_operator("U0SYNTH01")
        self.assertEqual(self.login(MAIL, seed="op", sub="sub-op"), (200, "ok"))
        self.assertEqual(self.login("second@example.com", seed="m2", sub="sub-m2"), (200, "ok"))
        status, rows = rpc(self.stack, "op_members", self.web, {"p_token_hash": digest("op")})
        ids = {row["slack_user_id"]: row["member_id"] for row in rows}
        self.assertEqual((status, set(ids)), (200, {"U0SYNTH01", "U0SYNTH02"}))

        def update(member_id: int, role: str, active: bool):
            return rpc(self.stack, "op_update_member", self.web,
                       {"p_token_hash": digest("op"), "p_member_id": member_id, "p_role": role,
                        "p_linux_account": "", "p_active": active})

        self.assertEqual(len(self.session(seed="m2")[1]), 1)
        self.assertEqual(update(ids["U0SYNTH02"], "member", False), (200, "updated"))
        self.assertEqual(self.session(seed="m2"), (200, []))
        self.assertEqual(update(ids["U0SYNTH01"], "operator", False), (200, "last_operator"))

    def test_public_can_execute_no_function(self):                           # 17
        with psycopg.connect(self.stack.owner_url) as conn:
            open_to_all = conn.execute(
                "select oid::regprocedure::text from pg_proc where pronamespace = 'ssc'::regnamespace"
                " and has_function_privilege('public', oid, 'execute')").fetchall()
        self.assertEqual(open_to_all, [])

    def test_a_new_function_starts_with_no_caller(self):                     # 18
        with psycopg.connect(self.stack.owner_url) as conn, conn.transaction(force_rollback=True):
            conn.execute("create function ssc.probe() returns int language sql as 'select 1'")
            executors = {function: roles for function, _, roles in conn.execute(EXECUTORS)}
        self.assertEqual(executors["ssc.probe()"], [])

    def test_each_function_is_executable_by_its_prefix_role_only(self):      # 19
        with psycopg.connect(self.stack.owner_url) as conn:
            self.assertEqual(wrong_executors(conn), {})

    def test_each_role_may_call_exactly_the_contract(self):
        callable_by = ("select array_agg(distinct proname::text) from pg_proc "
                       "where pronamespace = 'ssc'::regnamespace and has_function_privilege(%s, oid, 'execute')")
        with psycopg.connect(self.stack.owner_url) as conn:
            for role, functions in CONTRACT.items():
                with self.subTest(role=role):
                    self.assertEqual(set(conn.execute(callable_by, (role,)).fetchone()[0]), functions)

    def test_no_function_is_outside_the_schema(self):                        # 20
        with psycopg.connect(self.stack.owner_url) as conn:
            self.assertEqual(conn.execute(OUTSIDE).fetchall(), [])
