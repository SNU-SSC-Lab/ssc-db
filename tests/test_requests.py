"""The log of requests and the daily limits (SPEC-0003)."""
import statistics
import uuid

import psycopg

from ssc_db.migrate import migrate
from stack import DatabaseTest, measure_db_call_ms, overlap, p95_ms, race, scratch_database, without_locks

TOOLS = ("notion_search", "record_read", "records_search", "slack_search")
SEOUL_MIDNIGHT = "date_trunc('day', now(), 'Asia/Seoul')"
# As many finished requests of member 1 as the first parameter says, all begun at the moment in braces.
FILL = ("insert into ssc.requests (id, member_id, channel, tool, started_at, outcome) "
        "select gen_random_uuid(), 1, 'mcp', 'notion_search', {}, 'ok' from generate_series(1, %s)")
BEGIN = "select ssc.ax_begin_request(%s, 'mcp', 'notion_search', null, 'ssc01') ->> 'result'"


class RequestsTest(DatabaseTest):
    def setUp(self):
        super().setUp()
        self.member(1)

    def begin(self, tool: str = "notion_search", *, request: str | None = None, account: str = "ssc01") -> dict:
        return self.call("ax_begin_request", p_id=request or str(uuid.uuid4()), p_channel="mcp", p_tool=tool,
                         p_linux_account=account)

    def fill(self, count: int, started_at: str = "now()") -> None:
        self.owner.execute(FILL.format(started_at), (count,))

    def set_tool(self, change: str, back: str) -> None:
        self.owner.execute(change)
        self.addCleanup(self.owner.execute, back)

    def test_the_tools_share_100_requests_a_day(self):                                # 01
        self.member(2)
        for used in range(1, 101):
            answer = self.begin(TOOLS[used % len(TOOLS)])
            self.assertEqual((answer["result"], answer["limit_group"], answer["used"], answer["limit"]),
                             ("ok", "mcp", used, 100))
        answer = self.begin()
        self.assertEqual((answer["result"], answer["used"], answer["limit"]), ("rate_limited", 100, 100))
        self.assertEqual(answer["resets_at"], self.one(f"select to_jsonb({SEOUL_MIDNIGHT} + interval '24 hours')"))
        answer = self.call("ax_begin_request", p_id=uuid.uuid4(), p_channel="slack", p_tool="slack_search",
                           p_slack_user_id="U0M01")
        self.assertEqual(answer["result"], "rate_limited", "the place does not matter")
        self.assertEqual(self.begin(account="ssc02")["used"], 1)
        self.assertEqual(self.one("select array_agg(name order by name) from ssc.tools"), list(TOOLS))

    def test_an_owner_is_counted_but_not_stopped(self):                                # 01
        self.owner.execute("update ssc.members set role = 'owner' where id = 1")
        self.fill(100)
        answer = self.begin()
        self.assertEqual((answer["result"], answer["used"], answer["limit"]), ("ok", 101, 100))
        self.assertEqual(self.one("select count(*) from ssc.requests"), 101)

    def test_the_day_begins_at_midnight_in_seoul(self):                              # 02
        self.fill(100, f"{SEOUL_MIDNIGHT} - interval '1 second'")
        self.assertEqual(self.begin()["used"], 1)
        self.fill(99, SEOUL_MIDNIGHT)
        self.assertEqual(self.begin()["result"], "rate_limited")

    def test_a_limit_of_zero_turns_the_group_off(self):                              # 03
        self.set_tool("update ssc.request_limits set daily_limit = 0 where name = 'mcp'",
                      "update ssc.request_limits set daily_limit = 100 where name = 'mcp'")
        self.assertEqual(self.begin()["result"], "rate_limited")
        self.member(2, role="superadmin")
        self.assertEqual(self.begin(account="ssc02")["result"], "rate_limited", "off is off for everybody")
        self.assertEqual(self.one("select count(*) from ssc.requests"), 0)

    def test_a_repeat_is_told_even_after_the_last_request_of_the_day(self):          # 04
        self.member(2)
        self.fill(99)
        request = str(uuid.uuid4())
        self.assertEqual(self.begin(request=request)["used"], 100)
        self.assertEqual(self.begin(request=request), {"result": "repeat", "outcome": "running", "finished_at": None})
        self.assertEqual(self.begin("slack_search", request=request)["result"], "id_taken")
        self.assertEqual(self.begin(request=request, account="ssc02")["result"], "id_taken")
        self.assertEqual(self.call("ax_begin_request", p_id=request, p_channel="slack", p_tool="notion_search",
                                   p_slack_user_id="U0M01")["result"], "id_taken")

        done = self.call("ax_finish_request", p_id=request, p_outcome="ok")
        self.assertEqual((done["result"], done["outcome"]), ("ok", "ok"))
        for answer, result in ((self.call("ax_finish_request", p_id=request, p_outcome="error"), "unchanged"),
                               (self.begin(request=request), "repeat")):
            self.assertEqual(answer, {**done, "result": result})

    def test_who_may_ask_for_what(self):
        self.member(2, active=False)
        self.member(3, role="owner")
        self.set_tool("update ssc.tools set owner_only = true where name = 'slack_search'",
                      "update ssc.tools set owner_only = false where name = 'slack_search'")
        self.assertEqual(self.begin(account="ssc99")["result"], "not_found")
        self.assertEqual(self.begin(account="ssc02")["result"], "inactive")
        self.assertEqual(self.begin("no_such_tool")["result"], "unknown_tool")
        self.assertEqual(self.begin("slack_search")["result"], "forbidden")
        self.assertEqual(self.begin("slack_search", account="ssc03")["result"], "ok")

    def test_malformed_requests(self):
        good = {"p_id": str(uuid.uuid4()), "p_channel": "mcp", "p_tool": "notion_search", "p_linux_account": "ssc01"}
        for wrong in ({"p_id": None}, {"p_channel": "web"}, {"p_channel": None}, {"p_tool": ""}, {"p_tool": None},
                      {"p_linux_account": None}, {"p_slack_user_id": "U0M01"}):
            with self.subTest(wrong=wrong):
                self.assertEqual(self.call("ax_begin_request", **{**good, **wrong}), {"result": "bad_request"})
        self.assertEqual(self.call("ax_finish_request", p_id=uuid.uuid4(), p_outcome="running")["result"], "bad_request")
        self.assertEqual(self.call("ax_finish_request", p_id=uuid.uuid4(), p_outcome="ok")["result"], "not_found")

    def test_each_call_removes_up_to_100_requests_older_than_90_days(self):          # 06
        old = "select count(*) from ssc.requests where started_at < now() - interval '90 days'"
        self.fill(150, "now() - interval '91 days'")
        self.fill(5, "now() - interval '89 days'")
        self.begin()
        self.assertEqual(self.one(old), 50)
        self.begin()
        self.assertEqual(self.one(old), 0)
        self.assertEqual(self.one("select count(*) from ssc.requests"), 7)

    def test_one_of_20_requests_at_once_gets_the_last_place_of_the_day(self):        # 05
        for _ in range(3):
            self.owner.execute("truncate ssc.requests")
            self.fill(99)
            results = race(self.stack.owner_url, [(BEGIN, (uuid.uuid4(),)) for _ in range(20)])
            self.assertEqual(sorted(results), ["ok"] + ["rate_limited"] * 19)

    def test_without_the_lock_more_than_one_gets_it(self):                           # 05
        url = scratch_database(self.stack)
        migrate(url, log=lambda _line: None)
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("insert into ssc.members (slack_user_id, email, linux_account, updated_by) "
                         "values ('U0M01', 'm01@example.com', 'ssc01', 'test')")
            conn.execute(FILL.format("now()"), (99,))
            without_locks(conn, "ssc.ax_begin_request")
        self.assertEqual(overlap(url, [(BEGIN, (uuid.uuid4(),)) for _ in range(2)]), ["ok", "ok"])

    def test_p95_with_1000_requests_is_under_20_ms(self):                            # 08
        self.member(2)
        self.owner.execute("insert into ssc.requests (id, member_id, channel, tool, started_at, outcome) "
                           "select gen_random_uuid(), 1 + n % 2, 'mcp', 'notion_search', now() - n * interval '1 hour', 'ok' "
                           "from generate_series(25, 1024) n")
        self.owner.execute("analyze ssc.requests")
        begin_ms, finish_ms = [], []
        for _ in range(55):
            request = uuid.uuid4()
            begin_ms.append(measure_db_call_ms(
                self.owner, "ssc.ax_begin_request(%s, 'mcp', 'notion_search', null, 'ssc01')", (request,), expected_result="ok"))
            finish_ms.append(measure_db_call_ms(
                self.owner, "ssc.ax_finish_request(%s, 'ok')", (request,), expected_result="ok"))
        for name, times in (("begin", begin_ms[5:]), ("finish", finish_ms[5:])):   # the first five warm up the planner
            self.assertLessEqual(p95_ms(times), 20.0, f"{name}: median {statistics.median(times):.2f} ms")
