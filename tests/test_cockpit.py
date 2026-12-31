"""Cockpit machine status, fault aggregation, silence detection, and notification feed (SPEC-0006)."""
import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

import psycopg
from psycopg import conninfo, sql
from psycopg.types.json import Jsonb

from ssc_db.contract import CONTROL_ACTIONS, CONTROL_APPLY_STATES, CONTROL_REQUEST_STATES, PROGRAM_STATUSES
from ssc_db.rest import rpc, token
from stack import assert_test_database, digest, race, stack, wait_for_lock

# What a browser gives for a passkey. The values are made up: the database never judges them.
ASSERTION = {"credential_id": "Y3JlZGVudGlhbA", "client_data": "eyJ0eXBlIjoid2ViYXV0aG4uZ2V0In0",
             "authenticator_data": "YXV0aGVudGljYXRvcl9kYXRh", "signature": "c2lnbmF0dXJl-_"}


def run_of(number: int, state: str, step: str = "install", message: str | None = None, minute: int = 4) -> dict:
    """What a machine says about its apply of the plan of this number."""
    return {"id": f"{number:032x}", "state": state, "step": step, "message": message, "at": f"2026-12-30T03:{minute:02}:00Z"}


class CockpitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = stack()
        cls.web = token("ssc_web", cls.stack.jwt_secret, ttl=3600)
        cls.ax = token("ssc_ax", cls.stack.jwt_secret, ttl=3600)
        cls.roles = ("ssc_control_db", "ssc_control_pc", "ssc_control_laptop", "ssc_control_worker", "ssc_control_stranger")
        with psycopg.connect(cls.stack.owner_url, autocommit=True) as conn:
            assert_test_database(conn.execute("select current_database()").fetchone()[0])
            for role in cls.roles:
                conn.execute(f"drop role if exists {role}")
                conn.execute(f"create role {role} login password 'test-pw' in role ssc_control")

    @classmethod
    def tearDownClass(cls):
        with psycopg.connect(cls.stack.owner_url, autocommit=True) as conn:
            for role in cls.roles:
                conn.execute(f"drop role if exists {role}")

    def setUp(self):
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            assert_test_database(conn.execute("select current_database()").fetchone()[0])
            conn.execute("truncate ssc.cockpit_requests, ssc.incidents, ssc.members restart identity cascade")
            conn.execute("alter sequence ssc.incident_revision_seq restart with 1")
            conn.execute("update ssc.cockpit_machines set seen_at = null, commits = '{}'::jsonb, programs = '[]'::jsonb, "
                         "config = null")

    def member(self, number: int, role: str = "member", active: bool = True) -> str:
        seed = f"cockpit-s-{number}"
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            mid = conn.execute(
                "insert into ssc.members (slack_user_id, email, display_name, role, active, updated_by) "
                "values (%s, %s, %s, %s, %s, 'test') returning id",
                (f"U0CP{number:04d}", f"cp{number}@example.com", f"Member {number}", role, active),
            ).fetchone()[0]
            conn.execute(
                "insert into ssc.sessions (token_hash, member_id, expires_at) values (%s, %s, now() + interval '1 day')",
                (bytes.fromhex(digest(seed)[2:]), mid),
            )
        return seed

    def _as_control(self, role: str, statement: str, params: tuple = ()):
        # Rocky runs as postgres over a peer-only Unix socket. SET ROLE would
        # leave session_user unchanged. The TCP suite still uses real logins.
        url = self.stack.owner_url
        host = conninfo.conninfo_to_dict(url).get("host")
        local = not host or host.startswith("/")
        if not local:
            url = conninfo.make_conninfo(url, user=role, password="test-pw")
        with psycopg.connect(url, autocommit=True) as conn:
            if local:
                conn.execute(sql.SQL("set session authorization {}").format(sql.Identifier(role)))
            self.assertEqual(conn.execute("select session_user, current_user").fetchone(), (role, role))
            return conn.execute(statement, params).fetchone()[0]

    def sync_as(self, role: str, payload: dict):
        return self._as_control(role, "select ssc.control_sync(%s)", (Jsonb(payload),))

    def take_as(self, role: str):
        return self._as_control(role, "select ssc.control_take()")

    def finish_as(self, role: str, req_id, ok, message=None):
        return self._as_control(role, "select ssc.control_finish(%s, %s, %s)", (req_id, ok, message))

    def cockpit(self, seed: str):
        return rpc(self.stack, "op_cockpit", self.web, {"p_token_hash": digest(seed)})

    def control_request(self, seed: str, machine: str, program: str, action: str, reason=None):
        body = {
            "p_token_hash": digest(seed),
            "p_machine": machine,
            "p_program": program,
            "p_action": action,
        }
        if reason is not None:
            body["p_reason"] = reason
        return rpc(self.stack, "op_control_request", self.web, body)

    def ax_incidents(self, after: int = 0, limit: int = 100):
        return rpc(self.stack, "ax_incidents", self.ax, {"p_after": after, "p_limit": limit})

    def test_each_machine_login_updates_only_its_own_row_and_unregistered_login_is_refused(self):  # 01
        top = self.member(1, role="superadmin")
        payload = {
            "commits": {"db": "0902345", "infra": "2b6d650abcd"},
            "programs": [
                {"name": "postgresql", "label": "데이터베이스", "kind": "service", "status": "ok",
                 "since": "2026-12-26T00:00:00Z"},
            ],
        }
        ans = self.sync_as("ssc_control_db", payload)
        self.assertEqual(ans["result"], "ok")
        self.assertIn("now", ans)

        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.sync_as("ssc_control_stranger", payload)

        status, body = self.cockpit(top)
        self.assertEqual((status, body["result"]), (200, "ok"))
        by_id = {m["id"]: m for m in body["machines"]}
        self.assertIsNotNone(by_id["db"]["seen_at"])
        self.assertEqual(by_id["db"]["commits"], {"db": "0902345", "infra": "2b6d650abcd"})
        self.assertEqual(len(by_id["db"]["programs"]), 1)
        self.assertIsNone(by_id["pc"]["seen_at"])
        self.assertEqual(by_id["pc"]["programs"], [])

    def test_control_sync_replaces_programs_and_resolves_removed_program_incidents(self):  # 02
        top = self.member(1, role="superadmin")
        self.sync_as("ssc_control_pc", {
            "programs": [
                {"name": "ssc-tcad-agent", "label": "TCAD 예약", "kind": "service", "status": "failed",
                 "since": "2026-12-29T10:00:00Z", "reason": "exit-code (1)"},
                {"name": "backup", "label": "백업", "kind": "timer", "status": "ok",
                 "last_ok_at": "2026-12-29T03:00:00+09:00", "next_at": "2026-12-30T03:00:00+09:00"},
            ],
        })
        _, view1 = self.cockpit(top)
        self.assertEqual(len(view1["open_incidents"]), 1)
        self.assertEqual(view1["open_incidents"][0]["subject"], "ssc-tcad-agent")

        self.sync_as("ssc_control_pc", {
            "programs": [
                {"name": "backup", "label": "백업", "kind": "timer", "status": "ok"},
            ],
        })
        _, view2 = self.cockpit(top)
        pc = next(m for m in view2["machines"] if m["id"] == "pc")
        self.assertEqual([p["name"] for p in pc["programs"]], ["backup"])
        self.assertEqual(view2["open_incidents"], [])
        self.assertEqual(len(view2["recent_resolved"]), 1)
        self.assertEqual(view2["recent_resolved"][0]["subject"], "ssc-tcad-agent")

    def test_unknown_preserves_an_open_fault_without_creating_or_revising_one(self):
        top = self.member(1, role="superadmin")

        def report(status):
            self.assertIn(status, PROGRAM_STATUSES)
            self.sync_as("ssc_control_pc", {"programs": [
                {"name": "backup", "label": "Backup", "kind": "timer", "status": status},
            ]})
            _, view = self.cockpit(top)
            pc = next(m for m in view["machines"] if m["id"] == "pc")
            self.assertEqual(pc["programs"][0]["status"], status)
            return view["open_incidents"]

        self.assertEqual(report("unknown"), [])
        fault, = report("failed")
        self.assertEqual(report("unknown"), [fault])
        self.assertEqual(report("unknown"), [fault])
        self.faults_age(11)
        self.assertEqual(report("ok"), [])

    def faults_age(self, minutes: float) -> None:
        """now() cannot be set, so the faults move back instead."""
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            conn.execute("update ssc.incidents set opened_at = opened_at - %(span)s, last_seen_at = last_seen_at - %(span)s",
                         {"span": timedelta(minutes=minutes)})

    def told(self, status: str, reason: str | None = None, *, name: str = "agent", **more) -> list[tuple]:
        """A minute passes and the PC reports a program. Returns what the bot does with the news: a post for a fault that it
        has not seen, which people hear, and otherwise an edit of that post, which they do not."""
        self.faults_age(1)
        self.sync_as("ssc_control_pc", {"programs": [
            {"name": name, "label": name, "kind": "service", "status": status, "reason": reason, **more}]})
        _, feed = self.ax_incidents(getattr(self, "heard", 0))
        posts, news = self.__dict__.setdefault("posts", set()), []
        for fault in feed["incidents"]:
            self.heard = fault["revision"]
            is_over = fault["resolved_at"] is not None
            what = "edit: over" if is_over else "edit" if fault["id"] in posts else "post"
            if what != "edit: over" or fault["id"] in posts:                            # a fault that came and went
                news.append((what, fault["reason"], fault["occurrences"]))
            posts.add(fault["id"])
        return news

    def test_a_cause_that_stays_makes_one_post_though_the_program_runs_in_between(self):
        """systemd starts the program again, and it works for five minutes before it hangs again."""
        news = []
        for minute in range(60):
            if minute % 5:
                news += self.told("ok")
            elif minute % 10:                                        # it runs again, and only the count of systemd shows it
                news += self.told("failed", "auto-restart")
            else:
                news += self.told("failed", "watchdog", since=f"2026-12-31T10:{minute:02}:00Z")
        self.assertEqual(news[0], ("post", "watchdog", 1))
        self.assertEqual({what for what, _, _ in news[1:]}, {"edit"})
        self.assertEqual(news[-1], ("edit", "auto-restart", 12))
        after = [self.told("ok") for _ in range(12)]
        self.assertEqual([news for news in after if news], [[("edit: over", "auto-restart", 12)]])
        self.assertEqual(self.told("failed", "watchdog", since="2026-12-31T12:00:00Z"), [("post", "watchdog", 1)])

    def test_a_fault_ends_when_it_was_last_seen(self):
        self.assertEqual(self.told("failed", "timeout"), [("post", "timeout", 1)])
        self.assertEqual([self.told("ok") for _ in range(9)], [[]] * 9)
        self.assertEqual(self.told("ok"), [("edit: over", "timeout", 1)])
        _, feed = self.ax_incidents(0)
        (fault,) = feed["incidents"]
        self.assertEqual(fault["resolved_at"], fault["last_seen_at"])
        self.assertGreater(datetime.now().astimezone() - datetime.fromisoformat(fault["last_seen_at"]), timedelta(minutes=9))

    def test_a_disk_that_gets_worse_is_heard_and_one_that_wobbles_is_not(self):
        since = "2026-12-31T10:00:00Z"
        for reason, news in (
            ("disk-full:81%:/usr/synopsys", [("post", "disk-full:81%:/usr/synopsys", 1)]),
            ("disk-full:82%:/usr/synopsys", []),
            ("disk-full:81%:/usr/synopsys", []),
            ("disk-full:95%:/data/db(2)", [("edit: over", "새 고장으로 이어짐: 81%:/usr/synopsys", 1),
                                           ("post", "disk-full:95%:/data/db(2)", 1)]),
            ("disk-full:89%:/data/db", []),                                       # better, and it goes up and down
            ("disk-full:91%:/usr/synopsys(2)", []),
            ("disk-full:100%:/data/db(2)", [("edit: over", "새 고장으로 이어짐: 95%:/data/db(2)", 1),
                                            ("post", "disk-full:100%:/data/db(2)", 1)]),
            ("disk-full:100%:/data/db(3)", [("edit: over", "새 고장으로 이어짐: 100%:/data/db(2)", 1),
                                            ("post", "disk-full:100%:/data/db(3)", 1)]),
        ):
            with self.subTest(reason=reason):
                self.assertEqual(self.told("failed", reason, name="disk", since=since), news)
        self.assertEqual(self.told("ok", name="disk"), [])
        self.assertEqual(self.told("failed", "disk-full:81%:/", name="disk", since="2026-12-31T11:00:00Z"),
                         [("edit", "disk-full:100%:/data/db(3)", 2)])

    def test_another_full_disk_is_another_fault_also_within_the_ten_minutes(self):
        self.told("failed", "disk-full:81%:/usr/synopsys", name="disk")
        self.told("ok", name="disk")
        self.assertEqual(self.told("failed", "disk-full:81%:/data/db", name="disk"), [
            ("edit: over", "새 고장으로 이어짐: 81%:/usr/synopsys", 1), ("post", "disk-full:81%:/data/db", 1)])

    def test_a_disk_with_a_long_name_does_not_stop_the_report(self):
        place = "/" + "x" * 130
        self.told("failed", f"disk-full:81%:{place}", name="disk")
        self.assertEqual([what for what, _, _ in self.told("failed", f"disk-full:91%:{place}", name="disk")], ["edit: over", "post"])

    def test_another_reason_of_the_same_fault_edits_its_post(self):
        self.assertEqual(self.told("failed", "exit-code:1", since="2026-12-31T10:00:00Z"), [("post", "exit-code:1", 1)])
        self.assertEqual(self.told("failed", "not-found"), [("edit", "not-found", 1)])
        self.assertEqual(self.told("failed", "not-found"), [])

    def test_invalid_payloads_raise_22023_and_store_nothing(self):
        bad_payloads = [
            {},
            {"programs": "not-an-array"},
            {"programs": [{"name": "BAD NAME", "label": "x", "kind": "service", "status": "ok"}]},
            {"programs": [{"name": "svc", "label": "   ", "kind": "service", "status": "ok"}]},
            {"programs": [{"name": "svc", "label": "x", "kind": "daemon", "status": "ok"}]},
            {"programs": [{"name": "svc", "label": "x", "kind": "service", "status": "broken"}]},
            {"programs": [{"name": "svc", "label": "x", "kind": "service", "status": "ok", "since": "2026-12-29 10:00:00"}]},
            {"programs": [{"name": "svc", "label": "x", "kind": "service", "status": "ok", "since": "2026-12-29T10:00:00+99:99"}]},
            {"programs": [
                {"name": "dup", "label": "A", "kind": "service", "status": "ok"},
                {"name": "dup", "label": "B", "kind": "service", "status": "ok"},
            ]},
            {"commits": {"db": "not-hex!"}, "programs": []},
            {"programs": [{"name": f"p{i}", "label": f"P{i}", "kind": "service", "status": "ok"} for i in range(101)]},
        ]
        valid = {"name": "backup", "label": "Backup", "kind": "timer", "status": "ok"}
        for missing in valid:
            bad_payloads.append({"programs": [{k: v for k, v in valid.items() if k != missing}]})
        for bad in bad_payloads:
            with self.subTest(bad=str(bad)[:80]):
                with self.assertRaises(psycopg.errors.InvalidParameterValue):
                    self.sync_as("ssc_control_db", bad)
        with psycopg.connect(self.stack.owner_url) as conn:
            self.assertIsNone(conn.execute("select seen_at from ssc.cockpit_machines where id = 'db'").fetchone()[0])

    def test_program_fault_is_one_row_and_counts_only_when_since_changes(self):  # 03
        # Initial failure with since -> opens 1 row, occurrences = 1
        self.sync_as("ssc_control_pc", {
            "programs": [{"name": "ssc-tcad-agent", "label": "TCAD 예약", "kind": "service", "status": "failed",
                          "since": "2026-12-29T10:00:00Z", "reason": "exit-code (1)"}],
        })
        _, feed1 = self.ax_incidents(0)
        self.assertEqual(len(feed1["incidents"]), 1)
        inc1 = feed1["incidents"][0]
        self.assertEqual((inc1["occurrences"], inc1["resolved_at"]), (1, None))

        # 1-minute poll with SAME since -> does NOT increment occurrences or revision
        self.sync_as("ssc_control_pc", {
            "programs": [{"name": "ssc-tcad-agent", "label": "TCAD 예약", "kind": "service", "status": "failed",
                          "since": "2026-12-29T10:00:00Z", "reason": "exit-code (1)"}],
        })
        _, feed_same = self.ax_incidents(inc1["revision"])
        self.assertEqual(feed_same["incidents"], [])

        # Missing since -> does NOT increment occurrences or revision either
        self.sync_as("ssc_control_pc", {
            "programs": [{"name": "ssc-tcad-agent", "label": "TCAD 예약", "kind": "service", "status": "failed",
                          "reason": "exit-code (1)"}],
        })
        _, feed_null_since = self.ax_incidents(inc1["revision"])
        self.assertEqual(feed_null_since["incidents"], [])

        # New since -> increments occurrences to 2 and advances revision, same row ID
        self.sync_as("ssc_control_pc", {
            "programs": [{"name": "ssc-tcad-agent", "label": "TCAD 예약", "kind": "service", "status": "failed",
                          "since": "2026-12-29T10:05:00Z", "reason": "oom-kill"}],
        })
        _, feed2 = self.ax_incidents(inc1["revision"])
        self.assertEqual(len(feed2["incidents"]), 1)
        inc2 = feed2["incidents"][0]
        self.assertEqual((inc2["id"], inc2["occurrences"], inc2["reason"]), (inc1["id"], 2, "oom-kill"))
        self.assertGreater(inc2["revision"], inc1["revision"])

        # failed -> stopped closes the incident
        self.sync_as("ssc_control_pc", {
            "programs": [{"name": "ssc-tcad-agent", "label": "TCAD 예약", "kind": "service", "status": "stopped"}],
        })
        _, feed3 = self.ax_incidents(inc2["revision"])
        self.assertEqual(len(feed3["incidents"]), 1)
        self.assertEqual(feed3["incidents"][0]["id"], inc1["id"])
        self.assertIsNotNone(feed3["incidents"][0]["resolved_at"])

        # Failing again later opens a NEW incident row with occurrences = 1
        self.sync_as("ssc_control_pc", {
            "programs": [{"name": "ssc-tcad-agent", "label": "TCAD 예약", "kind": "service", "status": "failed",
                          "since": "2026-12-29T11:00:00Z", "reason": "timeout"}],
        })
        _, feed4 = self.ax_incidents(feed3["incidents"][0]["revision"])
        self.assertEqual(len(feed4["incidents"]), 1)
        self.assertNotEqual(feed4["incidents"][0]["id"], inc1["id"])
        self.assertEqual(feed4["incidents"][0]["occurrences"], 1)

    def test_machine_silent_over_3_minutes_opens_on_read_and_resolves_on_sync(self):  # 04
        top = self.member(1, role="superadmin")
        # Never seen -> not silent
        _, view0 = self.cockpit(top)
        self.assertEqual(view0["open_incidents"], [])
        self.assertTrue(all(not m["silent"] and m["silent_seconds"] is None for m in view0["machines"]))

        self.sync_as("ssc_control_laptop", {"programs": []})
        # Seen 2 minutes ago -> still not silent
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            conn.execute("update ssc.cockpit_machines set seen_at = now() - interval '2 minutes' where id = 'laptop'")
        _, feed_ok = self.ax_incidents(0)
        self.assertEqual(feed_ok["incidents"], [])

        # Seen 4 minutes ago -> ax_incidents opens one machine_silent incident
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            conn.execute("update ssc.cockpit_machines set seen_at = now() - interval '4 minutes' where id = 'laptop'")
        _, feed_silent = self.ax_incidents(0)
        self.assertEqual(len(feed_silent["incidents"]), 1)
        silent_inc = feed_silent["incidents"][0]
        self.assertEqual((silent_inc["source"], silent_inc["machine_id"], silent_inc["kind"], silent_inc["subject"]),
                         ("machine", "laptop", "machine_silent", "laptop"))
        self.assertIsNone(silent_inc["resolved_at"])

        # Reading again while still silent does not bump revision or open a second row
        _, view_silent = self.cockpit(top)
        laptop = next(m for m in view_silent["machines"] if m["id"] == "laptop")
        self.assertTrue(laptop["silent"])
        self.assertGreaterEqual(laptop["silent_seconds"], 240)
        self.assertEqual(len(view_silent["open_incidents"]), 1)
        _, feed_dup = self.ax_incidents(silent_inc["revision"])
        self.assertEqual(feed_dup["incidents"], [])

        # Next control_sync from laptop resolves the silence incident
        self.sync_as("ssc_control_laptop", {"programs": []})
        _, feed_back = self.ax_incidents(silent_inc["revision"])
        self.assertEqual(len(feed_back["incidents"]), 1)
        self.assertEqual(feed_back["incidents"][0]["id"], silent_inc["id"])
        self.assertIsNotNone(feed_back["incidents"][0]["resolved_at"])

    def test_a_silence_that_nobody_saw_is_history(self):  # 04
        def seen(machine, minutes):
            with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
                conn.execute("update ssc.cockpit_machines set seen_at = now() - make_interval(mins => %s) where id = %s", (minutes, machine))

        def faults():
            with psycopg.connect(self.stack.owner_url) as conn:
                return conn.execute("select machine_id, kind, resolved_at is not null,"
                                    " round(extract(epoch from coalesce(resolved_at, now()) - opened_at) / 60)::int"
                                    " from ssc.incidents order by id").fetchall()

        for login in ("ssc_control_laptop", "ssc_control_pc"):
            self.sync_as(login, {"programs": []})
        # The machine comes back by itself, and nobody asked in between.
        seen("laptop", 10)
        self.sync_as("ssc_control_laptop", {"programs": []})
        self.assertEqual(faults(), [("laptop", "machine_silent", True, 7)])
        # The report of another machine is enough to write it down.
        seen("laptop", 5)
        self.sync_as("ssc_control_pc", {"programs": []})
        self.assertEqual(faults()[1:], [("laptop", "machine_silent", False, 2)])
        self.sync_as("ssc_control_pc", {"programs": []})
        self.assertEqual(len(faults()), 2)

    def test_op_cockpit_allows_only_superadmin(self):  # 05
        superadmin = self.member(1, role="superadmin")
        admin = self.member(2, role="admin")
        owner = self.member(3, role="owner")
        member = self.member(4, role="member")
        inactive = self.member(5, role="superadmin", active=False)

        self.assertEqual(self.cockpit(superadmin)[0], 200)
        for seed in (admin, owner, member, inactive, "unknown-session"):
            with self.subTest(seed=seed):
                status, body = self.cockpit(seed)
                self.assertEqual((status, body["code"]), (403, "42501"))

    def test_ax_incidents_cursor_and_concurrent_revision_ordering(self):  # 06
        status, body = self.ax_incidents(0, 0)
        self.assertEqual((status, body["code"]), (400, "22023"))
        status, body = self.ax_incidents(0, 501)
        self.assertEqual((status, body["code"]), (400, "22023"))

        # Hold an open transaction that took a revision; ax_incidents must wait so it never skips a lower revision.
        with psycopg.connect(self.stack.owner_url) as writer, ThreadPoolExecutor(1) as pool:
            ans1 = writer.execute(
                "select ssc.ax_report_incident('slow-job', 'Slow Job', 'timeout')"
            ).fetchone()[0]
            rev1 = ans1["revision"]
            reader = pool.submit(lambda: self.ax_incidents(0, 50))
            wait_for_lock(writer)
            writer.commit()
            status, body = reader.result(30)
        self.assertEqual(status, 200)
        self.assertEqual([i["revision"] for i in body["incidents"]], [rev1])

    def test_bot_report_and_resolve_incident_and_reason_sanitization(self):  # 07
        dirty = "line1\r\nline2\t\x1b[31m" + ("a" * 200)
        status, r1 = rpc(self.stack, "ax_report_incident", self.ax,
                         {"p_subject": "slack-sync", "p_label": "  슬랙\n동기화  ", "p_reason": dirty})
        self.assertEqual((status, r1["result"], r1["occurrences"]), (200, "opened", 1))

        status, r2 = rpc(self.stack, "ax_report_incident", self.ax,
                         {"p_subject": "slack-sync", "p_label": "슬랙 동기화", "p_reason": "   \n\t  "})
        self.assertEqual((status, r2["result"], r2["id"], r2["occurrences"]), (200, "repeated", r1["id"], 2))
        self.assertGreater(r2["revision"], r1["revision"])

        _, feed1 = self.ax_incidents(0)
        self.assertEqual(len(feed1["incidents"]), 1)
        inc = feed1["incidents"][0]
        self.assertEqual((inc["label"], inc["reason"]), ("슬랙 동기화", None))

        # Check sanitization stored on first report (via new incident) and boundary trailing-space trim
        rpc(self.stack, "ax_report_incident", self.ax,
            {"p_subject": "notion-job", "p_label": ("a" * 79) + " b", "p_reason": dirty})
        _, feed2 = self.ax_incidents(inc["revision"])
        sanitized_label = feed2["incidents"][0]["label"]
        sanitized = feed2["incidents"][0]["reason"]
        self.assertEqual(sanitized_label, "a" * 79)
        self.assertFalse(sanitized_label.endswith(" "))
        self.assertEqual(len(sanitized), 160)
        self.assertNotIn("\n", sanitized)
        self.assertNotIn("\r", sanitized)
        self.assertNotIn("\x1b", sanitized)
        self.assertTrue(sanitized.startswith("line1 line2 [31m"))

        rpc(self.stack, "ax_report_incident", self.ax,
            {"p_subject": "trim-job", "p_label": "트림 확인", "p_reason": ("r" * 159) + " x"})
        _, feed_trim = self.ax_incidents(feed2["incidents"][0]["revision"])
        self.assertEqual(feed_trim["incidents"][0]["reason"], "r" * 159)
        self.assertFalse(feed_trim["incidents"][0]["reason"].endswith(" "))

        # Resolve twice -> resolved then unchanged
        status, res1 = rpc(self.stack, "ax_resolve_incident", self.ax, {"p_subject": "slack-sync"})
        self.assertEqual((status, res1["result"], res1["id"]), (200, "resolved", r1["id"]))
        status, res2 = rpc(self.stack, "ax_resolve_incident", self.ax, {"p_subject": "slack-sync"})
        self.assertEqual((status, res2["result"]), (200, "unchanged"))

    def test_resolved_incidents_older_than_one_year_are_pruned(self):  # 08
        top = self.member(1, role="superadmin")
        rpc(self.stack, "ax_report_incident", self.ax, {"p_subject": "old-err", "p_label": "옛 오류", "p_reason": "err"})
        rpc(self.stack, "ax_resolve_incident", self.ax, {"p_subject": "old-err"})
        rpc(self.stack, "ax_report_incident", self.ax, {"p_subject": "mid-err", "p_label": "한달 오류", "p_reason": "err"})
        rpc(self.stack, "ax_resolve_incident", self.ax, {"p_subject": "mid-err"})
        rpc(self.stack, "ax_report_incident", self.ax, {"p_subject": "new-err", "p_label": "최근 오류", "p_reason": "err"})
        rpc(self.stack, "ax_resolve_incident", self.ax, {"p_subject": "new-err"})

        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            conn.execute("update ssc.incidents set resolved_at = now() - interval '370 days' where subject = 'old-err'")
            conn.execute("update ssc.incidents set resolved_at = now() - interval '30 days' where subject = 'mid-err'")

        self.sync_as("ssc_control_db", {"programs": []})
        with psycopg.connect(self.stack.owner_url) as conn:
            subjects = [r[0] for r in conn.execute("select subject from ssc.incidents order by subject")]
        self.assertEqual(subjects, ["mid-err", "new-err"])

        _, view = self.cockpit(top)
        self.assertEqual([i["subject"] for i in view["recent_resolved"]], ["new-err"])

    def test_existing_reservation_machines_are_unchanged(self):  # 09
        top = self.member(1, role="superadmin")
        status, body = rpc(self.stack, "web_machines", self.web, {
            "p_token_hash": digest(top),
            "p_from": "2026-12-29T00:00:00Z",
            "p_to": "2026-12-30T00:00:00Z",
        })
        self.assertEqual(status, 200)
        self.assertEqual([m["id"] for m in body["machines"]], ["pc"])

    def test_control_sync_actions_are_optional_and_validated(self):  # CP-4 01
        top = self.member(1, role="superadmin")
        self.assertEqual(set(CONTROL_ACTIONS), {"restart", "start", "stop", "run"})
        self.sync_as("ssc_control_pc", {
            "programs": [
                {"name": "legacy-svc", "label": "구 에이전트", "kind": "service", "status": "ok"},
                {"name": "agent", "label": "예약 관리", "kind": "service", "status": "ok",
                 "actions": ["restart", "stop"]},
                {"name": "backup", "label": "백업", "kind": "timer", "status": "ok",
                 "actions": ["run"]},
            ],
        })
        _, view = self.cockpit(top)
        pc = next(m for m in view["machines"] if m["id"] == "pc")
        by_name = {p["name"]: p for p in pc["programs"]}
        self.assertEqual(by_name["legacy-svc"]["actions"], [])
        self.assertEqual(by_name["agent"]["actions"], ["restart", "stop"])
        self.assertEqual(by_name["backup"]["actions"], ["run"])
        self.assertIsNone(by_name["legacy-svc"]["request"])

        # Pre-CP-4 JSONB rows stored without an 'actions' key still return actions: []
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            conn.execute(
                "update ssc.cockpit_machines set programs = %s where id = 'db'",
                (Jsonb([{"name": "postgresql", "label": "DB", "kind": "service", "status": "ok",
                         "since": None, "last_ok_at": None, "next_at": None, "reason": None}]),),
            )
        _, view2 = self.cockpit(top)
        db = next(m for m in view2["machines"] if m["id"] == "db")
        self.assertEqual(db["programs"][0]["actions"], [])
        self.assertIsNone(db["programs"][0]["request"])

        bad_actions = [
            "restart",
            ["reload"],
            ["restart", "restart"],
            [1],
            ["restart", "start", "stop", "run", "restart"],
        ]
        for bad in bad_actions:
            with self.subTest(bad=bad):
                with self.assertRaises(psycopg.errors.InvalidParameterValue):
                    self.sync_as("ssc_control_laptop", {
                        "programs": [
                            {"name": "bot", "label": "봇", "kind": "service", "status": "ok", "actions": bad},
                        ],
                    })
        with psycopg.connect(self.stack.owner_url) as conn:
            self.assertIsNone(conn.execute("select seen_at from ssc.cockpit_machines where id = 'laptop'").fetchone()[0])

    def machine(self, seed: str, machine_id: str) -> dict:
        _, view = self.cockpit(seed)
        return next(m for m in view["machines"] if m["id"] == machine_id)

    def test_a_program_can_report_numbers(self):  # CP-2b
        top = self.member(1, role="superadmin")
        bot = {"name": "bot", "label": "봇", "kind": "service", "status": "ok"}
        self.sync_as("ssc_control_worker", {"programs": [
            {**bot, "numbers": {"waiting": 3, "oldest_wait_seconds": 12.0}},
            {"name": "disk", "label": "디스크", "kind": "timer", "status": "ok"},
        ]})
        worker = self.machine(top, "worker")
        self.assertEqual(worker["name"], "워커 가상머신")
        self.assertEqual(worker["programs"][0]["numbers"], {"waiting": 3, "oldest_wait_seconds": 12})
        self.assertNotIn("numbers", worker["programs"][1])
        self.assertIsNone(worker["config"])

        for bad in (3, [], {}, {"a": -1}, {"a": 1.5}, {"a": "3"}, {"a": None}, {"A": 1}, {"a": 10 ** 13},
                    {"a": 1, "b": 1, "c": 1, "d": 1, "e": 1}):
            with self.subTest(bad=bad):
                with self.assertRaises(psycopg.errors.InvalidParameterValue):
                    self.sync_as("ssc_control_worker", {"programs": [{**bot, "numbers": bad}]})
        self.assertEqual(self.machine(top, "worker")["programs"][0]["numbers"]["waiting"], 3)

    def test_a_machine_reports_its_recorded_configuration(self):  # CP-5
        top = self.member(1, role="superadmin")
        admin = self.member(2, role="admin")
        change = {"module": "worker", "count": 3, "subjects": ["예약 알림을\n고친  커밋", "x" * 300, "\u0007"],
                  "notes": ["stops-bot"]}
        self.sync_as("ssc_control_worker", {
            "commits": {"worker": "a" * 40}, "programs": [],
            "config": {"looked_at": "2026-12-30T12:03:00+09:00", "recorded": {"worker": "b" * 40},
                       "changes": [change, {"module": "list", "subjects": None, "notes": None}], "later": "a field of another version"},
        })
        worker = self.machine(top, "worker")
        self.assertEqual(worker["commits"], {"worker": "a" * 40})
        self.assertEqual(set(worker["config"]), {"looked_at", "recorded", "changes"})
        self.assertEqual(datetime.fromisoformat(worker["config"]["looked_at"]).timestamp(), 1798599780)
        self.assertEqual(worker["config"]["recorded"], {"worker": "b" * 40})
        self.assertEqual(worker["config"]["changes"], [
            {"module": "worker", "count": 3, "subjects": ["예약 알림을 고친 커밋", "x" * 120], "notes": ["stops-bot"]},
            {"module": "list", "count": None, "subjects": [], "notes": []},
        ])
        self.assertEqual(self.cockpit(admin)[0], 403)

        for bad in (
            "x", {"recorded": {"worker": "main"}}, {"looked_at": "yesterday"}, {"changes": {}},
            {"changes": [change, change]}, {"changes": [{**change, "module": "../x"}]},
            {"changes": [{**change, "count": -1}]}, {"changes": [{**change, "count": 1.5}]},
            {"changes": [{**change, "subjects": ["a"] * 6}]}, {"changes": [{**change, "subjects": [1]}]},
            {"changes": [{**change, "notes": ["<b>"]}]}, {"later": "x" * 17000}, {"later": "가" * 6000},
        ):
            with self.subTest(bad=str(bad)[:60]):
                with self.assertRaises(psycopg.errors.InvalidParameterValue):
                    self.sync_as("ssc_control_worker", {"programs": [], "config": bad})
        self.assertEqual(self.machine(top, "worker")["config"]["recorded"], {"worker": "b" * 40})

        self.sync_as("ssc_control_worker", {"programs": [], "config": {"changes": None}})
        self.assertEqual(self.machine(top, "worker")["config"], {"looked_at": None, "recorded": {}, "changes": []})
        self.sync_as("ssc_control_worker", {"programs": []})
        self.assertIsNone(self.machine(top, "worker")["config"])

    def test_op_control_request_auth_and_validation(self):  # CP-4 02
        top = self.member(1, role="superadmin")
        admin = self.member(2, role="admin")
        owner = self.member(3, role="owner")
        member = self.member(4, role="member")
        inactive = self.member(5, role="superadmin", active=False)

        self.sync_as("ssc_control_pc", {
            "programs": [
                {"name": "agent", "label": "TCAD 에이전트", "kind": "service", "status": "ok",
                 "actions": ["restart", "stop"]},
                {"name": "readonly", "label": "읽기 전용", "kind": "service", "status": "ok"},
            ],
        })

        for seed in (admin, owner, member, inactive, "unknown-session"):
            with self.subTest(seed=seed):
                status, body = self.control_request(seed, "pc", "agent", "restart")
                self.assertEqual((status, body["code"]), (403, "42501"))

        for bad_args in (
            ("pc", "agent", "reload"),
            ("pc", "BAD NAME", "restart"),
            ("   ", "agent", "restart"),
        ):
            with self.subTest(bad_args=bad_args):
                status, body = self.control_request(top, *bad_args)
                self.assertEqual((status, body["code"]), (400, "22023"))

        # Unknown machine -> not_allowed
        self.assertEqual(self.control_request(top, "ghost", "agent", "restart"), (200, {"result": "not_allowed"}))
        # Never-seen machine -> silent
        self.assertEqual(self.control_request(top, "laptop", "bot", "restart"), (200, {"result": "silent"}))
        # Program not reported or action not in program's actions -> not_allowed
        self.assertEqual(self.control_request(top, "pc", "missing", "restart"), (200, {"result": "not_allowed"}))
        self.assertEqual(self.control_request(top, "pc", "readonly", "restart"), (200, {"result": "not_allowed"}))
        self.assertEqual(self.control_request(top, "pc", "agent", "run"), (200, {"result": "not_allowed"}))

        # stop without reason or with blank/control-only reason -> reason_required
        self.assertEqual(self.control_request(top, "pc", "agent", "stop"), (200, {"result": "reason_required"}))
        self.assertEqual(self.control_request(top, "pc", "agent", "stop", "  \n\t\x1b "),
                         (200, {"result": "reason_required"}))

        # stop with reason -> ok, reason sanitized (newline/control stripped, 160-char trim, no trailing space)
        dirty_reason = ("x" * 159) + " tail\nignored"
        status, body = self.control_request(top, "pc", "agent", "stop", dirty_reason)
        self.assertEqual((status, body["result"]), (200, "ok"))
        self.assertEqual(body["request"]["action"], "stop")
        self.assertEqual(body["request"]["state"], "pending")
        self.assertEqual(body["request"]["reason"], "x" * 159)
        self.assertEqual(body["request"]["requested_by"], "Member 1")
        self.assertEqual(body["request"]["label"], "TCAD 에이전트")

        # Machine silent over 3 minutes -> silent
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            conn.execute("update ssc.cockpit_machines set seen_at = now() - interval '4 minutes' where id = 'pc'")
        self.assertEqual(self.control_request(top, "pc", "agent", "restart"), (200, {"result": "silent"}))

    def test_op_control_request_dedup_and_concurrent_race(self):  # CP-4 02 (concurrency)
        top = self.member(1, role="superadmin")
        self.sync_as("ssc_control_pc", {
            "programs": [
                {"name": "svc-a", "label": "서비스 A", "kind": "service", "status": "ok", "actions": ["restart"]},
                {"name": "svc-b", "label": "서비스 B", "kind": "service", "status": "ok", "actions": ["restart"]},
            ],
        })

        # Deterministic two-connection lock race against cockpit_requests_open_idx
        call = ("select ssc.op_control_request(%s::bytea, 'pc', 'svc-a', 'restart', null)", (digest(top),))

        def run_second():
            with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
                return conn.execute(*call).fetchone()[0]

        with ThreadPoolExecutor(1) as pool, psycopg.connect(self.stack.owner_url, autocommit=True) as observer:
            with psycopg.connect(self.stack.owner_url) as first:
                ans1 = first.execute(*call).fetchone()[0]
                second = pool.submit(run_second)
                wait_for_lock(observer)
                first.commit()
            ans2 = second.result(30)
        self.assertEqual((ans1["result"], ans2["result"]), ("ok", "ok"))
        self.assertEqual(ans1["request"]["id"], ans2["request"]["id"])

        # Simultaneous burst race on a second program
        burst = race(
            self.stack.owner_url,
            [("select ssc.op_control_request(%s::bytea, 'pc', 'svc-b', 'restart', null)", (digest(top),))] * 2,
        )
        self.assertEqual([r["result"] for r in burst], ["ok", "ok"])
        self.assertEqual(burst[0]["request"]["id"], burst[1]["request"]["id"])
        self.assertNotEqual(burst[0]["request"]["id"], ans1["request"]["id"])

        # Sequential repeat click also returns the same open request
        status, ans3 = self.control_request(top, "pc", "svc-a", "restart")
        self.assertEqual((status, ans3["result"], ans3["request"]["id"]), (200, "ok", ans1["request"]["id"]))

        with psycopg.connect(self.stack.owner_url) as conn:
            self.assertEqual(conn.execute("select count(*) from ssc.cockpit_requests").fetchone()[0], 2)

    def test_op_control_request_other_action_is_busy_and_an_ended_one_makes_room(self):  # CP-4 02
        top = self.member(1, role="superadmin")
        self.sync_as("ssc_control_pc", {"programs": [
            {"name": "svc", "label": "서비스", "kind": "service", "status": "ok", "actions": ["restart", "stop"]}]})
        _, open_one = self.control_request(top, "pc", "svc", "restart")
        _, other = self.control_request(top, "pc", "svc", "stop", "점검")
        self.assertEqual((other["result"], other["request"]["id"], other["request"]["action"]),
                         ("busy", open_one["request"]["id"], "restart"))

        # The machine ends the open request while a new press is on its way: the press must become a new request.
        self.assertEqual(self.take_as("ssc_control_pc")["request"]["id"], open_one["request"]["id"])
        call = ("select ssc.op_control_request(%s::bytea, 'pc', 'svc', 'restart', null)", (digest(top),))

        def press():
            with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
                return conn.execute(*call).fetchone()[0]

        with ThreadPoolExecutor(1) as pool, psycopg.connect(self.stack.owner_url, autocommit=True) as observer:
            with psycopg.connect(self.stack.owner_url) as machine:
                machine.execute("update ssc.cockpit_requests set state = 'done', finished_at = now() where id = %s",
                                (open_one["request"]["id"],))
                second = pool.submit(press)
                wait_for_lock(observer)
                machine.commit()
            new = second.result(30)
        self.assertEqual((new["result"], new["request"]["state"]), ("ok", "pending"))
        self.assertNotEqual(new["request"]["id"], open_one["request"]["id"])

        # A clock that went back must not hide the open request behind an older one.
        with psycopg.connect(self.stack.owner_url) as conn:
            conn.execute("update ssc.cockpit_requests set requested_at = now() + interval '1 minute' where id = %s",
                         (open_one["request"]["id"],))
        _, view = self.cockpit(top)
        shown = next(m for m in view["machines"] if m["id"] == "pc")["programs"][0]["request"]
        self.assertEqual((shown["id"], view["recent_requests"][0]["id"]), (new["request"]["id"],) * 2)

    def test_control_take_fifo_isolation_once_and_expiry(self):  # CP-4 03
        top = self.member(1, role="superadmin")
        self.sync_as("ssc_control_pc", {
            "programs": [
                {"name": "svc-1", "label": "첫째", "kind": "service", "status": "ok", "actions": ["restart"]},
                {"name": "svc-2", "label": "둘째", "kind": "service", "status": "ok", "actions": ["start"]},
                {"name": "svc-old", "label": "만료", "kind": "service", "status": "ok", "actions": ["restart"]},
            ],
        })
        self.sync_as("ssc_control_db", {
            "programs": [
                {"name": "postgrest", "label": "PostgREST", "kind": "service", "status": "ok", "actions": ["restart"]},
            ],
        })

        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.take_as("ssc_control_stranger")
        self.assertEqual(self.take_as("ssc_control_pc"), {"result": "ok", "request": None})

        _, r_old = self.control_request(top, "pc", "svc-old", "restart")
        _, r1 = self.control_request(top, "pc", "svc-1", "restart")
        _, r2 = self.control_request(top, "pc", "svc-2", "start")
        _, r_db = self.control_request(top, "db", "postgrest", "restart")

        # Age svc-old past 5 minutes -> op_cockpit shows expired, control_take expires & skips it
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            conn.execute(
                "update ssc.cockpit_requests set requested_at = now() - interval '6 minutes' where id = %s",
                (r_old["request"]["id"],),
            )
        _, view = self.cockpit(top)
        pc = next(m for m in view["machines"] if m["id"] == "pc")
        old_prog = next(p for p in pc["programs"] if p["name"] == "svc-old")
        self.assertEqual(old_prog["request"]["state"], "expired")

        # Machine isolation: db takes only postgrest, exact 3 keys, never twice
        t_db = self.take_as("ssc_control_db")
        self.assertEqual(t_db, {"result": "ok", "request": {
            "id": r_db["request"]["id"], "program": "postgrest", "action": "restart",
        }})
        self.assertEqual(self.take_as("ssc_control_db"), {"result": "ok", "request": None})

        # FIFO oldest valid first, never redelivered
        t1 = self.take_as("ssc_control_pc")
        self.assertEqual(t1, {"result": "ok", "request": {
            "id": r1["request"]["id"], "program": "svc-1", "action": "restart",
        }})
        t2 = self.take_as("ssc_control_pc")
        self.assertEqual(t2, {"result": "ok", "request": {
            "id": r2["request"]["id"], "program": "svc-2", "action": "start",
        }})
        self.assertEqual(self.take_as("ssc_control_pc"), {"result": "ok", "request": None})

        with psycopg.connect(self.stack.owner_url) as conn:
            row = conn.execute(
                "select state, taken_at, finished_at from ssc.cockpit_requests where id = %s",
                (r_old["request"]["id"],),
            ).fetchone()
        self.assertEqual(row[0], "expired")
        self.assertIsNone(row[1])
        self.assertIsNotNone(row[2])

        # After expiry, a new request for svc-old is allowed and gets a new id
        status, r_new = self.control_request(top, "pc", "svc-old", "restart")
        self.assertEqual((status, r_new["result"]), (200, "ok"))
        self.assertNotEqual(r_new["request"]["id"], r_old["request"]["id"])

    def test_control_finish_ownership_idempotency_sanitization_and_unanswered(self):  # CP-4 04
        top = self.member(1, role="superadmin")
        self.sync_as("ssc_control_pc", {
            "programs": [
                {"name": "svc-ok", "label": "성공", "kind": "service", "status": "ok", "actions": ["restart"]},
                {"name": "svc-fail", "label": "실패", "kind": "service", "status": "ok", "actions": ["restart"]},
                {"name": "svc-hang", "label": "무응답", "kind": "service", "status": "ok", "actions": ["restart"]},
            ],
        })

        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.finish_as("ssc_control_stranger", 1, True, None)
        with self.assertRaises(psycopg.errors.InvalidParameterValue):
            self.finish_as("ssc_control_pc", None, True, None)
        with self.assertRaises(psycopg.errors.InvalidParameterValue):
            self.finish_as("ssc_control_pc", 1, None, None)

        _, r_ok = self.control_request(top, "pc", "svc-ok", "restart")
        req_ok = r_ok["request"]["id"]
        # Untaken (pending) request cannot be finished
        self.assertEqual(self.finish_as("ssc_control_pc", req_ok, True, "too early"), {"result": "not_found"})

        self.assertEqual(self.take_as("ssc_control_pc")["request"]["id"], req_ok)
        # Another machine cannot finish pc's request
        self.assertEqual(self.finish_as("ssc_control_db", req_ok, True, "wrong host"), {"result": "not_found"})

        # First finish succeeds and sanitizes message
        dirty = "done\r\n\x1b[32m" + ("m" * 170)
        self.assertEqual(self.finish_as("ssc_control_pc", req_ok, True, dirty), {"result": "ok"})
        with psycopg.connect(self.stack.owner_url) as conn:
            first_state, first_finished, first_msg = conn.execute(
                "select state, finished_at, message from ssc.cockpit_requests where id = %s",
                (req_ok,),
            ).fetchone()
        self.assertEqual(first_state, "done")
        self.assertIsNotNone(first_finished)
        self.assertEqual(len(first_msg), 160)
        self.assertNotIn("\n", first_msg)
        self.assertNotIn("\x1b", first_msg)

        # Idempotent retry with same answer returns ok without changing finished_at or message
        self.assertEqual(self.finish_as("ssc_control_pc", req_ok, True, dirty), {"result": "ok"})
        with psycopg.connect(self.stack.owner_url) as conn:
            again = conn.execute(
                "select state, finished_at, message from ssc.cockpit_requests where id = %s",
                (req_ok,),
            ).fetchone()
        self.assertEqual(again, (first_state, first_finished, first_msg))

        # Conflicting answer after finish returns not_found and leaves row unchanged
        self.assertEqual(self.finish_as("ssc_control_pc", req_ok, False, "changed"), {"result": "not_found"})
        with psycopg.connect(self.stack.owner_url) as conn:
            self.assertEqual(
                conn.execute("select state, message from ssc.cockpit_requests where id = %s", (req_ok,)).fetchone(),
                ("done", first_msg),
            )

        # Failure path
        _, r_fail = self.control_request(top, "pc", "svc-fail", "restart")
        req_fail = r_fail["request"]["id"]
        self.assertEqual(self.take_as("ssc_control_pc")["request"]["id"], req_fail)
        self.assertEqual(self.finish_as("ssc_control_pc", req_fail, False, "exit-code (1)"), {"result": "ok"})
        _, view_fail = self.cockpit(top)
        pc = next(m for m in view_fail["machines"] if m["id"] == "pc")
        fail_prog = next(p for p in pc["programs"] if p["name"] == "svc-fail")
        self.assertEqual((fail_prog["request"]["state"], fail_prog["request"]["message"]), ("failed", "exit-code (1)"))

        # Taken for > 2 minutes without finish -> displayed as unanswered, and retry creates a new request
        _, r_hang = self.control_request(top, "pc", "svc-hang", "restart")
        req_hang = r_hang["request"]["id"]
        self.assertEqual(self.take_as("ssc_control_pc")["request"]["id"], req_hang)
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            conn.execute(
                "update ssc.cockpit_requests set taken_at = now() - interval '3 minutes' where id = %s",
                (req_hang,),
            )
        _, view_hang = self.cockpit(top)
        pc = next(m for m in view_hang["machines"] if m["id"] == "pc")
        hang_prog = next(p for p in pc["programs"] if p["name"] == "svc-hang")
        self.assertEqual(hang_prog["request"]["state"], "unanswered")
        recent_hang = next(r for r in view_hang["recent_requests"] if r["id"] == req_hang)
        self.assertEqual(recent_hang["state"], "unanswered")

        status, r_retry = self.control_request(top, "pc", "svc-hang", "restart")
        self.assertEqual((status, r_retry["result"]), (200, "ok"))
        self.assertNotEqual(r_retry["request"]["id"], req_hang)
        self.assertEqual(self.finish_as("ssc_control_pc", req_hang, True, "late"), {"result": "not_found"})

    def test_op_cockpit_request_shapes_and_recent_requests_cap_50(self):  # CP-4 05
        top = self.member(1, role="superadmin")
        self.sync_as("ssc_control_pc", {
            "programs": [
                {"name": "agent", "label": "TCAD 예약", "kind": "service", "status": "ok", "actions": ["restart"]},
            ],
        })
        _, created = self.control_request(top, "pc", "agent", "restart", "점검")
        req_id = created["request"]["id"]
        self.assertEqual(self.take_as("ssc_control_pc")["request"]["id"], req_id)
        self.assertEqual(self.finish_as("ssc_control_pc", req_id, True, "ok"), {"result": "ok"})

        _, view = self.cockpit(top)
        self.assertEqual(
            set(view.keys()),
            {"result", "now", "machines", "open_incidents", "recent_resolved", "recent_requests"},
        )
        pc = next(m for m in view["machines"] if m["id"] == "pc")
        self.assertEqual(
            set(pc.keys()),
            {"id", "name", "seen_at", "silent", "silent_seconds", "commits", "config", "apply", "programs"},
        )
        prog = pc["programs"][0]
        self.assertEqual(
            set(prog.keys()),
            {"name", "label", "kind", "status", "since", "last_ok_at", "next_at", "reason", "actions", "request"},
        )
        req_keys = {"id", "action", "state", "reason", "message", "requested_at", "finished_at", "requested_by"}
        self.assertEqual(set(prog["request"].keys()), req_keys)
        self.assertIn(prog["request"]["state"], CONTROL_REQUEST_STATES)
        self.assertEqual(
            set(view["recent_requests"][0].keys()),
            req_keys | {"machine_id", "machine_name", "program", "label"},
        )
        self.assertEqual(view["recent_requests"][0]["label"], "TCAD 예약")

        # Removing the program from snapshot still keeps its label in recent_requests
        self.sync_as("ssc_control_pc", {"programs": []})
        _, view_removed = self.cockpit(top)
        self.assertEqual(view_removed["recent_requests"][0]["label"], "TCAD 예약")

        # Cap at 50 newest-first
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            mid = conn.execute("select id from ssc.members limit 1").fetchone()[0]
            for i in range(55):
                conn.execute(
                    "insert into ssc.cockpit_requests "
                    "(machine_id, program, label, action, requested_by, requested_at, taken_at, finished_at, state) "
                    "values ('pc', 'agent', 'TCAD 예약', 'restart', %s, "
                    "now() + (%s * interval '1 second'), now() + (%s * interval '1 second'), "
                    "now() + (%s * interval '1 second'), 'done')",
                    (mid, i + 1, i + 1, i + 1),
                )
        _, view_cap = self.cockpit(top)
        recent = view_cap["recent_requests"]
        self.assertEqual(len(recent), 50)
        ids = [r["id"] for r in recent]
        self.assertEqual(ids, sorted(ids, reverse=True))
        self.assertNotIn(req_id, ids)

    # ---------------------------------------------------------------- CP-6: approvals to apply what is recorded

    def plan(self, number: int, machine: str = "worker", **changed) -> str:
        """A plan as a machine writes it. Its odd spaces show whether somebody wrote the JSON again on the way."""
        return json.dumps({
            "v": 1, "id": f"{number:032x}", "machine": machine, "made_at": "2026-12-30T03:03:00Z", "infra": "1" * 40,
            "db": "d" * 40, "from": {"worker": "a" * 40}, "to": {"worker": "b" * 40}, **changed}, separators=(" ,  ", ":"))

    def report(self, machine: str = "worker", **config):
        """The report of a machine. The db machine has the commit that every plan of these tests needs."""
        return self.sync_as(f"ssc_control_{machine}", {
            "commits": {"db": "d" * 40} if machine == "db" else {}, "programs": [], "config": config})

    def press(self, seed: str, plan: str, machine: str = "worker", assertion=ASSERTION):
        return rpc(self.stack, "op_apply_request", self.web, {
            "p_token_hash": digest(seed), "p_machine": machine, "p_plan": plan, "p_assertion": assertion})

    def take_apply_as(self, role: str):
        answer = self._as_control(role, "select ssc.control_apply_take()")
        self.assertEqual((set(answer), answer["result"]), ({"result", "approval"}, "ok"))
        return answer["approval"]

    def applies(self, columns: str) -> list[tuple]:
        with psycopg.connect(self.stack.owner_url) as conn:
            return conn.execute(f"select {columns} from ssc.cockpit_applies order by id").fetchall()

    def pass_minutes(self, minutes: int) -> None:
        """now() cannot be set, so the applies move back instead."""
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            conn.execute("update ssc.cockpit_applies set requested_at = requested_at - %(span)s, "
                         "taken_at = taken_at - %(span)s", {"span": timedelta(minutes=minutes)})

    def test_a_machine_shows_its_plan_and_its_last_run(self):
        top = self.member(1, role="superadmin")
        plan, run = self.plan(1), run_of(1, "running", step="backup")
        self.report(plan=plan, run={**run, "later": "a field of another version"})
        config = self.machine(top, "worker")["config"]
        self.assertEqual(config["plan"], plan)
        self.assertEqual({**config["run"], "at": None}, {**run, "at": None})
        self.assertEqual(datetime.fromisoformat(config["run"]["at"]), datetime.fromisoformat(run["at"]))

        for bad in (
            {"plan": 5}, {"plan": json.loads(plan)}, {"plan": ""}, {"plan": "not json"}, {"plan": "[]"}, {"plan": plan + "\n"},
            {"plan": self.plan(1, note="가").replace("\\uac00", "가")}, {"plan": self.plan(1, note="x" * 2048)},
            {"plan": self.plan(1, v=2)}, {"plan": self.plan(1, id="1")}, {"plan": self.plan(1, machine="../x")},
            {"plan": self.plan(1, infra="main")}, {"plan": self.plan(1, db=None)}, {"plan": self.plan(1, made_at=None)},
            {"plan": self.plan(1, made_at="2026-12-30 03:03")}, {"plan": self.plan(1, **{"from": []})},
            {"plan": self.plan(1, to={"worker": "main"})},
            {"run": "done"}, {"run": {**run, "id": "1"}}, {"run": {**run, "state": "waiting"}}, {"run": {**run, "step": None}},
            {"run": {**run, "step": "<b>"}}, {"run": {**run, "message": "two words"}}, {"run": {**run, "at": None}},
            {"run": {**run, "at": "2026-12-30 03:04"}},
        ):
            with self.subTest(bad=str(bad)[:90]):
                with self.assertRaises(psycopg.errors.InvalidParameterValue):
                    self.report(**bad)
        self.assertEqual(self.machine(top, "worker")["config"], config)

        self.report(plan=None, run=None)
        self.assertEqual(set(self.machine(top, "worker")["config"]), {"looked_at", "recorded", "changes"})

    def test_op_apply_request_auth_and_answers(self):
        top = self.member(1, role="superadmin")
        others = [self.member(2, role="admin"), self.member(3, role="owner"), self.member(4),
                  self.member(5, role="superadmin", active=False), "unknown-session"]
        plan = self.plan(1)
        self.assertEqual(self.press(top, plan), (200, {"result": "silent"}))                  # never reported
        self.assertEqual(self.press(top, self.plan(1, "ghost"), "ghost"), (200, {"result": "silent"}))
        self.report(plan=plan)
        for seed in others:
            with self.subTest(seed=seed):
                status, body = self.press(seed, plan)
                self.assertEqual((status, body["code"]), (403, "42501"))

        for bad in (
            (plan, "worker", None), (plan, "worker", []), (plan, "worker", {}), (plan, "worker", {**ASSERTION, "user_handle": "eA"}),
            (plan, "worker", {k: v for k, v in ASSERTION.items() if k != "signature"}),
            (plan, "worker", {**ASSERTION, "signature": "eA=="}), (plan, "worker", {**ASSERTION, "signature": 5}),
            (plan, "worker", {**ASSERTION, "signature": ""}), (plan, "worker", {**ASSERTION, "client_data": "x" * 4090}),
            (None, "worker", ASSERTION), ("{}", "worker", ASSERTION), (plan, "db", ASSERTION), (plan, None, ASSERTION),
        ):
            with self.subTest(bad=str(bad)[-90:]):
                status, body = self.press(top, *bad)
                self.assertEqual((status, body["code"]), (400, "22023"))

        # Only the exact text that the machine shows now. The same fields written again are another text.
        self.assertEqual(self.press(top, self.plan(2)), (200, {"result": "changed"}))
        self.assertEqual(self.press(top, json.dumps(json.loads(plan))), (200, {"result": "changed"}))

        # The db machine must have the commit in the plan. What it calls recorded does not count.
        self.assertEqual(self.press(top, plan), (200, {"result": "db_first"}))
        self.sync_as("ssc_control_db", {"commits": {"db": "e" * 40}, "programs": [], "config": {"recorded": {"db": "d" * 40}}})
        self.assertEqual(self.press(top, plan), (200, {"result": "db_first"}))
        self.assertEqual(self.applies("id"), [])
        self.sync_as("ssc_control_db", {"commits": {"db": "d" * 40}, "programs": [], "config": {"recorded": {"db": "e" * 40}}})
        status, body = self.press(top, plan)
        self.assertEqual((status, body["result"], body["apply"]["state"]), (200, "ok", "pending"))
        self.assertEqual(self.machine(top, "worker")["apply"], body["apply"])

        # The db machine itself does not wait for itself.
        plan_of_db = self.plan(3, "db", db="f" * 40)
        self.report("db", plan=plan_of_db)
        self.assertEqual(self.press(top, plan_of_db, "db")[1]["result"], "ok")

        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            conn.execute("update ssc.cockpit_machines set seen_at = now() - interval '4 minutes' where id = 'worker'")
        self.assertEqual(self.press(top, plan), (200, {"result": "silent"}))

    def test_two_presses_make_one_apply_that_keeps_who_approved_it(self):
        top, second = self.member(1, role="superadmin"), self.member(2, role="superadmin")
        plan = self.plan(1)
        self.report("db")
        self.report(plan=plan)
        call = "select ssc.op_apply_request(%s::bytea, 'worker', %s, %s)"
        first_press = (call, (digest(top), plan, Jsonb(ASSERTION)))
        second_press = (call, (digest(second), plan, Jsonb({**ASSERTION, "signature": "c2Vjb25k"})))

        def run_second():
            with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
                return conn.execute(*second_press).fetchone()[0]

        with ThreadPoolExecutor(1) as pool, psycopg.connect(self.stack.owner_url, autocommit=True) as observer:
            with psycopg.connect(self.stack.owner_url) as conn:
                ok = conn.execute(*first_press).fetchone()[0]
                waiting = pool.submit(run_second)
                wait_for_lock(observer)
                conn.commit()
            busy = waiting.result(30)
        self.assertEqual((ok["result"], busy["result"]), ("ok", "busy"))
        self.assertEqual(ok["apply"], busy["apply"])
        self.assertEqual(self.press(top, plan)[1], busy)                                       # a second click later on

        # A plan that the machine made meanwhile waits, too: one open apply for each machine.
        self.report(plan=self.plan(2))
        self.assertEqual(self.press(top, self.plan(2))[1], busy)

        # What was approved, by whom, and when stays in the row after the end.
        approved = self.applies("plan_id, plan, assertion, requested_by, requested_at")
        self.assertEqual([row[:4] for row in approved], [(f"{1:032x}", plan, ASSERTION, 1)])
        self.take_apply_as("ssc_control_worker")
        self.report(run=run_of(1, "done", step="verify"))
        self.assertEqual(self.applies("plan_id, plan, assertion, requested_by, requested_at"), approved)

        # The burst: nobody decides who comes first, and there is still one.
        plan = self.plan(3)
        self.report(plan=plan)
        burst = race(self.stack.owner_url, [(call, (digest(seed), plan, Jsonb(ASSERTION))) for seed in (top, second) * 2])
        self.assertEqual(sorted(r["result"] for r in burst), ["busy"] * 3 + ["ok"])
        self.assertEqual(len({r["apply"]["id"] for r in burst}), 1)
        self.assertEqual(len(self.applies("id")), 2)

    def test_op_cockpit_shows_the_newest_apply_without_its_assertion(self):
        top = self.member(1, role="superadmin")
        self.report("db")
        self.assertIsNone(self.machine(top, "worker")["apply"])
        for number in (1, 2):
            self.report(plan=self.plan(number))
            self.press(top, self.plan(number))
            self.take_apply_as("ssc_control_worker")
            self.report(run=run_of(number, "failed", message="exit-1"))
        shown = self.machine(top, "worker")["apply"]
        self.assertEqual({k: v for k, v in shown.items() if k not in ("id", "requested_at", "taken_at", "finished_at")}, {
            "plan_id": f"{2:032x}", "plan": self.plan(2), "state": "failed", "step": "install", "message": "exit-1",
            "requested_by": "Member 1"})
        self.assertTrue(all(shown[key] for key in ("id", "requested_at", "taken_at", "finished_at")))
        self.assertIn(shown["state"], CONTROL_APPLY_STATES)
        _, view = self.cockpit(top)
        for value in ASSERTION.values():
            self.assertNotIn(value, json.dumps(view))
        self.assertIsNone(self.machine(top, "db")["apply"])

    def test_control_apply_take_gives_an_approval_once_to_its_own_machine_in_time(self):
        top = self.member(1, role="superadmin")
        plan = self.plan(1)
        self.report("db")
        self.report(plan=plan)
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.take_apply_as("ssc_control_stranger")
        self.assertIsNone(self.take_apply_as("ssc_control_worker"))
        self.press(top, plan)
        for other in ("ssc_control_db", "ssc_control_pc", "ssc_control_laptop"):
            self.assertIsNone(self.take_apply_as(other))
        self.assertEqual(self.applies("state"), [("pending",)])
        with ThreadPoolExecutor(4) as pool:
            taken = [t for t in pool.map(self.take_apply_as, ["ssc_control_worker"] * 4) if t]
        self.assertEqual(taken, [{"plan": plan, "assertion": ASSERTION}])
        self.assertIsNone(self.take_apply_as("ssc_control_worker"))
        self.report(run=run_of(1, "done"))

        # An old agent never asks. The approval ends by itself, and a plan has one approval.
        late, new = self.plan(2), self.plan(3)
        self.report(plan=late)
        self.press(top, late)
        self.pass_minutes(4)
        self.assertEqual(self.machine(top, "worker")["apply"]["state"], "pending")
        self.pass_minutes(2)
        self.assertIsNone(self.take_apply_as("ssc_control_worker"))
        shown = self.machine(top, "worker")["apply"]
        self.assertEqual((shown["state"], shown["taken_at"]), ("expired", None))
        self.assertEqual(self.press(top, late), (200, {"result": "changed"}))
        self.report(plan=new)
        self.assertEqual(self.press(top, new)[1]["result"], "ok")
        # Also when nobody looked and the machine did not ask.
        self.pass_minutes(6)
        self.report(plan=self.plan(4))
        self.assertEqual(self.press(top, self.plan(4))[1]["result"], "ok")
        self.assertEqual(self.applies("state"), [("done",), ("expired",), ("expired",), ("pending",)])

    def test_a_run_moves_only_the_apply_of_its_own_machine(self):
        top = self.member(1, role="superadmin")
        self.report("db")
        self.report(plan=self.plan(1))
        self.press(top, self.plan(1))
        state = "state, step, message, finished_at is not null"
        self.report(run=run_of(1, "done"))                                                     # nobody took it yet
        self.assertEqual(self.applies(state), [("pending", None, None, False)])
        self.take_apply_as("ssc_control_worker")
        self.report("pc", run=run_of(1, "done"))
        self.report(run=run_of(9, "done"))
        self.sync_as("ssc_control_worker", {"programs": []})                                   # an old agent, no config
        self.report()
        self.assertEqual(self.applies(state), [("taken", None, None, False)])

        self.report(run=run_of(1, "running", step="backup"))
        self.report(run=run_of(1, "running", step="install", message="slow"))
        self.assertEqual(self.applies(state), [("taken", "install", "slow", False)])
        self.report(run=run_of(1, "done", step="verify"))
        self.assertEqual(self.applies(state), [("done", "verify", None, True)])
        ended = self.applies("*")
        self.report(run=run_of(1, "done", step="verify"))                                      # it says so every minute
        self.report(run=run_of(1, "failed"))
        self.assertEqual(self.applies("*"), ended)

        self.report(plan=self.plan(2))
        self.press(top, self.plan(2))
        self.take_apply_as("ssc_control_worker")
        self.report(run=run_of(2, "refused", step="check", message="too-old"))
        self.assertEqual(self.applies(state)[1:], [("refused", "check", "too-old", True)])

    def test_an_apply_without_an_end_is_unanswered_until_an_end_comes(self):
        top = self.member(1, role="superadmin")
        self.report("db")
        self.report(plan=self.plan(1))
        self.press(top, self.plan(1))
        self.take_apply_as("ssc_control_worker")
        self.pass_minutes(29)
        self.assertEqual(self.machine(top, "worker")["apply"]["state"], "taken")
        self.pass_minutes(2)
        self.assertEqual(self.machine(top, "worker")["apply"]["state"], "unanswered")
        self.report(plan=self.plan(2), run=run_of(1, "running"))
        self.assertEqual(self.applies("state, finished_at - taken_at"), [("unanswered", timedelta(minutes=30))])

        # It made room for the next one, and its late end still counts.
        self.assertEqual(self.press(top, self.plan(2))[1]["result"], "ok")
        self.report(run=run_of(1, "done", step="verify"))
        self.assertEqual(self.applies("state, step"), [("done", "verify"), ("pending", None)])

    def test_a_failed_apply_is_one_fault_until_the_next_done(self):
        top = self.member(1, role="superadmin")
        faults = "select kind, subject, label, reason, occurrences, resolved_at is not null from ssc.incidents order by id"

        def after(run):
            self.report(run=run)
            with psycopg.connect(self.stack.owner_url) as conn:
                return conn.execute(faults).fetchall()

        self.assertEqual(after(run_of(1, "refused", step="check", message="too-old")), [])
        self.assertEqual(after(run_of(2, "running")), [])
        failed = run_of(2, "failed", message="exit-1")
        one = ("apply", "apply", "구성 맞추기", "install: exit-1", 1, False)
        self.assertEqual(after(failed), [one])
        _, feed = self.ax_incidents(0)
        self.assertEqual([(i["machine_id"], i["kind"]) for i in feed["incidents"]], [("worker", "apply")])
        self.assertEqual(after(failed), [one])
        self.assertEqual(self.ax_incidents(feed["incidents"][0]["revision"])[1]["incidents"], [])

        # Neither a report without a run, nor a run that is not the end, nor a refusal closes it.
        for run in (None, run_of(3, "running", minute=5), run_of(3, "refused", step="check", minute=5)):
            self.assertEqual(after(run), [one])
        again = ("apply", "apply", "구성 맞추기", "verify", 2, False)
        self.assertEqual(after(run_of(4, "failed", step="verify", minute=6)), [again])
        self.report("db", run=run_of(5, "done", minute=7))                                     # another machine
        self.assertEqual(after(run_of(4, "failed", step="verify", minute=6)), [again])
        self.assertEqual(after(run_of(5, "done", minute=8)), [again[:-1] + (True,)])
        self.assertEqual(self.cockpit(top)[1]["open_incidents"], [])
        self.assertEqual(len(after(run_of(6, "failed", minute=9))), 2)
