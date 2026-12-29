"""Cockpit machine status, fault aggregation, silence detection, and notification feed (SPEC-0006)."""
import unittest
from concurrent.futures import ThreadPoolExecutor

import psycopg
from psycopg import conninfo, sql
from psycopg.types.json import Jsonb

from ssc_db.contract import PROGRAM_STATUSES
from ssc_db.rest import rpc, token
from stack import assert_test_database, digest, stack, wait_for_lock


class CockpitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = stack()
        cls.web = token("ssc_web", cls.stack.jwt_secret)
        cls.ax = token("ssc_ax", cls.stack.jwt_secret)
        cls.roles = ("ssc_control_db", "ssc_control_pc", "ssc_control_laptop", "ssc_control_stranger")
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
            conn.execute("truncate ssc.incidents, ssc.members restart identity cascade")
            conn.execute("alter sequence ssc.incident_revision_seq restart with 1")
            conn.execute("update ssc.cockpit_machines set seen_at = null, commits = '{}'::jsonb, programs = '[]'::jsonb")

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

    def sync_as(self, role: str, payload: dict):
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
            return conn.execute("select ssc.control_sync(%s)", (Jsonb(payload),)).fetchone()[0]

    def cockpit(self, seed: str):
        return rpc(self.stack, "op_cockpit", self.web, {"p_token_hash": digest(seed)})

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
        self.assertEqual(report("ok"), [])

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
