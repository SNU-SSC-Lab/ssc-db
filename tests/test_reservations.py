"""Tests for migration 0003 (SPEC-0002): machine reservations, state sync, and seat freeing.

Covers:
  * All web_*, op_*, ax_*, tcad_* HTTP PostgREST contracts, result codes, auth/operator guards,
    idempotency (including clamped starts_at retry), waiting-count limits, and name masking.
  * Seat-free priority (my_time vs idle, multi-seat sde fullness, admin/unknown account,
    withdrawn allowed only for idle, reservation preserved when seat freed).
  * 1,500 random multi-day operations matched 100% against a slow slot-by-slot reference.
  * 24-thread concurrent booking on a 1-seat resource across 5 rounds (and proof that removing
    the machine row lock causes overbooking).
  * Performance check with 250 live reservations (p95 <= 20 ms).
  * Backwards-compatible privilege check on a 0002-only scratch database.
"""
import hashlib
import json
import random
import statistics
import sys
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg

from ssc_db.rest import rpc, token
from stack import assert_test_database, measure_db_call_ms, p95_ms, scratch_database, stack

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "deploy"))
import backup_lib  # noqa: E402


def digest(seed: str) -> str:
    return "\\x" + hashlib.sha256(seed.encode()).hexdigest()


def iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def parse_ts(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(timezone.utc)


class ReservationContractTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.stack = stack()
        cls.web = token("ssc_web", cls.stack.jwt_secret)
        cls.ax = token("ssc_ax", cls.stack.jwt_secret)
        cls.tcad = token("ssc_tcad", cls.stack.jwt_secret)

    def setUp(self):
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            assert_test_database(conn.execute("select current_database()").fetchone()[0])
            conn.execute(
                "truncate ssc.members, ssc.reservations, ssc.reservation_events, "
                "ssc.machine_state, ssc.machine_samples, ssc.machine_orders restart identity cascade"
            )
            # Reset seeded pc machine & resources to exact 0003 defaults.
            conn.execute("update ssc.machines set open = true, closed_reason = null where id = 'pc'")
            defaults = (
                ("swb", 1, 1, True),
                ("sdevice", 1, 1, False),
                ("sprocess", 1, 1, False),
                ("svisual", 1, 1, True),
                ("sparallel", 1, 1, False),
                ("sde", 3, 1, True),
                ("ram_gib", 36, 36, False),
            )
            for name, cap, per_res, is_win in defaults:
                conn.execute(
                    "update ssc.resources set capacity = %s, per_reservation = %s, is_window = %s "
                    "where machine_id = 'pc' and name = %s",
                    (cap, per_res, is_win, name),
                )

    def make_member(
        self,
        slack_id: str,
        email: str,
        display_name: str,
        linux_account: str | None = None,
        *,
        role: str = "member",
        active: bool = True,
        session_seed: str | None = None,
    ) -> int:
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            member_id = conn.execute(
                "insert into ssc.members (slack_user_id, email, display_name, role, linux_account, active, updated_by) "
                "values (%s, %s, %s, %s::ssc.member_role, %s, %s, 'test') returning id",
                (slack_id, email, display_name, role, linux_account, active),
            ).fetchone()[0]
            if session_seed is not None:
                raw_hash = hashlib.sha256(session_seed.encode()).digest()
                conn.execute(
                    "insert into ssc.sessions (token_hash, member_id, expires_at) "
                    "values (%s, %s, now() + interval '7 days')",
                    (raw_hash, member_id),
                )
        return int(member_id)

    def db_now(self) -> datetime:
        with psycopg.connect(self.stack.owner_url) as conn:
            return conn.execute("select now()").fetchone()[0].astimezone(timezone.utc)

    def test_auth_and_operator_guards_return_42501(self):
        self.make_member("U0M01", "m1@example.com", "Member One", "ssc01", session_seed="m1")
        now = self.db_now()
        bad_tok = digest("no-such-session")
        m1_tok = digest("m1")
        # Unauthenticated / invalid session -> 403 / 42501 on all web_* and op_*.
        for fn, args in (
            ("web_machines", {"p_token_hash": bad_tok, "p_from": iso(now), "p_to": iso(now + timedelta(hours=1))}),
            ("web_reserve", {
                "p_token_hash": bad_tok, "p_id": str(uuid.uuid4()), "p_machine": "pc",
                "p_starts_at": iso(now + timedelta(hours=1)), "p_ends_at": iso(now + timedelta(hours=2)),
                "p_amounts": {"swb": 1},
            }),
            ("web_change_end", {"p_token_hash": bad_tok, "p_id": str(uuid.uuid4()), "p_ends_at": iso(now + timedelta(hours=2))}),
            ("web_cancel", {"p_token_hash": bad_tok, "p_id": str(uuid.uuid4())}),
            ("web_free_seat", {"p_token_hash": bad_tok, "p_machine": "pc", "p_resource": "swb"}),
            ("op_cancel", {"p_token_hash": bad_tok, "p_id": str(uuid.uuid4()), "p_reason": "x"}),
            ("op_set_open", {"p_token_hash": bad_tok, "p_machine": "pc", "p_open": False, "p_reason": "x"}),
            ("op_set_resource", {"p_token_hash": bad_tok, "p_machine": "pc", "p_resource": "swb", "p_capacity": 1, "p_per_reservation": 1}),
        ):
            with self.subTest(case="bad_session", fn=fn):
                status, body = rpc(self.stack, fn, self.web, args)
                self.assertEqual((status, body["code"]), (403, "42501"))

        # Regular member calling op_* -> 403 / 42501.
        for fn, args in (
            ("op_cancel", {"p_token_hash": m1_tok, "p_id": str(uuid.uuid4()), "p_reason": "x"}),
            ("op_set_open", {"p_token_hash": m1_tok, "p_machine": "pc", "p_open": False, "p_reason": "x"}),
            ("op_set_resource", {"p_token_hash": m1_tok, "p_machine": "pc", "p_resource": "swb", "p_capacity": 1, "p_per_reservation": 1}),
        ):
            with self.subTest(case="non_operator", fn=fn):
                status, body = rpc(self.stack, fn, self.web, args)
                self.assertEqual((status, body["code"]), (403, "42501"))

    def test_web_reserve_results_idempotency_clamping_and_waiting_limit(self):
        self.make_member("U0M01", "m1@example.com", "Member One", "ssc01", session_seed="m1")
        self.make_member("U0M02", "m2@example.com", "Member Two", "ssc02", session_seed="m2")
        self.make_member("U0NOACC", "noacc@example.com", "No Account", None, session_seed="noacc")
        now = self.db_now()
        t1 = now + timedelta(hours=2)
        t2 = now + timedelta(hours=5)

        # no_account
        st, body = rpc(self.stack, "web_reserve", self.web, {
            "p_token_hash": digest("noacc"), "p_id": str(uuid.uuid4()), "p_machine": "pc",
            "p_starts_at": iso(t1), "p_ends_at": iso(t2), "p_amounts": {"swb": 1},
        })
        self.assertEqual((st, body), (200, {"result": "no_account"}))

        # not_found machine
        st, body = rpc(self.stack, "web_reserve", self.web, {
            "p_token_hash": digest("m1"), "p_id": str(uuid.uuid4()), "p_machine": "missing",
            "p_starts_at": iso(t1), "p_ends_at": iso(t2), "p_amounts": {"swb": 1},
        })
        self.assertEqual((st, body), (200, {"result": "not_found"}))

        # bad_time (end <= start, already ended, infinity, year >= 10000)
        for s_dt, e_dt in (
            (iso(t2), iso(t1)),
            (iso(t1), iso(t1)),
            (iso(now - timedelta(hours=2)), iso(now - timedelta(hours=1))),
            (iso(t1), "infinity"),
            ("-infinity", iso(t2)),
            (iso(t1), "20000-01-01T00:00:00Z"),
            (iso(t1), "10000-01-01T00:00:00Z"),
        ):
            st, body = rpc(self.stack, "web_reserve", self.web, {
                "p_token_hash": digest("m1"), "p_id": str(uuid.uuid4()), "p_machine": "pc",
                "p_starts_at": s_dt, "p_ends_at": e_dt, "p_amounts": {"swb": 1},
            })
            self.assertEqual((st, body), (200, {"result": "bad_time"}), (s_dt, e_dt))

        # Table CHECK constraints also block infinity / year >= 10000 even on direct SQL writes,
        # and web_machines rejects non-finite windows with bad_time.
        self.assertEqual(rpc(self.stack, "web_machines", self.web, {
            "p_token_hash": digest("m1"), "p_from": iso(now), "p_to": "infinity",
        })[1], {"result": "bad_time"})
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            mid = conn.execute("select id from ssc.members where linux_account = 'ssc01'").fetchone()[0]
            for bad_end in ("infinity", "10000-01-01T00:00:00Z"):
                with self.assertRaises(psycopg.errors.CheckViolation):
                    conn.execute(
                        "insert into ssc.reservations (id, machine_id, member_id, starts_at, ends_at) "
                        "values (%s::uuid, 'pc', %s, %s, %s::timestamptz)",
                        (str(uuid.uuid4()), mid, now, bad_end),
                    )

        # out_of_range (unknown resource, > per_reservation, 0, non-int, empty)
        for bad_amounts, want_res in (
            ({"bogus": 1}, "bogus"),
            ({"swb": 2}, "swb"),
            ({"ram_gib": 37}, "ram_gib"),
            ({"swb": 0}, "swb"),
            ({"swb": 1.5}, "swb"),
            ({}, None),
        ):
            st, body = rpc(self.stack, "web_reserve", self.web, {
                "p_token_hash": digest("m1"), "p_id": str(uuid.uuid4()), "p_machine": "pc",
                "p_starts_at": iso(t1), "p_ends_at": iso(t2), "p_amounts": bad_amounts,
            })
            self.assertEqual((st, body), (200, {"result": "out_of_range", "resource": want_res}))

        # Clamped immediate booking (starts_at < now) + idempotent retry returns unchanged!
        imm_id = str(uuid.uuid4())
        past_start = now - timedelta(minutes=10)
        imm_end = now + timedelta(hours=1)
        st, body = rpc(self.stack, "web_reserve", self.web, {
            "p_token_hash": digest("m1"), "p_id": imm_id, "p_machine": "pc",
            "p_starts_at": iso(past_start), "p_ends_at": iso(imm_end),
            "p_amounts": {"sde": 1, "ram_gib": 8},
        })
        self.assertEqual((st, body), (200, {"result": "booked"}))
        # Retry with the exact same clamped past_start after time advances -> unchanged.
        st, body = rpc(self.stack, "web_reserve", self.web, {
            "p_token_hash": digest("m1"), "p_id": imm_id, "p_machine": "pc",
            "p_starts_at": iso(past_start), "p_ends_at": iso(imm_end),
            "p_amounts": {"sde": 1, "ram_gib": 8},
        })
        self.assertEqual((st, body), (200, {"result": "unchanged"}))
        # Different amounts with same p_id -> id_taken.
        st, body = rpc(self.stack, "web_reserve", self.web, {
            "p_token_hash": digest("m1"), "p_id": imm_id, "p_machine": "pc",
            "p_starts_at": iso(past_start), "p_ends_at": iso(imm_end),
            "p_amounts": {"sde": 1, "ram_gib": 16},
        })
        self.assertEqual((st, body), (200, {"result": "id_taken"}))
        # Another member reusing same p_id -> id_taken.
        st, body = rpc(self.stack, "web_reserve", self.web, {
            "p_token_hash": digest("m2"), "p_id": imm_id, "p_machine": "pc",
            "p_starts_at": iso(past_start), "p_ends_at": iso(imm_end),
            "p_amounts": {"sde": 1, "ram_gib": 8},
        })
        self.assertEqual((st, body), (200, {"result": "id_taken"}))

        # Waiting limit: m1 already has 1 in-progress (does NOT count toward my_waiting_max=2).
        # m1 can book 2 future (waiting) reservations; a 3rd waiting reservation returns too_many.
        fut1 = str(uuid.uuid4())
        fut2 = str(uuid.uuid4())
        st, body = rpc(self.stack, "web_reserve", self.web, {
            "p_token_hash": digest("m1"), "p_id": fut1, "p_machine": "pc",
            "p_starts_at": iso(now + timedelta(days=1)), "p_ends_at": iso(now + timedelta(days=3)),
            "p_amounts": {"swb": 1, "ram_gib": 16},
        })
        self.assertEqual((st, body), (200, {"result": "booked"}))
        # Retry fut1 -> unchanged.
        st, body = rpc(self.stack, "web_reserve", self.web, {
            "p_token_hash": digest("m1"), "p_id": fut1, "p_machine": "pc",
            "p_starts_at": iso(now + timedelta(days=1)), "p_ends_at": iso(now + timedelta(days=3)),
            "p_amounts": {"swb": 1, "ram_gib": 16},
        })
        self.assertEqual((st, body), (200, {"result": "unchanged"}))
        # 2nd waiting reservation (2 months out -> beyond a 2-week window, verifies my_reservations!).
        st, body = rpc(self.stack, "web_reserve", self.web, {
            "p_token_hash": digest("m1"), "p_id": fut2, "p_machine": "pc",
            "p_starts_at": iso(now + timedelta(days=60)), "p_ends_at": iso(now + timedelta(days=62)),
            "p_amounts": {"ram_gib": 16},
        })
        self.assertEqual((st, body), (200, {"result": "booked"}))
        # 3rd waiting reservation -> too_many.
        st, body = rpc(self.stack, "web_reserve", self.web, {
            "p_token_hash": digest("m1"), "p_id": str(uuid.uuid4()), "p_machine": "pc",
            "p_starts_at": iso(now + timedelta(days=70)), "p_ends_at": iso(now + timedelta(days=71)),
            "p_amounts": {"ram_gib": 8},
        })
        self.assertEqual((st, body), (200, {"result": "too_many"}))

        # Verify web_machines includes the 60-day-out booking in my_reservations even on a 14-day window!
        st, view = rpc(self.stack, "web_machines", self.web, {
            "p_token_hash": digest("m1"),
            "p_from": iso(now - timedelta(hours=1)),
            "p_to": iso(now + timedelta(days=14)),
        })
        self.assertEqual(st, 200)
        self.assertEqual(view["result"], "ok")
        self.assertEqual(view["my_waiting"], 2)
        self.assertEqual(view["my_waiting_max"], 2)
        my_ids = [r["id"] for r in view["my_reservations"]]
        self.assertEqual(my_ids, [imm_id, fut1, fut2])
        win_ids = [r["id"] for r in view["machines"][0]["reservations"]]
        self.assertEqual(win_ids, [imm_id, fut1])  # fut2 is outside 14-day calendar window

        # Shortage check from m2 overlapping fut1 on swb -> reports exact at = fut1.starts_at, missing = 1.
        st, short = rpc(self.stack, "web_reserve", self.web, {
            "p_token_hash": digest("m2"), "p_id": str(uuid.uuid4()), "p_machine": "pc",
            "p_starts_at": iso(now + timedelta(hours=20)), "p_ends_at": iso(now + timedelta(days=2)),
            "p_amounts": {"swb": 1, "ram_gib": 16},
        })
        self.assertEqual(st, 200)
        self.assertEqual(short["result"], "short")
        self.assertEqual(short["resource"], "swb")
        self.assertEqual(short["missing"], 1)
        self.assertEqual(parse_ts(short["at"]), parse_ts(view["my_reservations"][1]["starts_at"]))

    def test_change_end_cancel_operator_controls_and_privacy_masking(self):
        self.make_member("U0OP01", "op@example.com", "Operator One", "ssc01", role="operator", session_seed="op")
        self.make_member("U0M02", "m2@example.com", "Secret Member Name", "ssc02", session_seed="m2")
        self.make_member("U0M03", "m3@example.com", "Third Member", "ssc03", session_seed="m3")
        now = self.db_now()

        # m2 books an immediate reservation and a future reservation.
        imm_id = str(uuid.uuid4())
        fut_id = str(uuid.uuid4())
        self.assertEqual(rpc(self.stack, "web_reserve", self.web, {
            "p_token_hash": digest("m2"), "p_id": imm_id, "p_machine": "pc",
            "p_starts_at": iso(now - timedelta(minutes=5)), "p_ends_at": iso(now + timedelta(hours=2)),
            "p_amounts": {"swb": 1, "ram_gib": 20},
        })[1]["result"], "booked")
        self.assertEqual(rpc(self.stack, "web_reserve", self.web, {
            "p_token_hash": digest("m2"), "p_id": fut_id, "p_machine": "pc",
            "p_starts_at": iso(now + timedelta(hours=4)), "p_ends_at": iso(now + timedelta(hours=6)),
            "p_amounts": {"ram_gib": 20},
        })[1]["result"], "booked")
        # m3 books [now+5h, now+7h) with ram_gib=16 (fits: 20+16=36).
        m3_id = str(uuid.uuid4())
        self.assertEqual(rpc(self.stack, "web_reserve", self.web, {
            "p_token_hash": digest("m3"), "p_id": m3_id, "p_machine": "pc",
            "p_starts_at": iso(now + timedelta(hours=5)), "p_ends_at": iso(now + timedelta(hours=7)),
            "p_amounts": {"ram_gib": 16},
        })[1]["result"], "booked")

        # Privacy masking: m3 sees m2's reservations with mine=False and name=None; operator sees real names.
        m3_view = rpc(self.stack, "web_machines", self.web, {
            "p_token_hash": digest("m3"), "p_from": iso(now - timedelta(hours=1)), "p_to": iso(now + timedelta(hours=10)),
        })[1]
        for r in m3_view["machines"][0]["reservations"]:
            if r["id"] == m3_id:
                self.assertTrue(r["mine"])
                self.assertEqual(r["name"], "Third Member")
            else:
                self.assertFalse(r["mine"])
                self.assertIsNone(r["name"])
        self.assertNotIn("Secret Member Name", json.dumps(m3_view))

        op_view = rpc(self.stack, "web_machines", self.web, {
            "p_token_hash": digest("op"), "p_from": iso(now - timedelta(hours=1)), "p_to": iso(now + timedelta(hours=10)),
        })[1]
        names_by_id = {r["id"]: r["name"] for r in op_view["machines"][0]["reservations"]}
        self.assertEqual(names_by_id[imm_id], "Secret Member Name")
        self.assertEqual(names_by_id[m3_id], "Third Member")

        # m3 cannot cancel or change m2's reservation -> not_found.
        self.assertEqual(rpc(self.stack, "web_cancel", self.web, {
            "p_token_hash": digest("m3"), "p_id": fut_id,
        })[1], {"result": "not_found"})
        self.assertEqual(rpc(self.stack, "web_change_end", self.web, {
            "p_token_hash": digest("m3"), "p_id": fut_id, "p_ends_at": iso(now + timedelta(hours=5)),
        })[1], {"result": "not_found"})

        # m2 cannot cancel already-started imm_id -> started.
        self.assertEqual(rpc(self.stack, "web_cancel", self.web, {
            "p_token_hash": digest("m2"), "p_id": imm_id,
        })[1], {"result": "started"})

        # m2 extending imm_id past now+4h fails with short on ram_gib (20+20 > 36 at now+4h).
        ext_short = rpc(self.stack, "web_change_end", self.web, {
            "p_token_hash": digest("m2"), "p_id": imm_id, "p_ends_at": iso(now + timedelta(hours=4, minutes=30)),
        })[1]
        self.assertEqual(ext_short["result"], "short")
        self.assertEqual(ext_short["resource"], "ram_gib")
        self.assertEqual(ext_short["missing"], 4)

        # m2 shortening future booking before its start, or extending to infinity / year 20000 -> bad_time.
        for bad_end in (iso(now + timedelta(hours=3)), "infinity", "-infinity", "20000-01-01T00:00:00Z"):
            self.assertEqual(rpc(self.stack, "web_change_end", self.web, {
                "p_token_hash": digest("m2"), "p_id": fut_id, "p_ends_at": bad_end,
            })[1], {"result": "bad_time"}, bad_end)

        # Operator closes machine: reason_required on empty reason, updated on real reason, unchanged on repeat.
        self.assertEqual(rpc(self.stack, "op_set_open", self.web, {
            "p_token_hash": digest("op"), "p_machine": "pc", "p_open": False, "p_reason": "   ",
        })[1], {"result": "reason_required"})
        self.assertEqual(rpc(self.stack, "op_set_open", self.web, {
            "p_token_hash": digest("op"), "p_machine": "pc", "p_open": False, "p_reason": "maintenance",
        })[1], {"result": "updated"})
        self.assertEqual(rpc(self.stack, "op_set_open", self.web, {
            "p_token_hash": digest("op"), "p_machine": "pc", "p_open": False, "p_reason": "maintenance",
        })[1], {"result": "unchanged"})

        # New reserve and extension are blocked by closed, but ending imm_id early STILL succeeds!
        self.assertEqual(rpc(self.stack, "web_reserve", self.web, {
            "p_token_hash": digest("m3"), "p_id": str(uuid.uuid4()), "p_machine": "pc",
            "p_starts_at": iso(now + timedelta(hours=8)), "p_ends_at": iso(now + timedelta(hours=9)),
            "p_amounts": {"swb": 1},
        })[1], {"result": "closed", "reason": "maintenance"})
        self.assertEqual(rpc(self.stack, "web_change_end", self.web, {
            "p_token_hash": digest("m2"), "p_id": imm_id, "p_ends_at": iso(now + timedelta(hours=3)),
        })[1], {"result": "closed", "reason": "maintenance"})
        # Early finish ("now or earlier") succeeds even while closed, and subsequent call returns finished.
        self.assertEqual(rpc(self.stack, "web_change_end", self.web, {
            "p_token_hash": digest("m2"), "p_id": imm_id, "p_ends_at": iso(now - timedelta(minutes=1)),
        })[1], {"result": "changed"})
        self.assertEqual(rpc(self.stack, "web_change_end", self.web, {
            "p_token_hash": digest("m2"), "p_id": imm_id, "p_ends_at": iso(now),
        })[1], {"result": "finished"})
        self.assertEqual(rpc(self.stack, "web_cancel", self.web, {
            "p_token_hash": digest("m2"), "p_id": imm_id,
        })[1], {"result": "finished"})

        # Re-open machine.
        self.assertEqual(rpc(self.stack, "op_set_open", self.web, {
            "p_token_hash": digest("op"), "p_machine": "pc", "p_open": True, "p_reason": None,
        })[1], {"result": "updated"})

        # Lowering ONLY per_reservation while capacity still fits existing bookings -> over MUST be empty!
        res_per_only = rpc(self.stack, "op_set_resource", self.web, {
            "p_token_hash": digest("op"), "p_machine": "pc", "p_resource": "ram_gib",
            "p_capacity": 36, "p_per_reservation": 12,
        })[1]
        self.assertEqual(res_per_only, {"result": "updated", "over": []})

        # Operator lowers ram_gib capacity from 36 to 24: fut_id (20) + m3_id (16) = 36 > 24 in [5h, 6h)
        # -> both appear in `over`, neither is auto-cancelled!
        self.assertEqual(rpc(self.stack, "op_set_resource", self.web, {
            "p_token_hash": digest("op"), "p_machine": "pc", "p_resource": "ram_gib",
            "p_capacity": 10, "p_per_reservation": 12,
        })[1], {"result": "out_of_range"})
        res_upd = rpc(self.stack, "op_set_resource", self.web, {
            "p_token_hash": digest("op"), "p_machine": "pc", "p_resource": "ram_gib",
            "p_capacity": 24, "p_per_reservation": 24,
        })[1]
        self.assertEqual(res_upd["result"], "updated")
        self.assertEqual([o["id"] for o in res_upd["over"]], [fut_id, m3_id])
        self.assertEqual({o["resource"] for o in res_upd["over"]}, {"ram_gib"})
        self.assertEqual(rpc(self.stack, "op_set_resource", self.web, {
            "p_token_hash": digest("op"), "p_machine": "pc", "p_resource": "ram_gib",
            "p_capacity": 24, "p_per_reservation": 24,
        })[1], {"result": "unchanged"})

        # Operator cancels fut_id with reason (and retries -> unchanged).
        self.assertEqual(rpc(self.stack, "op_cancel", self.web, {
            "p_token_hash": digest("op"), "p_id": fut_id, "p_reason": "",
        })[1], {"result": "reason_required"})
        self.assertEqual(rpc(self.stack, "op_cancel", self.web, {
            "p_token_hash": digest("op"), "p_id": fut_id, "p_reason": "capacity lowered",
        })[1], {"result": "cancelled"})
        self.assertEqual(rpc(self.stack, "op_cancel", self.web, {
            "p_token_hash": digest("op"), "p_id": fut_id, "p_reason": "capacity lowered",
        })[1], {"result": "unchanged"})

        # m3 cancels own future booking + retries -> unchanged.
        self.assertEqual(rpc(self.stack, "web_cancel", self.web, {
            "p_token_hash": digest("m3"), "p_id": m3_id,
        })[1], {"result": "cancelled"})
        self.assertEqual(rpc(self.stack, "web_cancel", self.web, {
            "p_token_hash": digest("m3"), "p_id": m3_id,
        })[1], {"result": "unchanged"})

    def test_seat_freeing_priority_multi_seat_admin_and_tcad_sync(self):
        self.make_member("U0OP01", "op@example.com", "Op User", "ssc01", role="operator", session_seed="op")
        self.make_member("U0M02", "m2@example.com", "Member Two", "ssc02", session_seed="m2")
        self.make_member("U0M03", "m3@example.com", "Member Three", "ssc03", session_seed="m3")
        self.make_member("U0M04", "m4@example.com", "Member Four", "ssc04", session_seed="m4")
        now = self.db_now()

        # Before any tcad_sync -> no_news, not_a_window, not_found.
        self.assertEqual(rpc(self.stack, "web_free_seat", self.web, {
            "p_token_hash": digest("m2"), "p_machine": "missing", "p_resource": "swb",
        })[1], {"result": "not_found"})
        self.assertEqual(rpc(self.stack, "web_free_seat", self.web, {
            "p_token_hash": digest("m2"), "p_machine": "pc", "p_resource": "missing",
        })[1], {"result": "not_found"})
        self.assertEqual(rpc(self.stack, "web_free_seat", self.web, {
            "p_token_hash": digest("m2"), "p_machine": "pc", "p_resource": "sdevice",
        })[1], {"result": "not_a_window"})
        self.assertEqual(rpc(self.stack, "web_free_seat", self.web, {
            "p_token_hash": digest("m2"), "p_machine": "pc", "p_resource": "swb",
        })[1], {"result": "no_news"})

        # Stale state (> 5 min old) -> no_news and web_machines can_free=False.
        stale_sample = {
            "taken_at": iso(now - timedelta(minutes=6)),
            "cpu_percent": 5.0, "ram_used_gib": 4.0, "ram_total_gib": 60, "disk_free_gib": 300,
            "accounts": [],
            "seats": [{
                "resource": "swb", "linux_account": "ssc-admin",
                "since": iso(now - timedelta(hours=43)), "last_used_at": iso(now - timedelta(hours=43)),
            }],
            "orders": [],
        }
        st, sync_stale = rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": stale_sample})
        self.assertEqual((st, sync_stale["result"]), (200, "ok"))
        self.assertEqual(rpc(self.stack, "web_free_seat", self.web, {
            "p_token_hash": digest("m2"), "p_machine": "pc", "p_resource": "swb",
        })[1], {"result": "no_news"})
        m2_stale_view = rpc(self.stack, "web_machines", self.web, {
            "p_token_hash": digest("m2"), "p_from": iso(now), "p_to": iso(now + timedelta(hours=1)),
        })[1]
        seat0 = m2_stale_view["machines"][0]["state"]["seats"][0]
        self.assertFalse(seat0["can_free"])
        self.assertIsNone(seat0["why"])
        self.assertIsNone(seat0["holder_name"])  # non-operator never sees even admin account name

        # Multi-seat sde (capacity 3): only 2 seats used (even idle 5h) -> free, can_free=False!
        # Also test swb held by unknown admin account idle 43h + sde with 2/3 seats used.
        sample_partial = {
            "taken_at": iso(now - timedelta(seconds=10)),
            "cpu_percent": 12.5, "ram_used_gib": 9.1, "ram_total_gib": 60, "disk_free_gib": 300,
            "accounts": [{"linux_account": "ssc-admin", "cpu_percent": 0.1, "ram_gib": 0.5}],
            "seats": [
                {"resource": "swb", "linux_account": "ssc-admin",
                 "since": iso(now - timedelta(hours=43)), "last_used_at": iso(now - timedelta(hours=43))},
                {"resource": "sde", "linux_account": "ssc03",
                 "since": iso(now - timedelta(hours=5)), "last_used_at": iso(now - timedelta(hours=5))},
                {"resource": "sde", "linux_account": "ssc04",
                 "since": iso(now - timedelta(hours=4)), "last_used_at": iso(now - timedelta(hours=4))},
            ],
            "orders": [],
        }
        self.assertEqual(rpc(self.stack, "tcad_sync", self.tcad, {
            "p_machine": "pc", "p_sample": sample_partial,
        })[1]["result"], "ok")

        # sde has 2/3 used -> free even though both holders are idle > 3h!
        self.assertEqual(rpc(self.stack, "web_free_seat", self.web, {
            "p_token_hash": digest("m2"), "p_machine": "pc", "p_resource": "sde",
        })[1], {"result": "free"})

        # m2 books swb right now -> both my_time and idle apply on swb (held by ssc-admin); my_time MUST win!
        swb_res_id = str(uuid.uuid4())
        self.assertEqual(rpc(self.stack, "web_reserve", self.web, {
            "p_token_hash": digest("m2"), "p_id": swb_res_id, "p_machine": "pc",
            "p_starts_at": iso(now - timedelta(minutes=1)), "p_ends_at": iso(now + timedelta(hours=2)),
            "p_amounts": {"swb": 1},
        })[1]["result"], "booked")

        # Operator sees admin account name in holder_name; m2 sees holder_name=None, can_free=True, why=my_time.
        op_view = rpc(self.stack, "web_machines", self.web, {
            "p_token_hash": digest("op"), "p_from": iso(now), "p_to": iso(now + timedelta(hours=2)),
        })[1]
        self.assertEqual(op_view["machines"][0]["state"]["seats"][0]["holder_name"], "ssc-admin")

        m2_view = rpc(self.stack, "web_machines", self.web, {
            "p_token_hash": digest("m2"), "p_from": iso(now), "p_to": iso(now + timedelta(hours=2)),
        })[1]
        swb_seat = [s for s in m2_view["machines"][0]["state"]["seats"] if s["resource"] == "swb"][0]
        self.assertEqual((swb_seat["can_free"], swb_seat["why"], swb_seat["holder_name"]), (True, "my_time", None))
        sde_seats = [s for s in m2_view["machines"][0]["state"]["seats"] if s["resource"] == "sde"]
        self.assertTrue(all(not s["can_free"] and s["why"] is None for s in sde_seats))

        # Order freeing swb -> ordered (closes_at=None), repeat -> already_ordered.
        ord1 = rpc(self.stack, "web_free_seat", self.web, {
            "p_token_hash": digest("m2"), "p_machine": "pc", "p_resource": "swb",
        })[1]
        self.assertEqual(ord1, {"result": "ordered", "closes_at": None})
        ord1_dup = rpc(self.stack, "web_free_seat", self.web, {
            "p_token_hash": digest("m2"), "p_machine": "pc", "p_resource": "swb",
        })[1]
        self.assertEqual(ord1_dup, {"result": "already_ordered", "closes_at": None})

        # tcad_sync returns the open order with state='ordered', closes_at=None, why='my_time'.
        sync1 = rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": sample_partial})[1]
        self.assertEqual(len(sync1["orders"]), 1)
        order_id = sync1["orders"][0]["id"]
        self.assertEqual(sync1["orders"][0]["linux_account"], "ssc-admin")
        self.assertEqual(sync1["orders"][0]["why"], "my_time")
        self.assertEqual(sync1["orders"][0]["state"], "ordered")
        self.assertIsNone(sync1["orders"][0]["closes_at"])
        # Idempotent replay of exact same sample -> identical response and no duplicate samples/events.
        with psycopg.connect(self.stack.owner_url) as conn:
            samples_before = conn.execute("select count(*) from ssc.machine_samples").fetchone()[0]
            events_before = conn.execute("select count(*) from ssc.reservation_events").fetchone()[0]
        sync1_again = rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": sample_partial})[1]
        self.assertEqual(sync1_again["orders"], sync1["orders"])
        self.assertEqual(sync1_again["reservations"], sync1["reservations"])
        with psycopg.connect(self.stack.owner_url) as conn:
            self.assertEqual(conn.execute("select count(*) from ssc.machine_samples").fetchone()[0], samples_before)
            self.assertEqual(conn.execute("select count(*) from ssc.reservation_events").fetchone()[0], events_before)

        # Agent attempts 'withdrawn' on why='my_time' -> MUST BE IGNORED (order stays open)!
        closes_at = now + timedelta(minutes=10)
        sample_warned = dict(sample_partial, taken_at=iso(now), orders=[
            {"id": order_id, "state": "warned", "at": iso(now), "closes_at": iso(closes_at)},
        ])
        sync_w = rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": sample_warned})[1]
        self.assertEqual(sync_w["orders"][0]["state"], "warned")
        self.assertEqual(parse_ts(sync_w["orders"][0]["closes_at"]), closes_at)

        sample_bad_withdraw = dict(sample_partial, taken_at=iso(now + timedelta(seconds=10)), orders=[
            {"id": order_id, "state": "withdrawn", "at": iso(now + timedelta(seconds=10)), "closes_at": None},
        ])
        sync_bw = rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": sample_bad_withdraw})[1]
        self.assertEqual(len(sync_bw["orders"]), 1)
        self.assertEqual(sync_bw["orders"][0]["state"], "warned")

        # Agent reports 'closed' -> order disappears from open orders.
        sample_closed = dict(sample_partial, taken_at=iso(now + timedelta(seconds=20)), orders=[
            {"id": order_id, "state": "closed", "at": iso(now + timedelta(seconds=20)), "closes_at": None},
        ])
        sync_cl = rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": sample_closed})[1]
        self.assertEqual(sync_cl["orders"], [])

        # Now test multi-seat sde (all 3 seats full):
        # ssc01 (reserved, idle 5h), ssc03 (NOT reserved, idle 20m), ssc04 (NOT reserved, idle 4h).
        # m2 has sde reservation -> my_time selects oldest UNRESERVED (ssc04, idle 4h), NOT ssc01!
        # Also test that freeing ssc01 later via idle does NOT shorten ssc01's reservation!
        op_sde_id = str(uuid.uuid4())
        m2_sde_id = str(uuid.uuid4())
        self.assertEqual(rpc(self.stack, "tcad_reserve", self.tcad, {
            "p_linux_account": "ssc01", "p_id": op_sde_id, "p_machine": "pc",
            "p_starts_at": iso(now - timedelta(minutes=1)), "p_ends_at": iso(now + timedelta(hours=3)),
            "p_amounts": {"sde": 1},
        })[1]["result"], "booked")
        self.assertEqual(rpc(self.stack, "tcad_reserve", self.tcad, {
            "p_linux_account": "ssc02", "p_id": m2_sde_id, "p_machine": "pc",
            "p_starts_at": iso(now - timedelta(minutes=1)), "p_ends_at": iso(now + timedelta(hours=3)),
            "p_amounts": {"sde": 1},
        })[1]["result"], "booked")
        sample_full_sde = {
            "taken_at": iso(now + timedelta(seconds=30)),
            "cpu_percent": 15.0, "ram_used_gib": 10.0, "ram_total_gib": 60, "disk_free_gib": 300,
            "accounts": [],
            "seats": [
                {"resource": "sde", "linux_account": "ssc01",
                 "since": iso(now - timedelta(hours=5)), "last_used_at": iso(now - timedelta(hours=5))},
                {"resource": "sde", "linux_account": "ssc03",
                 "since": iso(now - timedelta(minutes=20)), "last_used_at": iso(now - timedelta(minutes=20))},
                {"resource": "sde", "linux_account": "ssc04",
                 "since": iso(now - timedelta(hours=4)), "last_used_at": iso(now - timedelta(hours=4))},
            ],
            "orders": [],
        }
        rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": sample_full_sde})
        self.assertEqual(rpc(self.stack, "tcad_free_seat", self.tcad, {
            "p_linux_account": "ssc02", "p_machine": "pc", "p_resource": "sde",
        })[1]["result"], "ordered")
        sync_sde = rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": sample_full_sde})[1]
        self.assertEqual(sync_sde["orders"][0]["linux_account"], "ssc04")
        self.assertEqual(sync_sde["orders"][0]["why"], "my_time")

        # Now m3 (no sde reservation) clicks free on sde when ssc04 left and ssc01 (reserved, idle 5h) +
        # ssc02 (reserved, active) + ssc03 (unreserved, active) hold all 3 seats -> idle picks ssc01!
        sample_idle_sde = dict(sample_full_sde, taken_at=iso(now + timedelta(seconds=40)), seats=[
            {"resource": "sde", "linux_account": "ssc01",
             "since": iso(now - timedelta(hours=5)), "last_used_at": iso(now - timedelta(hours=5))},
            {"resource": "sde", "linux_account": "ssc02",
             "since": iso(now - timedelta(minutes=10)), "last_used_at": iso(now - timedelta(minutes=10))},
            {"resource": "sde", "linux_account": "ssc03",
             "since": iso(now - timedelta(minutes=20)), "last_used_at": iso(now - timedelta(minutes=20))},
        ], orders=[{"id": sync_sde["orders"][0]["id"], "state": "gone", "at": iso(now + timedelta(seconds=40))}])
        rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": sample_idle_sde})
        # ssc01 cannot free its own idle seat!
        self.assertEqual(rpc(self.stack, "tcad_free_seat", self.tcad, {
            "p_linux_account": "ssc01", "p_machine": "pc", "p_resource": "sde",
        })[1]["result"], "not_allowed")
        # ssc03 (no reservation) frees ssc01 via idle; withdrawn IS accepted for idle; ssc01's reservation stays!
        self.assertEqual(rpc(self.stack, "tcad_free_seat", self.tcad, {
            "p_linux_account": "ssc03", "p_machine": "pc", "p_resource": "sde",
        })[1]["result"], "ordered")
        sync_idle = rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": sample_idle_sde})[1]
        idle_ord = sync_idle["orders"][0]
        self.assertEqual((idle_ord["linux_account"], idle_ord["why"]), ("ssc01", "idle"))
        sample_withdrawn = dict(sample_idle_sde, taken_at=iso(now + timedelta(seconds=50)), orders=[
            {"id": idle_ord["id"], "state": "withdrawn", "at": iso(now + timedelta(seconds=50))},
        ])
        sync_wd = rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": sample_withdrawn})[1]
        self.assertEqual(sync_wd["orders"], [])
        # ssc01's reservation is still intact with unchanged ends_at.
        op_res = rpc(self.stack, "ax_my_reservations", self.ax, {"p_linux_account": "ssc01"})[1]
        self.assertEqual([r["id"] for r in op_res["reservations"]], [op_sde_id])
        self.assertEqual(parse_ts(op_res["reservations"][0]["ends_at"]), now + timedelta(hours=3))

        # 30-day sample pruning, 1-minute sample throttling, out-of-order stale sample protection,
        # and boundary validation (22023) inside tcad_sync.
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            conn.execute("truncate ssc.machine_samples restart identity")
            conn.execute(
                "insert into ssc.machine_samples (machine_id, sampled_at, cpu_percent, ram_used_gib, "
                "ram_total_gib, disk_free_gib) values ('pc', now() - interval '31 days', 1, 1, 60, 100)"
            )
        t_base = now + timedelta(seconds=60)
        rpc(self.stack, "tcad_sync", self.tcad, {
            "p_machine": "pc",
            "p_sample": dict(sample_idle_sde, taken_at=iso(t_base), cpu_percent=42.0, orders=[]),
        })
        # 30s later -> throttled (no new machine_samples row), but machine_state updates.
        rpc(self.stack, "tcad_sync", self.tcad, {
            "p_machine": "pc",
            "p_sample": dict(sample_idle_sde, taken_at=iso(t_base + timedelta(seconds=30)), cpu_percent=55.0, orders=[]),
        })
        # 60s later -> recorded as a 2nd machine_samples row.
        rpc(self.stack, "tcad_sync", self.tcad, {
            "p_machine": "pc",
            "p_sample": dict(sample_idle_sde, taken_at=iso(t_base + timedelta(seconds=60)), cpu_percent=66.0, orders=[]),
        })
        # Out-of-order older sample (t_base - 10s) must NOT overwrite newer machine_state (66.0).
        rpc(self.stack, "tcad_sync", self.tcad, {
            "p_machine": "pc",
            "p_sample": dict(sample_idle_sde, taken_at=iso(t_base - timedelta(seconds=10)), cpu_percent=1.0, orders=[]),
        })
        with psycopg.connect(self.stack.owner_url) as conn:
            old_left = conn.execute(
                "select count(*) from ssc.machine_samples where sampled_at < now() - interval '30 days'"
            ).fetchone()[0]
            sample_count = conn.execute("select count(*) from ssc.machine_samples").fetchone()[0]
            latest_cpu = float(conn.execute(
                "select cpu_percent from ssc.machine_state where machine_id = 'pc'"
            ).fetchone()[0])
        self.assertEqual(old_left, 0)
        self.assertEqual(sample_count, 2)
        self.assertEqual(latest_cpu, 66.0)

        # Boundary validation on malformed tcad_sync payloads -> 400 / 22023.
        for bad_sample in (
            # Negative / non-numeric metrics
            {"taken_at": iso(t_base), "cpu_percent": -1, "ram_used_gib": 1, "ram_total_gib": 60, "disk_free_gib": 100, "accounts": [], "seats": []},
            {"taken_at": iso(t_base), "cpu_percent": "NaN", "ram_used_gib": 1, "ram_total_gib": 60, "disk_free_gib": 100, "accounts": [], "seats": []},
            # Missing required accounts / seats (only orders is optional)
            {"taken_at": iso(now), "cpu_percent": 1, "ram_used_gib": 1, "ram_total_gib": 60, "disk_free_gib": 100, "seats": []},
            {"taken_at": iso(now), "cpu_percent": 1, "ram_used_gib": 1, "ram_total_gib": 60, "disk_free_gib": 100, "accounts": []},
            {"taken_at": iso(now), "cpu_percent": 1, "ram_used_gib": 1, "ram_total_gib": 60, "disk_free_gib": 100, "accounts": [], "seats": None},
            # Future (> 5 min), infinity, and timezone-less taken_at
            {"taken_at": iso(now + timedelta(hours=9)), "cpu_percent": 1, "ram_used_gib": 1, "ram_total_gib": 60, "disk_free_gib": 100, "accounts": [], "seats": []},
            {"taken_at": "infinity", "cpu_percent": 1, "ram_used_gib": 1, "ram_total_gib": 60, "disk_free_gib": 100, "accounts": [], "seats": []},
            {"taken_at": "2026-12-28T05:20:00", "cpu_percent": 1, "ram_used_gib": 1, "ram_total_gib": 60, "disk_free_gib": 100, "accounts": [], "seats": []},
            # Missing / infinity / future / timezone-less seat.last_used_at or seat.since
            {"taken_at": iso(now), "cpu_percent": 1, "ram_used_gib": 1, "ram_total_gib": 60, "disk_free_gib": 100, "accounts": [],
             "seats": [{"resource": "swb", "linux_account": "ssc01", "since": iso(now - timedelta(hours=1))}]},
            {"taken_at": iso(now), "cpu_percent": 1, "ram_used_gib": 1, "ram_total_gib": 60, "disk_free_gib": 100, "accounts": [],
             "seats": [{"resource": "swb", "linux_account": "ssc01", "since": iso(now - timedelta(hours=1)), "last_used_at": "infinity"}]},
            {"taken_at": iso(now), "cpu_percent": 1, "ram_used_gib": 1, "ram_total_gib": 60, "disk_free_gib": 100, "accounts": [],
             "seats": [{"resource": "swb", "linux_account": "ssc01", "since": iso(now - timedelta(hours=1)), "last_used_at": "2026-12-28T05:00:00"}]},
            {"taken_at": iso(now), "cpu_percent": 1, "ram_used_gib": 1, "ram_total_gib": 60, "disk_free_gib": 100, "accounts": [],
             "seats": [{"resource": "swb", "linux_account": "ssc01", "since": "not-a-timestamp", "last_used_at": iso(now)}]},
            # Invalid or missing order.state
            {"taken_at": iso(now), "cpu_percent": 1, "ram_used_gib": 1, "ram_total_gib": 60, "disk_free_gib": 100, "accounts": [], "seats": [],
             "orders": [{"id": 1, "state": "bogus"}]},
            {"taken_at": iso(now), "cpu_percent": 1, "ram_used_gib": 1, "ram_total_gib": 60, "disk_free_gib": 100, "accounts": [], "seats": [],
             "orders": [{"id": 1}]},
        ):
            st, body = rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": bad_sample})
            self.assertEqual((st, body.get("code") if isinstance(body, dict) else body), (400, "22023"), bad_sample)

    def test_ax_and_tcad_parity_and_events_stream(self):
        self.make_member("U0M01", "m1@example.com", "Member One", "ssc01", session_seed="m1")
        self.make_member("U0INACT", "inact@example.com", "Inactive", "ssc09", active=False)
        now = self.db_now()

        # Unknown or inactive linux_account -> no_account across ax_* and tcad_*.
        for fn, role_tok, extra in (
            ("ax_machines", self.ax, {"p_from": iso(now), "p_to": iso(now + timedelta(hours=1))}),
            ("ax_reserve", self.ax, {
                "p_id": str(uuid.uuid4()), "p_machine": "pc",
                "p_starts_at": iso(now + timedelta(hours=1)), "p_ends_at": iso(now + timedelta(hours=2)),
                "p_amounts": {"swb": 1},
            }),
            ("ax_cancel", self.ax, {"p_id": str(uuid.uuid4())}),
            ("ax_my_reservations", self.ax, {}),
            ("tcad_machines", self.tcad, {"p_from": iso(now), "p_to": iso(now + timedelta(hours=1))}),
            ("tcad_reserve", self.tcad, {
                "p_id": str(uuid.uuid4()), "p_machine": "pc",
                "p_starts_at": iso(now + timedelta(hours=1)), "p_ends_at": iso(now + timedelta(hours=2)),
                "p_amounts": {"swb": 1},
            }),
            ("tcad_cancel", self.tcad, {"p_id": str(uuid.uuid4())}),
            ("tcad_free_seat", self.tcad, {"p_machine": "pc", "p_resource": "swb"}),
        ):
            for acct in ("ssc99", "ssc09", "", None):
                with self.subTest(fn=fn, acct=acct):
                    st, body = rpc(self.stack, fn, role_tok, {"p_linux_account": acct, **extra})
                    self.assertEqual((st, body), (200, {"result": "no_account"}))

        # ax_reserve -> visible in web_machines, ax_machines, tcad_machines, ax_my_reservations, ax_reservation_events.
        rid = str(uuid.uuid4())
        self.assertEqual(rpc(self.stack, "ax_reserve", self.ax, {
            "p_linux_account": "ssc01", "p_id": rid, "p_machine": "pc",
            "p_starts_at": iso(now + timedelta(hours=2)), "p_ends_at": iso(now + timedelta(hours=4)),
            "p_amounts": {"swb": 1, "ram_gib": 16},
        })[1], {"result": "booked"})

        w_view = rpc(self.stack, "web_machines", self.web, {
            "p_token_hash": digest("m1"), "p_from": iso(now), "p_to": iso(now + timedelta(hours=6)),
        })[1]
        a_view = rpc(self.stack, "ax_machines", self.ax, {
            "p_linux_account": "ssc01", "p_from": iso(now), "p_to": iso(now + timedelta(hours=6)),
        })[1]
        t_view = rpc(self.stack, "tcad_machines", self.tcad, {
            "p_linux_account": "ssc01", "p_from": iso(now), "p_to": iso(now + timedelta(hours=6)),
        })[1]
        for v in (a_view, t_view):
            self.assertEqual(v["machines"], w_view["machines"])
            self.assertEqual(v["my_reservations"], w_view["my_reservations"])
            self.assertEqual(v["my_waiting"], 1)

        self.assertEqual(rpc(self.stack, "ax_cancel", self.ax, {
            "p_linux_account": "ssc01", "p_id": rid,
        })[1], {"result": "cancelled"})

        ev_resp = rpc(self.stack, "ax_reservation_events", self.ax, {"p_after": 0, "p_limit": 50})[1]
        self.assertEqual(ev_resp["result"], "ok")
        actions = [e["action"] for e in ev_resp["events"]]
        self.assertEqual(actions, ["booked", "cancelled"])
        self.assertEqual(ev_resp["events"][0]["slack_user_id"], "U0M01")
        self.assertNotIn("email", ev_resp["events"][0])
        # Cursor pagination works.
        ev_next = rpc(self.stack, "ax_reservation_events", self.ax, {
            "p_after": ev_resp["events"][0]["id"], "p_limit": 50,
        })[1]
        self.assertEqual([e["action"] for e in ev_next["events"]], ["cancelled"])

    def test_random_1500_matches_slot_reference(self):
        """1,500 random multi-day operations (reserve, change_end, cancel) match a slow slot-by-slot reference."""
        rng = random.Random(20261228)
        n_members = 40
        sessions: list[str] = []
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            for i in range(1, n_members + 1):
                acct = f"ssc{i:02d}"
                seed = f"rand-{i:02d}"
                sessions.append(seed)
                mid = conn.execute(
                    "insert into ssc.members (slack_user_id, email, display_name, linux_account, updated_by) "
                    "values (%s, %s, %s, %s, 'test') returning id",
                    (f"U0RAND{i:02d}", f"rand{i:02d}@example.com", f"Rand {i}", acct),
                ).fetchone()[0]
                conn.execute(
                    "insert into ssc.sessions (token_hash, member_id, expires_at) "
                    "values (%s, %s, now() + interval '7 days')",
                    (hashlib.sha256(seed.encode()).digest(), mid),
                )
            base = conn.execute("select date_trunc('hour', now()) + interval '2 hours'").fetchone()[0]
            base = base.astimezone(timezone.utc)

        # 30-minute discrete slots over 21 days (1,008 slots) to cover multi-day bookings cleanly.
        total_slots = 21 * 48
        caps = {"swb": 1, "sde": 3, "ram_gib": 36}
        used = {res: [0] * total_slots for res in caps}
        # Track active reservations: id -> (member_idx, s_slot, e_slot, amounts)
        live: dict[str, tuple[int, int, int, dict[str, int]]] = {}
        waiting_count = [0] * n_members

        def ref_shortage(s: int, e: int, want: dict[str, int], skip_id: str | None = None):
            for slot in range(s, e):
                for res_name in sorted(want):
                    cur = used[res_name][slot]
                    if skip_id is not None:
                        _, os, oe, oamt = live[skip_id]
                        if os <= slot < oe:
                            cur -= oamt.get(res_name, 0)
                    if cur + want[res_name] > caps[res_name]:
                        return res_name, base + timedelta(minutes=30 * slot), cur + want[res_name] - caps[res_name]
            return None

        counts = {"booked": 0, "short": 0, "too_many": 0, "changed": 0, "cancelled": 0}
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            for step in range(1500):
                op_roll = rng.random()
                # 15% cancel existing, 15% change_end existing, 70% reserve (including multi-day up to 4 days).
                if live and op_roll < 0.15:
                    rid = rng.choice(list(live))
                    midx, s, e, amt = live[rid]
                    got = conn.execute(
                        "select ssc.web_cancel(%s, %s::uuid)",
                        (hashlib.sha256(sessions[midx].encode()).digest(), rid),
                    ).fetchone()[0]
                    self.assertEqual(got["result"], "cancelled", f"step={step}")
                    for res_name, val in amt.items():
                        for slot in range(s, e):
                            used[res_name][slot] -= val
                    waiting_count[midx] -= 1
                    del live[rid]
                    counts["cancelled"] += 1
                elif live and op_roll < 0.30:
                    rid = rng.choice(list(live))
                    midx, s, e, amt = live[rid]
                    # Shorten or extend by -4..+24 slots within [s+1, total_slots].
                    new_e = max(s + 1, min(total_slots, e + rng.randint(-4, 24)))
                    got = conn.execute(
                        "select ssc.web_change_end(%s, %s::uuid, %s)",
                        (hashlib.sha256(sessions[midx].encode()).digest(), rid,
                         base + timedelta(minutes=30 * new_e)),
                    ).fetchone()[0]
                    if new_e == e:
                        self.assertEqual(got["result"], "unchanged", f"step={step}")
                    elif new_e < e:
                        self.assertEqual(got["result"], "changed", f"step={step}")
                        for res_name, val in amt.items():
                            for slot in range(new_e, e):
                                used[res_name][slot] -= val
                        live[rid] = (midx, s, new_e, amt)
                        counts["changed"] += 1
                    else:
                        sh = ref_shortage(e, new_e, amt, skip_id=rid)
                        if sh is not None:
                            self.assertEqual(got["result"], "short", f"step={step}")
                            self.assertEqual(got["resource"], sh[0], f"step={step}")
                            self.assertEqual(parse_ts(got["at"]), sh[1], f"step={step}")
                            self.assertEqual(got["missing"], sh[2], f"step={step}")
                            counts["short"] += 1
                        else:
                            self.assertEqual(got["result"], "changed", f"step={step}")
                            for res_name, val in amt.items():
                                for slot in range(e, new_e):
                                    used[res_name][slot] += val
                            live[rid] = (midx, s, new_e, amt)
                            counts["changed"] += 1
                else:
                    midx = rng.randrange(n_members)
                    # Mix short (1-6h) and multi-day (1-4d) reservations.
                    dur = rng.choice([2, 4, 8, 24, 48, 96, 144, 192])
                    s = rng.randrange(0, total_slots - dur)
                    e = s + dur
                    bundle = rng.choice([
                        {"swb": 1, "ram_gib": rng.choice([8, 16, 24])},
                        {"sde": 1, "ram_gib": rng.choice([8, 12, 16])},
                        {"ram_gib": rng.choice([8, 16, 24, 32])},
                    ])
                    rid = str(uuid.uuid4())
                    got = conn.execute(
                        "select ssc.web_reserve(%s, %s::uuid, 'pc', %s, %s, %s::jsonb)",
                        (hashlib.sha256(sessions[midx].encode()).digest(), rid,
                         base + timedelta(minutes=30 * s), base + timedelta(minutes=30 * e),
                         json.dumps(bundle)),
                    ).fetchone()[0]
                    if waiting_count[midx] >= 2:
                        self.assertEqual(got["result"], "too_many", f"step={step}")
                        counts["too_many"] += 1
                    else:
                        sh = ref_shortage(s, e, bundle)
                        if sh is not None:
                            self.assertEqual(got["result"], "short", f"step={step}")
                            self.assertEqual(got["resource"], sh[0], f"step={step}")
                            self.assertEqual(parse_ts(got["at"]), sh[1], f"step={step}")
                            self.assertEqual(got["missing"], sh[2], f"step={step}")
                            counts["short"] += 1
                        else:
                            self.assertEqual(got["result"], "booked", f"step={step}")
                            for res_name, val in bundle.items():
                                for slot in range(s, e):
                                    used[res_name][slot] += val
                            live[rid] = (midx, s, e, bundle)
                            waiting_count[midx] += 1
                            counts["booked"] += 1

        self.assertGreater(counts["booked"], 50)
        self.assertGreater(counts["short"], 50)
        self.assertGreater(counts["too_many"], 50)
        self.assertGreater(counts["changed"], 20)
        self.assertGreater(counts["cancelled"], 20)

    def test_concurrent_24_threads_book_single_seat(self):
        """24 concurrent callers racing for 1 swb seat yield strictly 1 booked per round across 5 rounds."""
        n_threads = 24
        accts = [f"ssc{i:02d}" for i in range(1, n_threads + 1)]
        for i, acct in enumerate(accts, 1):
            self.make_member(f"U0C{i:02d}", f"c{i:02d}@example.com", f"Conc {i}", acct)
        now = self.db_now()

        for round_idx in range(5):
            with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
                conn.execute("truncate ssc.reservations restart identity cascade")
            s = now + timedelta(days=2 + round_idx)
            e = s + timedelta(hours=2)
            barrier = threading.Barrier(n_threads)
            results: list[str] = []
            errors: list[Exception] = []
            lock = threading.Lock()

            def worker(acct: str):
                try:
                    with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
                        barrier.wait(timeout=10)
                        res = conn.execute(
                            "select ssc.ax_reserve(%s, %s::uuid, 'pc', %s, %s, %s::jsonb)",
                            (acct, str(uuid.uuid4()), s, e, '{"swb": 1}'),
                        ).fetchone()[0]["result"]
                        with lock:
                            results.append(res)
                except Exception as exc:
                    with lock:
                        errors.append(exc)

            threads = [threading.Thread(target=worker, args=(a,)) for a in accts]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
            self.assertEqual(errors, [], f"round {round_idx} errors: {errors}")
            self.assertEqual(results.count("booked"), 1, f"round {round_idx}: {results}")
            self.assertEqual(results.count("short"), n_threads - 1, f"round {round_idx}: {results}")

    def test_removing_machine_lock_allows_overbooking(self):
        """Control test: removing FOR UPDATE on ssc.machines reproduces overbooking under 24 threads."""
        scratch_url = scratch_database(self.stack)
        from ssc_db.migrate import migrate
        migrate(scratch_url, log=lambda _line: None)
        n_threads = 24
        accts = [f"ssc{i:02d}" for i in range(1, n_threads + 1)]
        with psycopg.connect(scratch_url, autocommit=True) as conn:
            for i, acct in enumerate(accts, 1):
                conn.execute(
                    "insert into ssc.members (slack_user_id, email, display_name, linux_account, updated_by) "
                    "values (%s, %s, %s, %s, 'test')",
                    (f"U0N{i:02d}", f"n{i:02d}@example.com", f"NoLock {i}", acct),
                )
            # Replace ssc._reserve in the scratch DB ONLY, removing `for update` on ssc.machines.
            src = conn.execute("select pg_get_functiondef('ssc._reserve'::regproc)").fetchone()[0]
            self.assertIn("from ssc.machines where id = p_machine for update", src)
            unlocked = src.replace("from ssc.machines where id = p_machine for update",
                                   "from ssc.machines where id = p_machine", 1)
            conn.execute(unlocked)
            now = conn.execute("select now()").fetchone()[0].astimezone(timezone.utc)

        max_booked = 0
        for round_idx in range(5):
            with psycopg.connect(scratch_url, autocommit=True) as conn:
                conn.execute("truncate ssc.reservations restart identity cascade")
            s = now + timedelta(days=10 + round_idx)
            e = s + timedelta(hours=2)
            barrier = threading.Barrier(n_threads)
            results: list[str] = []
            lock = threading.Lock()

            def worker(acct: str):
                with psycopg.connect(scratch_url, autocommit=True) as conn:
                    barrier.wait(timeout=10)
                    res = conn.execute(
                        "select ssc.ax_reserve(%s, %s::uuid, 'pc', %s, %s, %s::jsonb)",
                        (acct, str(uuid.uuid4()), s, e, '{"swb": 1}'),
                    ).fetchone()[0]["result"]
                    with lock:
                        results.append(res)

            threads = [threading.Thread(target=worker, args=(a,)) for a in accts]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
            max_booked = max(max_booked, results.count("booked"))
        self.assertGreater(max_booked, 1, "expected overbooking when machine row lock is removed")

    def test_reserve_p95_under_20ms_with_250_live_reservations(self):
        """With 250 live overlapping reservations in the DB, reserve (full _shortage scan) p95 <= 20 ms."""
        # Seed 250 live reservations owned by ssc01..ssc30; caller ssc31 has 0 waiting so it never
        # short-circuits on too_many and always executes the full _shortage sweep over all 250 rows.
        mids: list[int] = []
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            for i in range(1, 32):
                mid = conn.execute(
                    "insert into ssc.members (slack_user_id, email, display_name, linux_account, updated_by) "
                    "values (%s, %s, %s, %s, 'test') returning id",
                    (f"U0P{i:02d}", f"p{i:02d}@example.com", f"Perf {i}", f"ssc{i:02d}"),
                ).fetchone()[0]
                if i <= 30:
                    mids.append(int(mid))
            now = conn.execute("select now()").fetchone()[0].astimezone(timezone.utc)
            rng = random.Random(42)
            # Spread 250 live bookings across 14 days (ram_gib=1 each so all 250 overlap [now+1h, now+14d)).
            for idx in range(250):
                rid = str(uuid.uuid4())
                s = now + timedelta(hours=1 + rng.randrange(0, 240))
                e = s + timedelta(hours=rng.choice([2, 6, 12, 24, 48]))
                conn.execute(
                    "insert into ssc.reservations (id, machine_id, member_id, starts_at, ends_at, state) "
                    "values (%s::uuid, 'pc', %s, %s, %s, 'booked')",
                    (rid, mids[idx % len(mids)], s, e),
                )
                conn.execute(
                    "insert into ssc.reservation_amounts (reservation_id, machine_id, resource, amount) "
                    "values (%s::uuid, 'pc', 'ram_gib', 1)",
                    (rid,),
                )
            conn.execute("analyze ssc.reservations, ssc.reservation_amounts")

        # Warm up planner (5 calls) then measure 50 calls' server-side Execution Time inside PostgreSQL
        # via EXPLAIN (ANALYZE, FORMAT JSON), excluding client/Docker TCP round-trip latency.
        timings_ms: list[float] = []
        s = now + timedelta(hours=1)
        e = now + timedelta(days=14)
        with psycopg.connect(self.stack.owner_url, autocommit=False) as conn:
            for i in range(55):
                conn.execute("set local role ssc_ax")
                elapsed = measure_db_call_ms(
                    conn,
                    "ssc.ax_reserve('ssc31', %s::uuid, 'pc', %s, %s, %s::jsonb)",
                    (str(uuid.uuid4()), s, e, '{"ram_gib": 36}'),
                    expected_result="short",
                )
                conn.commit()
                if i >= 5:
                    timings_ms.append(elapsed)

        p95 = p95_ms(timings_ms)
        med = statistics.median(timings_ms)
        self.assertLessEqual(
            p95, 20.0,
            f"reserve DB p95={p95:.2f}ms > 20ms (median={med:.2f}ms, max={max(timings_ms):.2f}ms)",
        )

        # Control: a genuinely slow copy (25 ms sleep inside the DB function) must exceed the 20 ms gate.
        with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
            src = conn.execute(
                "select pg_get_functiondef('ssc.ax_reserve(text, uuid, text, timestamptz, timestamptz, jsonb)'::regprocedure)"
            ).fetchone()[0]
        self.assertIn("\nbegin\n", src)
        slow_src = src.replace("ssc.ax_reserve(", "ssc.ax_reserve_slow_test(", 1).replace(
            "\nbegin\n", "\nbegin\n  perform pg_catalog.pg_sleep(0.025);\n", 1
        )
        self.assertIn("pg_sleep(0.025)", slow_src)
        try:
            with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
                conn.execute(slow_src)
                conn.execute(
                    "grant execute on function ssc.ax_reserve_slow_test(text, uuid, text, timestamptz, timestamptz, jsonb) to ssc_ax"
                )
            slow_ms: list[float] = []
            with psycopg.connect(self.stack.owner_url, autocommit=False) as conn:
                for _ in range(5):
                    conn.execute("set local role ssc_ax")
                    slow_ms.append(
                        measure_db_call_ms(
                            conn,
                            "ssc.ax_reserve_slow_test('ssc31', %s::uuid, 'pc', %s, %s, %s::jsonb)",
                            (str(uuid.uuid4()), s, e, '{"ram_gib": 36}'),
                            expected_result="short",
                        )
                    )
                    conn.commit()
            self.assertGreater(
                p95_ms(slow_ms), 20.0,
                f"expected slowed copy to fail > 20ms gate, got p95={p95_ms(slow_ms):.2f}ms",
            )
        finally:
            with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
                conn.execute(
                    "drop function if exists ssc.ax_reserve_slow_test(text, uuid, text, timestamptz, timestamptz, jsonb)"
                )

    def test_order_state_monotonic_closes_at_immutable_and_closed_stays_closed(self):
        """Finding 4 & 3: order state moves strictly forward, closes_at fills once, terminal orders never reopen."""
        self.make_member("U0M01", "m1@example.com", "Member One", "ssc01", session_seed="m1")
        now = self.db_now()
        base_sample = {
            "taken_at": iso(now),
            "cpu_percent": 5.0, "ram_used_gib": 5.0, "ram_total_gib": 60, "disk_free_gib": 300,
            "accounts": [],
            "seats": [{
                "resource": "swb", "linux_account": "ssc-admin",
                "since": iso(now - timedelta(hours=5)), "last_used_at": iso(now - timedelta(hours=5)),
            }],
        }
        rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": base_sample})
        self.assertEqual(rpc(self.stack, "web_free_seat", self.web, {
            "p_token_hash": digest("m1"), "p_machine": "pc", "p_resource": "swb",
        })[1], {"result": "ordered", "closes_at": None})

        # Before agent warns: web_machines shows can_free=False and why='idle' with closes_at=None.
        view = rpc(self.stack, "web_machines", self.web, {
            "p_token_hash": digest("m1"), "p_from": iso(now), "p_to": iso(now + timedelta(hours=1)),
        })[1]
        seat = view["machines"][0]["state"]["seats"][0]
        self.assertEqual((seat["can_free"], seat["why"], seat["closes_at"]), (False, "idle", None))

        sync0 = rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": base_sample})[1]
        oid = sync0["orders"][0]["id"]
        c1 = now + timedelta(minutes=10)
        c2 = now + timedelta(minutes=25)

        # ordered -> warned (fills closes_at=c1)
        s_warn = rpc(self.stack, "tcad_sync", self.tcad, {
            "p_machine": "pc",
            "p_sample": dict(base_sample, taken_at=iso(now + timedelta(seconds=10)), orders=[
                {"id": oid, "state": "warned", "at": iso(now + timedelta(seconds=10)), "closes_at": iso(c1)},
            ]),
        })[1]
        self.assertEqual(s_warn["orders"][0]["state"], "warned")
        self.assertEqual(parse_ts(s_warn["orders"][0]["closes_at"]), c1)

        # warned -> waiting with different closes_at=c2: state advances to waiting, closes_at MUST stay c1!
        s_wait = rpc(self.stack, "tcad_sync", self.tcad, {
            "p_machine": "pc",
            "p_sample": dict(base_sample, taken_at=iso(now + timedelta(seconds=20)), orders=[
                {"id": oid, "state": "waiting", "at": iso(now + timedelta(seconds=20)), "closes_at": iso(c2)},
            ]),
        })[1]
        self.assertEqual(s_wait["orders"][0]["state"], "waiting")
        self.assertEqual(parse_ts(s_wait["orders"][0]["closes_at"]), c1)

        # Replaying old warned sample must NOT move waiting back to warned or emit a new event.
        with psycopg.connect(self.stack.owner_url) as conn:
            ev_before = conn.execute("select count(*) from ssc.reservation_events").fetchone()[0]
        s_back = rpc(self.stack, "tcad_sync", self.tcad, {
            "p_machine": "pc",
            "p_sample": dict(base_sample, taken_at=iso(now + timedelta(seconds=30)), orders=[
                {"id": oid, "state": "warned", "at": iso(now + timedelta(seconds=10)), "closes_at": iso(c2)},
            ]),
        })[1]
        self.assertEqual(s_back["orders"][0]["state"], "waiting")
        self.assertEqual(parse_ts(s_back["orders"][0]["closes_at"]), c1)
        with psycopg.connect(self.stack.owner_url) as conn:
            self.assertEqual(conn.execute("select count(*) from ssc.reservation_events").fetchone()[0], ev_before)

        # waiting -> closed; replaying warned afterwards must NOT reopen the closed order or emit events.
        s_closed = rpc(self.stack, "tcad_sync", self.tcad, {
            "p_machine": "pc",
            "p_sample": dict(base_sample, taken_at=iso(now + timedelta(seconds=40)), orders=[
                {"id": oid, "state": "closed", "at": iso(now + timedelta(seconds=40))},
            ]),
        })[1]
        self.assertEqual(s_closed["orders"], [])
        with psycopg.connect(self.stack.owner_url) as conn:
            ev_closed = conn.execute("select count(*) from ssc.reservation_events").fetchone()[0]
        s_reopen = rpc(self.stack, "tcad_sync", self.tcad, {
            "p_machine": "pc",
            "p_sample": dict(base_sample, taken_at=iso(now + timedelta(seconds=50)), orders=[
                {"id": oid, "state": "warned", "at": iso(now + timedelta(seconds=50)), "closes_at": iso(c2)},
            ]),
        })[1]
        self.assertEqual(s_reopen["orders"], [])
        with psycopg.connect(self.stack.owner_url) as conn:
            self.assertEqual(conn.execute("select count(*) from ssc.reservation_events").fetchone()[0], ev_closed)

    def test_multi_seat_freeing_two_waiters_and_double_click(self):
        """Finding 6: two waiters on full sde get distinct seats; double-click and exhausted targets return already_ordered."""
        for i in range(1, 7):
            self.make_member(f"U0S{i:02d}", f"s{i:02d}@example.com", f"Seat {i}", f"ssc{i:02d}", session_seed=f"s{i}")
        now = self.db_now()
        # ssc01 and ssc02 both hold live sde reservations; ssc03, ssc04, ssc05 occupy all 3 sde seats unreserved.
        for acct in ("ssc01", "ssc02"):
            self.assertEqual(rpc(self.stack, "tcad_reserve", self.tcad, {
                "p_linux_account": acct, "p_id": str(uuid.uuid4()), "p_machine": "pc",
                "p_starts_at": iso(now - timedelta(minutes=1)), "p_ends_at": iso(now + timedelta(hours=2)),
                "p_amounts": {"sde": 1},
            })[1]["result"], "booked")
        sample = {
            "taken_at": iso(now),
            "cpu_percent": 10.0, "ram_used_gib": 8.0, "ram_total_gib": 60, "disk_free_gib": 300,
            "accounts": [],
            "seats": [
                {"resource": "sde", "linux_account": "ssc03",
                 "since": iso(now - timedelta(hours=5)), "last_used_at": iso(now - timedelta(hours=5))},
                {"resource": "sde", "linux_account": "ssc04",
                 "since": iso(now - timedelta(hours=4)), "last_used_at": iso(now - timedelta(hours=4))},
                {"resource": "sde", "linux_account": "ssc05",
                 "since": iso(now - timedelta(minutes=15)), "last_used_at": iso(now - timedelta(minutes=15))},
            ],
        }
        rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": sample})

        # Waiter 1 (ssc01) orders -> picks oldest (ssc03). Waiter 1 double-clicks -> already_ordered!
        self.assertEqual(rpc(self.stack, "web_free_seat", self.web, {
            "p_token_hash": digest("s1"), "p_machine": "pc", "p_resource": "sde",
        })[1], {"result": "ordered", "closes_at": None})
        self.assertEqual(rpc(self.stack, "web_free_seat", self.web, {
            "p_token_hash": digest("s1"), "p_machine": "pc", "p_resource": "sde",
        })[1], {"result": "already_ordered", "closes_at": None})

        # web_machines for waiter 2 (ssc02) shows ssc03 with can_free=False, why='my_time', and ssc04/ssc05 can_free=True.
        v2 = rpc(self.stack, "web_machines", self.web, {
            "p_token_hash": digest("s2"), "p_from": iso(now), "p_to": iso(now + timedelta(hours=1)),
        })[1]
        seats = v2["machines"][0]["state"]["seats"]
        self.assertEqual((seats[0]["can_free"], seats[0]["why"]), (False, "my_time"))
        self.assertTrue(seats[1]["can_free"])

        # Waiter 2 (ssc02) orders -> skips already-ordered ssc03 and picks ssc04!
        self.assertEqual(rpc(self.stack, "web_free_seat", self.web, {
            "p_token_hash": digest("s2"), "p_machine": "pc", "p_resource": "sde",
        })[1], {"result": "ordered", "closes_at": None})
        sync_two = rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": sample})[1]
        self.assertEqual([o["linux_account"] for o in sync_two["orders"]], ["ssc03", "ssc04"])

        # Waiter 3 (ssc06, no reservation): ssc03 and ssc04 are already ordered and ssc05 is only idle 15m ->
        # no eligible target remains, but open orders exist on sde -> already_ordered!
        self.assertEqual(rpc(self.stack, "web_free_seat", self.web, {
            "p_token_hash": digest("s6"), "p_machine": "pc", "p_resource": "sde",
        })[1], {"result": "already_ordered", "closes_at": None})

    def test_idle_3h_and_sync_24h_exact_boundaries(self):
        """Finding 3: exact 3-hour idle threshold and exact 24-hour tcad_sync reservation window."""
        self.make_member("U0B01", "b1@example.com", "Bound One", "ssc01", session_seed="b1")
        now = self.db_now()
        # 2h59m idle -> not_allowed & can_free=False.
        s_under = {
            "taken_at": iso(now),
            "cpu_percent": 1.0, "ram_used_gib": 2.0, "ram_total_gib": 60, "disk_free_gib": 300,
            "accounts": [],
            "seats": [{
                "resource": "swb", "linux_account": "ssc-admin",
                "since": iso(now - timedelta(hours=4)),
                "last_used_at": iso(now - timedelta(hours=2, minutes=59)),
            }],
        }
        rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": s_under})
        v_under = rpc(self.stack, "web_machines", self.web, {
            "p_token_hash": digest("b1"), "p_from": iso(now), "p_to": iso(now + timedelta(hours=1)),
        })[1]
        self.assertEqual(v_under["machines"][0]["state"]["seats"][0]["can_free"], False)
        self.assertEqual(rpc(self.stack, "web_free_seat", self.web, {
            "p_token_hash": digest("b1"), "p_machine": "pc", "p_resource": "swb",
        })[1], {"result": "not_allowed"})

        # 3h01m idle -> ordered & can_free=True.
        s_over = dict(s_under, taken_at=iso(now + timedelta(seconds=10)), seats=[{
            "resource": "swb", "linux_account": "ssc-admin",
            "since": iso(now - timedelta(hours=4)),
            "last_used_at": iso(now - timedelta(hours=3, minutes=1)),
        }])
        rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": s_over})
        v_over = rpc(self.stack, "web_machines", self.web, {
            "p_token_hash": digest("b1"), "p_from": iso(now), "p_to": iso(now + timedelta(hours=1)),
        })[1]
        self.assertEqual(v_over["machines"][0]["state"]["seats"][0]["can_free"], True)
        self.assertEqual(rpc(self.stack, "web_free_seat", self.web, {
            "p_token_hash": digest("b1"), "p_machine": "pc", "p_resource": "swb",
        })[1]["result"], "ordered")

        # 24-hour tcad_sync window: 23h50m ahead IS included, 24h10m ahead is NOT included.
        inside_id = str(uuid.uuid4())
        outside_id = str(uuid.uuid4())
        self.assertEqual(rpc(self.stack, "ax_reserve", self.ax, {
            "p_linux_account": "ssc01", "p_id": inside_id, "p_machine": "pc",
            "p_starts_at": iso(now + timedelta(hours=23, minutes=50)),
            "p_ends_at": iso(now + timedelta(hours=25)),
            "p_amounts": {"ram_gib": 8},
        })[1]["result"], "booked")
        self.assertEqual(rpc(self.stack, "ax_reserve", self.ax, {
            "p_linux_account": "ssc01", "p_id": outside_id, "p_machine": "pc",
            "p_starts_at": iso(now + timedelta(hours=24, minutes=10)),
            "p_ends_at": iso(now + timedelta(hours=26)),
            "p_amounts": {"ram_gib": 8},
        })[1]["result"], "booked")
        sync_win = rpc(self.stack, "tcad_sync", self.tcad, {"p_machine": "pc", "p_sample": s_over})[1]
        returned_ids = [r["id"] for r in sync_win["reservations"]]
        self.assertIn(inside_id, returned_ids)
        self.assertNotIn(outside_id, returned_ids)

    def test_concurrent_web_change_end_and_lock_removal_control(self):
        """Finding 3: 6 concurrent extensions on capacity-3 sde allow strictly 3; removing FOR UPDATE overbooks."""
        n_threads = 6
        seeds = [f"ext-{i:02d}" for i in range(1, n_threads + 1)]
        for i, seed in enumerate(seeds, 1):
            self.make_member(f"U0E{i:02d}", f"e{i:02d}@example.com", f"Ext {i}", f"ssc{i:02d}", session_seed=seed)
        now = self.db_now()

        for round_idx in range(5):
            with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
                conn.execute("truncate ssc.reservations restart identity cascade")
            base = now + timedelta(days=3 + round_idx)
            rids: list[tuple[bytes, str]] = []
            with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
                for i, seed in enumerate(seeds):
                    rid = str(uuid.uuid4())
                    tok = hashlib.sha256(seed.encode()).digest()
                    # Staggered 10-min non-overlapping slots -> all 6 book cleanly.
                    res = conn.execute(
                        "select ssc.web_reserve(%s, %s::uuid, 'pc', %s, %s, '{\"sde\": 1}'::jsonb)",
                        (tok, rid, base + timedelta(minutes=10 * i), base + timedelta(minutes=10 * i + 10)),
                    ).fetchone()[0]
                    self.assertEqual(res["result"], "booked")
                    rids.append((tok, rid))

            target_end = base + timedelta(hours=3)
            barrier = threading.Barrier(n_threads)
            results: list[str] = []
            errors: list[Exception] = []
            lock = threading.Lock()

            def worker(tok_bytes: bytes, rid_str: str):
                try:
                    with psycopg.connect(self.stack.owner_url, autocommit=True) as conn:
                        barrier.wait(timeout=10)
                        res = conn.execute(
                            "select ssc.web_change_end(%s, %s::uuid, %s)",
                            (tok_bytes, rid_str, target_end),
                        ).fetchone()[0]["result"]
                        with lock:
                            results.append(res)
                except Exception as exc:
                    with lock:
                        errors.append(exc)

            threads = [threading.Thread(target=worker, args=pair) for pair in rids]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
            self.assertEqual(errors, [], f"round {round_idx}: {errors}")
            self.assertEqual(results.count("changed"), 3, f"round {round_idx}: {results}")
            self.assertEqual(results.count("short"), 3, f"round {round_idx}: {results}")

        # Control test in scratch DB: removing FOR UPDATE on ssc.machines inside web_change_end allows > 3 extensions.
        scratch_url = scratch_database(self.stack)
        from ssc_db.migrate import migrate
        migrate(scratch_url, log=lambda _line: None)
        with psycopg.connect(scratch_url, autocommit=True) as conn:
            for i, seed in enumerate(seeds, 1):
                mid = conn.execute(
                    "insert into ssc.members (slack_user_id, email, display_name, linux_account, updated_by) "
                    "values (%s, %s, %s, %s, 'test') returning id",
                    (f"U0X{i:02d}", f"x{i:02d}@example.com", f"X {i}", f"ssc{i:02d}"),
                ).fetchone()[0]
                conn.execute(
                    "insert into ssc.sessions (token_hash, member_id, expires_at) "
                    "values (%s, %s, now() + interval '7 days')",
                    (hashlib.sha256(seed.encode()).digest(), mid),
                )
            src = conn.execute("select pg_get_functiondef('ssc.web_change_end'::regproc)").fetchone()[0]
            self.assertIn("from ssc.machines where id = v_machine_id for update", src)
            unlocked = src.replace("from ssc.machines where id = v_machine_id for update",
                                   "from ssc.machines where id = v_machine_id", 1)
            conn.execute(unlocked)

        max_changed = 0
        for round_idx in range(5):
            base = now + timedelta(days=20 + round_idx)
            rids = []
            with psycopg.connect(scratch_url, autocommit=True) as conn:
                conn.execute("truncate ssc.reservations restart identity cascade")
                for i, seed in enumerate(seeds):
                    rid = str(uuid.uuid4())
                    tok = hashlib.sha256(seed.encode()).digest()
                    conn.execute(
                        "select ssc.web_reserve(%s, %s::uuid, 'pc', %s, %s, '{\"sde\": 1}'::jsonb)",
                        (tok, rid, base + timedelta(minutes=10 * i), base + timedelta(minutes=10 * i + 10)),
                    )
                    rids.append((tok, rid))
            target_end = base + timedelta(hours=3)
            barrier = threading.Barrier(n_threads)
            results = []
            lock = threading.Lock()

            def unlocked_worker(tok_bytes: bytes, rid_str: str):
                with psycopg.connect(scratch_url, autocommit=True) as conn:
                    barrier.wait(timeout=10)
                    res = conn.execute(
                        "select ssc.web_change_end(%s, %s::uuid, %s)",
                        (tok_bytes, rid_str, target_end),
                    ).fetchone()[0]["result"]
                    with lock:
                        results.append(res)

            threads = [threading.Thread(target=unlocked_worker, args=pair) for pair in rids]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)
            max_changed = max(max_changed, results.count("changed"))
        self.assertGreater(max_changed, 3, "expected >3 concurrent extensions when web_change_end machine lock is removed")

    def test_backup_privilege_check_passes_on_0002_only_database(self):
        """backup_lib._check_privileges passes on a 0002-only DB even when cluster role ssc_tcad exists."""
        scratch_url = scratch_database(self.stack)
        with psycopg.connect(scratch_url, autocommit=True) as conn:
            conn.execute("create schema if not exists ssc")
            conn.execute(
                "create table ssc.schema_migrations (name text primary key, applied_at timestamptz not null default now())"
            )
            conn.execute("revoke all on ssc.schema_migrations from public")
            for mig in ("0001_members.sql", "0002_no_default_function_execute.sql"):
                conn.execute((ROOT / "migrations" / mig).read_bytes())
                conn.execute("insert into ssc.schema_migrations (name) values (%s)", (mig,))
            errors = backup_lib._check_privileges(conn)
        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()
