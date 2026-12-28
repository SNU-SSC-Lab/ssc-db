"""Contract, concurrency, KST-midnight, pruning, and performance tests for migration 0004 (SPEC-0003)."""
import concurrent.futures
import statistics
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone

import psycopg

from ssc_db.rest import rpc, token
from stack import assert_test_database, measure_db_call_ms, p95_ms, stack

KST = timezone(timedelta(hours=9))


class RequestsAndLimitsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = stack()
        cls.ax = token("ssc_ax", cls.stack.jwt_secret)
        cls.web = token("ssc_web", cls.stack.jwt_secret)
        cls.tcad = token("ssc_tcad", cls.stack.jwt_secret)

    def setUp(self):
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            assert_test_database(conn.execute("select current_database()").fetchone()[0])
            conn.execute("truncate ssc.requests, ssc.members restart identity cascade")
            conn.execute("update ssc.request_limits set daily_limit = 100 where name = 'mcp'")
            conn.execute("update ssc.request_limits set daily_limit = 10 where name = 'ask'")
            conn.execute("update ssc.tools set operator_only = false")

    def seed_member(
        self,
        slack_id: str,
        email: str,
        linux_account: str | None = None,
        *,
        role: str = "member",
        active: bool = True,
    ) -> int:
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            mid = conn.execute(
                "insert into ssc.members (slack_user_id, email, display_name, role, linux_account, active, updated_by) "
                "values (%s, %s, %s, %s::ssc.member_role, %s, %s, 'test') returning id",
                (slack_id, email, slack_id, role, linux_account, active),
            ).fetchone()[0]
        return mid

    def ax_call(self, sql_query: str, params: tuple) -> dict:
        with psycopg.connect(self.stack.owner_url, autocommit=False) as conn:
            conn.execute("set local role ssc_ax")
            out = conn.execute(sql_query, params).fetchone()[0]
            conn.commit()
            return out

    def begin(
        self,
        req_id: str | None,
        channel: str | None,
        tool: str | None,
        *,
        slack_user_id: str | None = None,
        linux_account: str | None = None,
    ) -> dict:
        return self.ax_call(
            "select ssc.ax_begin_request(%s::uuid, %s, %s, %s, %s)",
            (req_id, channel, tool, slack_user_id, linux_account),
        )

    def finish(self, req_id: str | None, outcome: str | None) -> dict:
        return self.ax_call(
            "select ssc.ax_finish_request(%s::uuid, %s)",
            (req_id, outcome),
        )

    def test_shared_mcp_pool_100_and_separate_ask_pool_10(self):
        self.seed_member("U0M01", "m01@example.com", "ssc01")
        mcp_tools = [
            "machine_status", "my_reservations", "reserve", "cancel_reservation",
            "notion_search", "github_repo", "slack_search",
        ]
        # 100 calls spread across all 7 MCP tools exhaust the shared 'mcp' group.
        for i in range(100):
            res = self.begin(str(uuid.uuid4()), "mcp", mcp_tools[i % len(mcp_tools)], linux_account="ssc01")
            self.assertEqual(res["result"], "ok")
            self.assertEqual(res["limit_group"], "mcp")
            self.assertEqual(res["used"], i + 1)
            self.assertEqual(res["limit"], 100)

        blocked = self.begin(str(uuid.uuid4()), "mcp", "machine_status", linux_account="ssc01")
        self.assertEqual(blocked["result"], "rate_limited")
        self.assertEqual(blocked["limit_group"], "mcp")
        self.assertEqual(blocked["used"], 100)
        self.assertEqual(blocked["limit"], 100)
        self.assertIn("resets_at", blocked)

        # Separate 'ask' pool (10/day) is completely independent for the same member.
        for i in range(10):
            res = self.begin(str(uuid.uuid4()), "slack", "ask_bot", slack_user_id="U0M01")
            self.assertEqual(res["result"], "ok")
            self.assertEqual(res["limit_group"], "ask")
            self.assertEqual(res["used"], i + 1)
            self.assertEqual(res["limit"], 10)

        ask_blocked = self.begin(str(uuid.uuid4()), "slack", "ask_bot", slack_user_id="U0M01")
        self.assertEqual(ask_blocked["result"], "rate_limited")
        self.assertEqual(ask_blocked["limit_group"], "ask")
        self.assertEqual(ask_blocked["used"], 10)

        # Another member has their own independent quota.
        self.seed_member("U0M02", "m02@example.com", "ssc02")
        other = self.begin(str(uuid.uuid4()), "mcp", "notion_search", linux_account="ssc02")
        self.assertEqual(other["result"], "ok")
        self.assertEqual(other["used"], 1)

    def test_zero_daily_limit_disables_limit_group_without_inserting(self):
        self.seed_member("U0M01", "m01@example.com", "ssc01")
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            conn.execute("update ssc.request_limits set daily_limit = 0 where name = 'mcp'")

        res = self.begin(str(uuid.uuid4()), "mcp", "notion_search", linux_account="ssc01")
        self.assertEqual(res["result"], "rate_limited")
        self.assertEqual(res["used"], 0)
        self.assertEqual(res["limit"], 0)
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            self.assertEqual(conn.execute("select count(*) from ssc.requests").fetchone()[0], 0)

    def test_kst_midnight_boundary_resets_daily_quota(self):
        mid = self.seed_member("U0KST01", "kst@example.com", "ssc01")
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            today_kst_start = conn.execute(
                "select date_trunc('day', now() at time zone 'Asia/Seoul') at time zone 'Asia/Seoul'"
            ).fetchone()[0]
            yesterday_235959_kst = today_kst_start - timedelta(seconds=1)
            # 100 requests 1 second before today's KST midnight must NOT count toward today.
            with conn.cursor() as cur:
                cur.executemany(
                    "insert into ssc.requests (id, member_id, channel, tool, started_at, outcome) "
                    "values (%s, %s, 'mcp', 'notion_search', %s, 'ok')",
                    [(str(uuid.uuid4()), mid, yesterday_235959_kst) for _ in range(100)],
                )

        res = self.begin(str(uuid.uuid4()), "mcp", "notion_search", linux_account="ssc01")
        self.assertEqual(res["result"], "ok")
        self.assertEqual(res["used"], 1)
        resets_at = datetime.fromisoformat(res["resets_at"]).astimezone(KST)
        self.assertEqual((resets_at.hour, resets_at.minute, resets_at.second), (0, 0, 0))

        # Fill remaining 99 slots right at today's KST midnight -> next call is rate_limited.
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    "insert into ssc.requests (id, member_id, channel, tool, started_at, outcome) "
                    "values (%s, %s, 'mcp', 'reserve', %s, 'ok')",
                    [(str(uuid.uuid4()), mid, today_kst_start) for _ in range(99)],
                )
        blocked = self.begin(str(uuid.uuid4()), "mcp", "slack_search", linux_account="ssc01")
        self.assertEqual(blocked["result"], "rate_limited")
        self.assertEqual(blocked["used"], 100)

    def test_idempotency_running_and_finished_repeat_even_at_quota_and_id_taken(self):
        mid = self.seed_member("U0ID01", "id1@example.com", "ssc01")
        self.seed_member("U0ID02", "id2@example.com", "ssc02")
        # Pre-fill 99 slots so our call takes slot 100/100.
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    "insert into ssc.requests (id, member_id, channel, tool, outcome) "
                    "values (%s, %s, 'mcp', 'notion_search', 'ok')",
                    [(str(uuid.uuid4()), mid) for _ in range(99)],
                )

        req_id = str(uuid.uuid4())
        first = self.begin(req_id, "mcp", "notion_search", linux_account="ssc01")
        self.assertEqual(first["result"], "ok")
        self.assertEqual(first["used"], 100)

        # Retrying while still running AND at 100/100 quota returns repeat (never rate_limited).
        rep_running = self.begin(req_id, "mcp", "notion_search", linux_account="ssc01")
        self.assertEqual(rep_running["result"], "repeat")
        self.assertEqual(rep_running["outcome"], "running")
        self.assertIsNone(rep_running["finished_at"])

        # Same UUID with different tool, different channel, or different member -> id_taken.
        self.assertEqual(
            self.begin(req_id, "mcp", "github_repo", linux_account="ssc01")["result"],
            "id_taken",
        )
        self.assertEqual(
            self.begin(req_id, "slack", "notion_search", slack_user_id="U0ID01")["result"],
            "id_taken",
        )
        self.assertEqual(
            self.begin(req_id, "mcp", "notion_search", linux_account="ssc02")["result"],
            "id_taken",
        )

        # Finish once -> ok; finish again with different outcome -> unchanged (terminal outcome preserved).
        fin1 = self.finish(req_id, "ok")
        self.assertEqual(fin1["result"], "ok")
        self.assertEqual(fin1["outcome"], "ok")
        self.assertIsNotNone(fin1["finished_at"])

        fin2 = self.finish(req_id, "error")
        self.assertEqual(fin2["result"], "unchanged")
        self.assertEqual(fin2["outcome"], "ok")
        self.assertEqual(fin2["finished_at"], fin1["finished_at"])

        # Retrying begin after finish returns repeat with finished outcome and timestamp.
        rep_done = self.begin(req_id, "mcp", "notion_search", linux_account="ssc01")
        self.assertEqual(rep_done["result"], "repeat")
        self.assertEqual(rep_done["outcome"], "ok")
        self.assertEqual(rep_done["finished_at"], fin1["finished_at"])

    def test_validation_member_status_and_operator_only(self):
        self.seed_member("U0ACT01", "act@example.com", "ssc01", role="member", active=True)
        self.seed_member("U0INACT", "inact@example.com", "ssc02", role="member", active=False)
        self.seed_member("U0OP01", "op@example.com", "ssc03", role="operator", active=True)

        # bad_request cases
        self.assertEqual(self.begin(None, "mcp", "notion_search", linux_account="ssc01")["result"], "bad_request")
        self.assertEqual(self.begin(str(uuid.uuid4()), "web", "notion_search", linux_account="ssc01")["result"], "bad_request")
        self.assertEqual(self.begin(str(uuid.uuid4()), "mcp", "", linux_account="ssc01")["result"], "bad_request")
        self.assertEqual(self.begin(str(uuid.uuid4()), "mcp", "notion_search")["result"], "bad_request")
        self.assertEqual(
            self.begin(str(uuid.uuid4()), "mcp", "notion_search", slack_user_id="U0ACT01", linux_account="ssc01")["result"],
            "bad_request",
        )
        self.assertEqual(self.finish(str(uuid.uuid4()), "running")["result"], "bad_request")
        self.assertEqual(self.finish(str(uuid.uuid4()), "ok")["result"], "not_found")

        # not_found, inactive, unknown_tool
        self.assertEqual(self.begin(str(uuid.uuid4()), "mcp", "notion_search", linux_account="ssc99")["result"], "not_found")
        self.assertEqual(self.begin(str(uuid.uuid4()), "slack", "ask_bot", slack_user_id="U0NOPE")["result"], "not_found")
        self.assertEqual(self.begin(str(uuid.uuid4()), "mcp", "notion_search", linux_account="ssc02")["result"], "inactive")
        self.assertEqual(self.begin(str(uuid.uuid4()), "mcp", "nonexistent_tool", linux_account="ssc01")["result"], "unknown_tool")

        # operator_only check
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            conn.execute("update ssc.tools set operator_only = true where name = 'github_repo'")
        self.assertEqual(self.begin(str(uuid.uuid4()), "mcp", "github_repo", linux_account="ssc01")["result"], "forbidden")
        self.assertEqual(self.begin(str(uuid.uuid4()), "mcp", "github_repo", linux_account="ssc03")["result"], "ok")

        # Live deactivation check (no cache): deactivating U0ACT01 immediately blocks next request.
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            conn.execute("update ssc.members set active = false where slack_user_id = 'U0ACT01'")
        self.assertEqual(self.begin(str(uuid.uuid4()), "mcp", "notion_search", linux_account="ssc01")["result"], "inactive")

    def test_opportunistic_90_day_pruning_deletes_at_most_100_per_call(self):
        mid = self.seed_member("U0PRN01", "prn@example.com", "ssc01")
        now = datetime.now(timezone.utc)
        old_ts = now - timedelta(days=91)
        keep_ts = now - timedelta(days=89)
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    "insert into ssc.requests (id, member_id, channel, tool, started_at, outcome) "
                    "values (%s, %s, 'mcp', 'notion_search', %s, 'ok')",
                    [(str(uuid.uuid4()), mid, old_ts - timedelta(seconds=i)) for i in range(150)],
                )
                cur.executemany(
                    "insert into ssc.requests (id, member_id, channel, tool, started_at, outcome) "
                    "values (%s, %s, 'mcp', 'notion_search', %s, 'ok')",
                    [(str(uuid.uuid4()), mid, keep_ts) for _ in range(5)],
                )

        self.assertEqual(self.begin(str(uuid.uuid4()), "mcp", "notion_search", linux_account="ssc01")["result"], "ok")
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            old_left = conn.execute("select count(*) from ssc.requests where started_at < now() - interval '90 days'").fetchone()[0]
            kept = conn.execute("select count(*) from ssc.requests where started_at >= now() - interval '90 days'").fetchone()[0]
        self.assertEqual(old_left, 50)
        self.assertEqual(kept, 6)  # 5 aged 89d + 1 new

        self.assertEqual(self.begin(str(uuid.uuid4()), "mcp", "notion_search", linux_account="ssc01")["result"], "ok")
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            old_left = conn.execute("select count(*) from ssc.requests where started_at < now() - interval '90 days'").fetchone()[0]
            kept = conn.execute("select count(*) from ssc.requests where started_at >= now() - interval '90 days'").fetchone()[0]
        self.assertEqual(old_left, 0)
        self.assertEqual(kept, 7)

    def test_concurrent_20_connections_at_99_allow_only_1(self):
        mid = self.seed_member("U0CON01", "con@example.com", "ssc01")

        for round_idx in range(3):
            with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
                conn.execute("truncate ssc.requests")
                with conn.cursor() as cur:
                    cur.executemany(
                        "insert into ssc.requests (id, member_id, channel, tool, outcome) "
                        "values (%s, %s, 'mcp', 'notion_search', 'ok')",
                        [(str(uuid.uuid4()), mid) for _ in range(99)],
                    )

            barrier = threading.Barrier(20)

            def worker(_i: int) -> str:
                with psycopg.connect(self.stack.owner_url, autocommit=False) as conn:
                    conn.execute("set local role ssc_ax")
                    barrier.wait(timeout=10)
                    res = conn.execute(
                        "select ssc.ax_begin_request(%s::uuid, 'mcp', 'notion_search', null, 'ssc01')",
                        (str(uuid.uuid4()),),
                    ).fetchone()[0]
                    conn.commit()
                    return res["result"]

            with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
                results = list(pool.map(worker, range(20)))

            self.assertEqual(results.count("ok"), 1, f"round {round_idx}: {results}")
            self.assertEqual(results.count("rate_limited"), 19, f"round {round_idx}: {results}")

    def test_removing_member_lock_allows_quota_overrun_control(self):
        mid = self.seed_member("U0NOLK1", "nolk@example.com", "ssc01")
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            src = conn.execute(
                "select pg_get_functiondef('ssc.ax_begin_request(uuid, text, text, text, text)'::regprocedure)"
            ).fetchone()[0]
        self.assertIn("for update", src.lower())
        unlocked = src.replace("ssc.ax_begin_request(", "ssc.ax_begin_request_unlocked_test(", 1)
        unlocked = unlocked.replace("for update;", ";").replace("FOR UPDATE;", ";")

        try:
            with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
                conn.execute(unlocked)
                conn.execute(
                    "grant execute on function ssc.ax_begin_request_unlocked_test(uuid, text, text, text, text) to ssc_ax"
                )
            max_ok = 0
            for _ in range(3):
                with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
                    conn.execute("truncate ssc.requests")
                    with conn.cursor() as cur:
                        cur.executemany(
                            "insert into ssc.requests (id, member_id, channel, tool, outcome) "
                            "values (%s, %s, 'mcp', 'notion_search', 'ok')",
                            [(str(uuid.uuid4()), mid) for _ in range(99)],
                        )
                barrier = threading.Barrier(20)

                def worker(_i: int) -> str:
                    with psycopg.connect(self.stack.owner_url, autocommit=False) as conn:
                        conn.execute("set local role ssc_ax")
                        barrier.wait(timeout=10)
                        res = conn.execute(
                            "select ssc.ax_begin_request_unlocked_test(%s::uuid, 'mcp', 'notion_search', null, 'ssc01')",
                            (str(uuid.uuid4()),),
                        ).fetchone()[0]
                        conn.commit()
                        return res["result"]

                with concurrent.futures.ThreadPoolExecutor(max_workers=20) as pool:
                    results = list(pool.map(worker, range(20)))
                max_ok = max(max_ok, results.count("ok"))
            self.assertGreater(max_ok, 1, "expected unlocked copy to overshoot quota under 20 concurrent callers")
        finally:
            with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
                conn.execute("drop function if exists ssc.ax_begin_request_unlocked_test(uuid, text, text, text, text)")

    def test_postgrest_web_and_tcad_roles_cannot_call_request_functions(self):
        payload_begin = {
            "p_id": str(uuid.uuid4()),
            "p_channel": "mcp",
            "p_tool": "notion_search",
            "p_linux_account": "ssc01",
        }
        payload_finish = {"p_id": str(uuid.uuid4()), "p_outcome": "ok"}
        for bearer in (self.web, self.tcad):
            st, body = rpc(self.stack, "ax_begin_request", bearer, payload_begin)
            self.assertEqual((st, body["code"]), (403, "42501"))
            st, body = rpc(self.stack, "ax_finish_request", bearer, payload_finish)
            self.assertEqual((st, body["code"]), (403, "42501"))

    def test_begin_and_finish_p95_under_20ms_with_1000_history_rows(self):
        mid1 = self.seed_member("U0PERF1", "perf1@example.com", "ssc01")
        mid2 = self.seed_member("U0PERF2", "perf2@example.com", "ssc02")
        now = datetime.now(timezone.utc)
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    "insert into ssc.requests (id, member_id, channel, tool, started_at, finished_at, outcome) "
                    "values (%s, %s, 'mcp', 'notion_search', %s, %s, 'ok')",
                    [
                        (
                            str(uuid.uuid4()),
                            mid2,
                            now - timedelta(days=(i % 80) + 1),
                            now - timedelta(days=(i % 80) + 1) + timedelta(seconds=1),
                        )
                        for i in range(1000)
                    ],
                )
            conn.execute("analyze ssc.requests")

        # Warm up planner (5 calls) then measure 50 calls' server-side Execution Time inside PostgreSQL
        # via EXPLAIN (ANALYZE, FORMAT JSON), excluding client/Docker TCP round-trip latency.
        begin_ms: list[float] = []
        finish_ms: list[float] = []
        with psycopg.connect(self.stack.owner_url, autocommit=False) as conn:
            for i in range(55):
                rid = str(uuid.uuid4())
                conn.execute("set local role ssc_ax")
                b_ms = measure_db_call_ms(
                    conn,
                    "ssc.ax_begin_request(%s::uuid, 'mcp', 'notion_search', null, 'ssc01')",
                    (rid,),
                    expected_result="ok",
                )
                conn.commit()

                conn.execute("set local role ssc_ax")
                f_ms = measure_db_call_ms(
                    conn,
                    "ssc.ax_finish_request(%s::uuid, 'ok')",
                    (rid,),
                    expected_result="ok",
                )
                conn.commit()
                if i >= 5:
                    begin_ms.append(b_ms)
                    finish_ms.append(f_ms)

            # Verify the EXPLAIN ANALYZE calls actually persisted and completed all 55 rows.
            done_rows = conn.execute(
                "select count(*) from ssc.requests "
                "where member_id = %s and outcome = 'ok' and finished_at is not null",
                (mid1,),
            ).fetchone()[0]
            conn.commit()
        self.assertEqual(done_rows, 55)

        p95_begin = p95_ms(begin_ms)
        p95_finish = p95_ms(finish_ms)
        self.assertLessEqual(
            p95_begin, 20.0,
            f"ax_begin_request DB p95={p95_begin:.2f}ms > 20ms (median={statistics.median(begin_ms):.2f}ms, max={max(begin_ms):.2f}ms)",
        )
        self.assertLessEqual(
            p95_finish, 20.0,
            f"ax_finish_request DB p95={p95_finish:.2f}ms > 20ms (median={statistics.median(finish_ms):.2f}ms, max={max(finish_ms):.2f}ms)",
        )

        # Control 1: expected_result mismatch must fail loudly rather than measuring a rejected/no-op call.
        with psycopg.connect(self.stack.owner_url, autocommit=False) as conn:
            conn.execute("set local role ssc_ax")
            with self.assertRaises(psycopg.errors.DivisionByZero):
                measure_db_call_ms(
                    conn,
                    "ssc.ax_begin_request(%s::uuid, 'mcp', 'notion_search', null, 'ssc01')",
                    (str(uuid.uuid4()),),
                    expected_result="rate_limited",
                )
            conn.rollback()

        # Control 2: a genuinely slow copy (25 ms sleep inside the DB function) must exceed the 20 ms gate.
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            src = conn.execute(
                "select pg_get_functiondef('ssc.ax_begin_request(uuid, text, text, text, text)'::regprocedure)"
            ).fetchone()[0]
        self.assertIn("\nbegin\n", src)
        slow_src = src.replace("ssc.ax_begin_request(", "ssc.ax_begin_request_slow_test(", 1).replace(
            "\nbegin\n", "\nbegin\n  perform pg_catalog.pg_sleep(0.025);\n", 1
        )
        self.assertIn("pg_sleep(0.025)", slow_src)
        try:
            with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
                conn.execute(slow_src)
                conn.execute(
                    "grant execute on function ssc.ax_begin_request_slow_test(uuid, text, text, text, text) to ssc_ax"
                )
            slow_ms: list[float] = []
            with psycopg.connect(self.stack.owner_url, autocommit=False) as conn:
                for _ in range(5):
                    conn.execute("set local role ssc_ax")
                    slow_ms.append(
                        measure_db_call_ms(
                            conn,
                            "ssc.ax_begin_request_slow_test(%s::uuid, 'mcp', 'notion_search', null, 'ssc01')",
                            (str(uuid.uuid4()),),
                            expected_result="ok",
                        )
                    )
                    conn.commit()
            self.assertGreater(
                p95_ms(slow_ms), 20.0,
                f"expected slowed copy to fail > 20ms gate, got p95={p95_ms(slow_ms):.2f}ms",
            )
        finally:
            with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
                conn.execute("drop function if exists ssc.ax_begin_request_slow_test(uuid, text, text, text, text)")


if __name__ == "__main__":
    unittest.main()
