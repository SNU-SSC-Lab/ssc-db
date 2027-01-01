"""The contract as a caller sees it over PostgREST, and the function privileges behind it.

The numbers beside the tests are acceptance rows of SPEC-0001.
"""
import re
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

import psycopg

from ssc_db.contract import CLOSED_TO_THE_SITE, CONTRACT, EXECUTORS, OUTSIDE, wrong_executors
from ssc_db.migrate import ROOT
from ssc_db.rest import get, rpc, token
from stack import assert_test_database, digest, stack, wait_for_lock

MAIL = "synthetic.case@example.com"


class ContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = stack()
        cls.ax = token("ssc_ax", cls.stack.jwt_secret)
        cls.web = token("ssc_web", cls.stack.jwt_secret)
        cls.tcad = token("ssc_tcad", cls.stack.jwt_secret)
        cls.control = token("ssc_control", cls.stack.jwt_secret)

    def setUp(self):
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            assert_test_database(conn.execute("select current_database()").fetchone()[0])
            conn.execute("truncate ssc.members restart identity cascade")
            conn.execute("insert into ssc.members (slack_user_id, email, role, updated_by) "
                         "values ('U0SYNTH09', 'top@example.com', 'superadmin', 'test')")

    def register(self, slack_id: str = "U0SYNTH01", email: str = MAIL):
        return rpc(self.stack, "ax_register_member", self.ax,
                   {"p_slack_user_id": slack_id, "p_email": email, "p_display_name": "synthetic", "p_actor": "U0SYNTH09"})

    def login(self, email: str = MAIL, seed: str = "s1", ttl: str = "7 days", sub: str = "sub-1"):
        return rpc(self.stack, "web_login", self.web,
                   {"p_email": email, "p_google_sub": sub, "p_token_hash": digest(seed), "p_ttl": ttl})

    def session(self, seed: str = "s1", bearer: str | None = "web"):
        return rpc(self.stack, "web_session", self.web if bearer == "web" else bearer, {"p_token_hash": digest(seed)})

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
            ("ax_equipment_events", self.web, {"p_after": 0, "p_limit": 1}),
            ("web_equipment", self.ax, {"p_token_hash": digest("s1"), "p_from": "2026-01-01", "p_to": "2026-01-02"}),
            ("control_sync", self.web, {"p_payload": {"programs": []}}),
            ("control_sync", self.ax, {"p_payload": {"programs": []}}),
            ("control_sync", self.tcad, {"p_payload": {"programs": []}}),
            ("control_take", self.web, {}),
            ("control_take", self.ax, {}),
            ("control_take", self.tcad, {}),
            ("control_finish", self.web, {"p_id": 1, "p_ok": True, "p_message": None}),
            ("control_finish", self.ax, {"p_id": 1, "p_ok": True, "p_message": None}),
            ("control_finish", self.tcad, {"p_id": 1, "p_ok": True, "p_message": None}),
            ("control_apply_take", self.web, {}),
            ("control_apply_take", self.ax, {}),
            ("control_apply_take", self.tcad, {}),
            ("op_cockpit", self.ax, {"p_token_hash": digest("s1")}),
            ("op_cockpit", self.tcad, {"p_token_hash": digest("s1")}),
            ("op_cockpit", self.control, {"p_token_hash": digest("s1")}),
            ("op_control_request", self.ax, {"p_token_hash": digest("s1"), "p_machine": "pc", "p_program": "svc", "p_action": "restart", "p_reason": None}),
            ("op_control_request", self.tcad, {"p_token_hash": digest("s1"), "p_machine": "pc", "p_program": "svc", "p_action": "restart", "p_reason": None}),
            ("op_control_request", self.control, {"p_token_hash": digest("s1"), "p_machine": "pc", "p_program": "svc", "p_action": "restart", "p_reason": None}),
            ("op_apply_request", self.ax, {"p_token_hash": digest("s1"), "p_machine": "worker", "p_plan": "x", "p_assertion": {}}),
            ("op_apply_request", self.tcad, {"p_token_hash": digest("s1"), "p_machine": "worker", "p_plan": "x", "p_assertion": {}}),
            ("op_apply_request", self.control, {"p_token_hash": digest("s1"), "p_machine": "worker", "p_plan": "x", "p_assertion": {}}),
            ("ax_incidents", self.web, {"p_after": 0, "p_limit": 10}),
            ("ax_incidents", self.control, {"p_after": 0, "p_limit": 10}),
            ("ax_report_incident", self.web, {"p_subject": "x", "p_label": "x", "p_reason": None}),
            ("web_session", self.control, {"p_token_hash": digest("s1")}),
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
            "generations", "teams", "team_members", "sources", "records", "files", "record_files", "file_parts",
            "withdrawals", "record_events",
            "equipment_lockers", "equipment_items", "equipment_reservations", "equipment_events",
            "cockpit_machines", "incidents", "cockpit_requests", "cockpit_applies",
            "papers", "paper_files", "paper_uploads", "paper_upload_parts", "paper_comments", "site_pictures",
            "paper_events",
        )
        for table in tables:
            for bearer in (self.web, self.ax, self.tcad, self.control):
                status, body = get(self.stack, f"/{table}", bearer)
                self.assertEqual(status, 403, f"{table} answered {body}")
                self.assertEqual(body["code"], "42501", table)

    def test_openapi_root_is_disabled(self):
        for bearer in (None, self.web, self.ax, self.tcad, self.control):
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

    def test_a_superadmin_deactivates_a_member_but_not_the_last_superadmin(self):   # 15, 16
        self.register()
        self.assertEqual(self.login("top@example.com", seed="top", sub="sub-top"), (200, "ok"))
        self.assertEqual(self.login(), (200, "ok"))
        status, rows = rpc(self.stack, "op_members", self.web, {"p_token_hash": digest("top")})
        ids = {row["slack_user_id"]: row["member_id"] for row in rows}
        self.assertEqual((status, set(ids)), (200, {"U0SYNTH01", "U0SYNTH09"}))

        def deactivate(member_id: int, role: str):
            return rpc(self.stack, "op_update_member", self.web,
                       {"p_token_hash": digest("top"), "p_member_id": member_id, "p_role": role, "p_linux_account": "",
                        "p_active": False, "p_division": "", "p_generation": None})

        self.assertEqual(len(self.session()[1]), 1)
        self.assertEqual(deactivate(ids["U0SYNTH01"], "member"), (200, "updated"))
        self.assertEqual(self.session(), (200, []))
        self.assertEqual(deactivate(ids["U0SYNTH09"], "superadmin"), (200, "last_operator"))

    def test_public_can_execute_no_function(self):                           # 17
        with psycopg.connect(self.stack.owner_url) as conn:
            open_to_all = conn.execute(
                "select oid::regprocedure::text from pg_proc where pronamespace = 'ssc'::regnamespace"
                " and has_function_privilege('public', oid, 'execute')").fetchall()
        self.assertEqual(open_to_all, [])

    def test_every_function_with_a_caller_fixes_its_schema_and_its_time_zone(self):
        with psycopg.connect(self.stack.owner_url) as conn:
            settings = {tuple(row[0] or ()) for row in conn.execute(
                "select proconfig from pg_proc where pronamespace = 'ssc'::regnamespace and prosecdef")}
        self.assertEqual(settings, {("search_path=ssc, pg_temp", "TimeZone=UTC")})

    def test_a_login_and_a_deactivation_do_not_block_each_other(self):
        self.register("U0SYNTH01", MAIL)
        self.assertEqual(self.login(MAIL, sub="sub"), (200, "ok"))
        url = self.stack.owner_url
        with psycopg.connect(url) as leaving, psycopg.connect(url) as entering, ThreadPoolExecutor(1) as pool:
            leaving.execute("update ssc.sessions set expires_at = created_at + interval '1 microsecond'")
            leaving.commit()
            leaving.execute("select from ssc.members for update")          # as ax_set_active does first
            answer = pool.submit(lambda: entering.execute(
                "select ssc.web_login(%s, 'sub', %s, interval '1 day')", (MAIL, bytes(32))).fetchone()[0])
            wait_for_lock(leaving)
            leaving.execute("select ssc.ax_set_active('U0SYNTH01', false, 'U0SYNTH09')")
            leaving.commit()
            self.assertEqual(answer.result(30), "inactive")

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
                    closed = CLOSED_TO_THE_SITE if role == "ssc_web" else set()
                    self.assertEqual(set(conn.execute(callable_by, (role,)).fetchone()[0]), functions | closed)

    def test_no_function_is_outside_the_schema(self):                        # 20
        with psycopg.connect(self.stack.owner_url) as conn:
            self.assertEqual(conn.execute(OUTSIDE).fetchall(), [])


class SiteProxyTest(unittest.TestCase):
    def test_the_site_reaches_exactly_the_functions_of_its_role(self):
        proxy = (ROOT / "deploy" / "nginx-ssc-db.conf").read_text(encoding="utf-8")
        (names,) = re.findall(r"location ~ \^/rpc/\((.+)\)\$", proxy)
        parts = re.findall(r"location = /rpc/(\w+) \{", proxy)
        self.assertEqual(sorted(names.split("|") + parts), sorted(CONTRACT["ssc_web"]))
