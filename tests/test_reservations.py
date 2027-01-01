"""Reserving a machine, changing it, and what an owner sets (SPEC-0002)."""
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import psycopg
from psycopg.types.json import Jsonb

from ssc_db.migrate import migrate
from stack import (ALL, EDIT, TcadTest, digest, measure_db_call_ms, overlap, p95_ms, race, scratch_database, utc,
                   wait_for_lock, without_locks)

RESERVE = ("select ssc.tcad_reserve(%s, gen_random_uuid(), 'pc', now() + interval '1 day', now() + interval '2 days', %s)"
           " ->> 'result'")
EXTEND = "select ssc.tcad_change_end(%s, %s, now() + interval '3 days') ->> 'result'"
DAYS = 24
MINUTES = 1 / 60
TOO_LONG = {"result": "too_long", "max_days": 3}


def ram(amount) -> dict:
    return {**EDIT, "ram_gib": amount}


class ReservationsTest(TcadTest):
    def setUp(self):
        super().setUp()
        for number in range(1, 5):
            self.member(number)

    # ---------------------------------------------------------------- reserve

    def test_only_a_bundle_can_be_reserved(self):
        wrong_seats = ({}, [], {"ram_gib": 8}, {"swb": 1, "ram_gib": 8}, {**EDIT, "svisual": 1}, {"sde": 1.0, "ram_gib": 8},
                       {"sde": 1}, ram("8"), ram(8.5), ram(8.0), {**EDIT, "gpu": 1})
        for amounts in wrong_seats:
            with self.subTest(amounts=amounts):
                self.assertEqual(self.try_to_reserve(1, 1, 2, amounts)["result"], "out_of_range")
        for amounts, resource in ((ram(37), "ram_gib"), (ram(0), "ram_gib"), (ram(-1), "ram_gib"),
                                  ({"sde": 2, "ram_gib": 8}, "sde")):
            with self.subTest(amounts=amounts):
                self.assertEqual(self.try_to_reserve(1, 1, 2, amounts), {"result": "out_of_range", "resource": resource})
        self.reserve(1, 1, 2, ram(1))
        self.reserve(2, 2, 3, {**ALL, "ram_gib": 36})

    def test_times_that_make_no_sense(self):
        starts, ends = self.at(1), self.at(2)
        for wrong in ((ends, starts), (starts, starts), (self.at(-2), self.at(-1)), (starts, "infinity"),
                      ("-infinity", ends), (starts, "20000-01-01T00:00:00Z"), (None, ends), (starts, None)):
            with self.subTest(wrong=wrong):
                self.assertEqual(self.try_to_reserve(1, 0, 0, p_starts_at=wrong[0], p_ends_at=wrong[1]),
                                 {"result": "bad_time"})

    def test_two_reservations_may_wait_and_the_running_one_does_not_count(self):
        self.reserve(1, 0, 1)
        self.reserve(1, 24, 48)
        self.reserve(1, 60 * 24, 62 * 24)
        self.assertEqual(self.try_to_reserve(1, 70 * 24, 71 * 24), {"result": "too_many"})
        page = self.call("web_machines", p_token_hash=digest("1"), p_from=self.at(-1), p_to=self.at(100))
        self.assertEqual((page["my_waiting"], page["my_waiting_max"], page["max_days"]), (2, 2, 3))
        self.assertEqual((len(page["my_reservations"]), len(page["machines"][0]["reservations"])), (3, 2))

    def test_a_reservation_lasts_three_days_at_most(self):
        starts = self.at(9 * DAYS)
        exactly = {"p_starts_at": starts, "p_ends_at": starts + timedelta(days=3)}
        self.assertEqual(self.try_to_reserve(1, 0, 0, **{**exactly, "p_ends_at": starts + timedelta(days=4)}), TOO_LONG)
        self.assertEqual(self.try_to_reserve(1, 0, 0, **exactly), {"result": "booked"})
        self.reserve(2, 0, 3 * DAYS)
        following = {"p_starts_at": self.mine(2)[0]["ends_at"]}
        self.assertEqual(self.try_to_reserve(2, 0, 7 * DAYS, **following), TOO_LONG)
        self.assertEqual(self.try_to_reserve(2, 0, 6 * DAYS, **following), {"result": "booked"})

    def test_three_days_by_a_clock_that_is_ahead(self):
        past = self.at(-9 * DAYS)                                  # what the site sends for "now"
        self.assertEqual(self.try_to_reserve(1, 0, 3 * DAYS + 6 * MINUTES, EDIT, p_starts_at=past), TOO_LONG)
        self.assertEqual(self.try_to_reserve(1, 0, 3 * DAYS + 4 * MINUTES, EDIT, p_starts_at=past), {"result": "booked"})
        self.assertEqual(self.try_to_reserve(2, 4 * MINUTES, 3 * DAYS + 4 * MINUTES, EDIT), {"result": "booked"})

    def test_the_reservations_of_one_member_never_overlap(self):
        first = self.reserve(1, 2, 4, EDIT)
        self.assertEqual(self.try_to_reserve(1, 3, 5, EDIT), {"result": "overlaps", "id": first})
        second = str(uuid.uuid4())
        self.assertEqual(self.try_to_reserve(1, 0, 6, EDIT, p_id=second, p_starts_at=self.mine(1)[0]["ends_at"]),
                         {"result": "booked"})
        self.assertEqual(self.change_end(1, first, 5), {"result": "overlaps", "id": second})
        self.reserve(2, 3, 5, EDIT)

    def test_a_repeat_changes_nothing_and_an_id_serves_once(self):
        new = str(uuid.uuid4())
        now = {"p_id": new, "p_starts_at": self.at(-0.2), "p_ends_at": self.at(1)}      # from a clock that is behind
        self.assertEqual(self.try_to_reserve(1, 0, 0, **now), {"result": "booked"})
        self.assertEqual(self.try_to_reserve(1, 0, 0, **now), {"result": "unchanged"})
        self.assertEqual(self.try_to_reserve(1, 0, 0, EDIT, **now), {"result": "id_taken"})
        self.assertEqual(self.try_to_reserve(2, 0, 0, **now), {"result": "id_taken"})
        self.assertEqual(self.one("select count(*) from ssc.reservations"), 1)
        self.assertGreaterEqual(utc(self.mine(1)[0]["starts_at"]), now["p_starts_at"] + timedelta(minutes=12))
        later = {"p_id": str(uuid.uuid4()), "p_ends_at": self.at(9)}
        self.assertEqual([self.try_to_reserve(1, 0, 0, **later, p_starts_at=self.at(starts))["result"] for starts in (7, 8)],
                         ["booked", "id_taken"])

    def test_every_machine_has_its_own_calendar(self):
        book = "select ssc.tcad_reserve('ssc01', gen_random_uuid(), %s, now(), now() + interval '1 day', %s) ->> 'result'"
        with self.owner.transaction(force_rollback=True):
            self.owner.execute("insert into ssc.machines select (jsonb_populate_record(m, '{\"id\": \"pc2\"}')).* from ssc.machines m")
            for table in ("resources", "bundles"):
                self.owner.execute(f"insert into ssc.{table} select (jsonb_populate_record(t, "
                                   f"'{{\"machine_id\": \"pc2\"}}')).* from ssc.{table} t")
            self.assertEqual([self.one(book, machine, Jsonb(ALL)) for machine in ("pc", "pc2", "pc2")],
                             ["booked", "booked", "overlaps"])

    def test_short_names_the_first_moment_that_does_not_fit(self):
        self.reserve(1, 2, 6, ram(20))
        self.reserve(2, 4, 8, ram(10))
        answer = self.try_to_reserve(3, 0, 9, ram(10))
        self.assertEqual((answer["result"], answer["resource"], answer["missing"]), ("short", "ram_gib", 4))
        self.assertEqual(answer["at"], self.mine(2)[0]["starts_at"])
        self.reserve(3, 6, 9, ram(26))

    def test_everything_leaves_two_seats_for_editing(self):
        self.reserve(1, 1, 2)
        self.reserve(2, 1, 2, EDIT)
        self.reserve(3, 1, 2, EDIT)
        self.assertEqual(self.try_to_reserve(4, 1, 2, ram(1))["resource"], "sde")

    def test_who_cannot_reserve(self):
        self.member(5, account=False)
        self.member(6, active=False)
        self.assertEqual(self.try_to_reserve(5, 1, 2), {"result": "no_account"})
        self.assertEqual(self.try_to_reserve(1, 1, 2, p_machine="none"), {"result": "not_found"})
        window = {"p_from": self.at(0), "p_to": self.at(1)}
        change = {"p_id": uuid.uuid4(), "p_ends_at": self.at(1)}
        order = {"p_id": uuid.uuid4(), "p_machine": "pc", "p_starts_at": self.at(0), "p_ends_at": self.at(1),
                 "p_amounts": EDIT}
        for function, arguments in {
                "tcad_machines": window, "tcad_reserve": order, "tcad_change_end": change,
                "tcad_cancel": {"p_id": uuid.uuid4()}}.items():
            for account in ("ssc06", "ssc99", "", None):
                with self.subTest(function=function, account=account):
                    self.assertEqual(self.call(function, p_linux_account=account, **arguments), {"result": "no_account"})

    # ---------------------------------------------------------------- change the end, cancel

    def test_extend_shorten_and_end(self):
        held = self.reserve(1, 0, 2)
        self.reserve(2, 4, 6)
        next_begins = self.mine(2)[0]["starts_at"]
        self.assertEqual(self.change_end(1, held, 5)["at"], next_begins)
        self.assertEqual(self.change_end(1, held, next_begins), {"result": "changed"})
        self.assertEqual(self.change_end(1, held, next_begins), {"result": "unchanged"})
        self.assertEqual(self.change_end(1, held, 3), {"result": "changed"})
        self.assertEqual(self.change_end(2, held, 3), {"result": "not_found"})
        for wrong in ("infinity", "20000-01-01T00:00:00Z", None):
            self.assertEqual(self.change_end(1, held, wrong), {"result": "bad_time"})
        self.assertEqual(self.cancel(1, held), {"result": "started"})
        self.assertEqual(self.change_end(1, held, -1), {"result": "changed"})
        self.assertEqual(self.change_end(1, held, 1), {"result": "finished"})
        self.assertEqual(self.cancel(1, held), {"result": "finished"})
        self.reserve(3, 0, 3)

    def test_an_extension_counts_from_the_start(self):
        running, waiting = self.reserve(1, 0, 24, EDIT), self.reserve(2, 24, 48, EDIT)
        self.pass_time(20)
        self.assertEqual(self.change_end(1, running, 3 * DAYS), TOO_LONG)
        self.assertEqual(self.change_end(1, running, 3 * DAYS - 20), {"result": "changed"})
        self.assertEqual(self.change_end(1, running, 3 * DAYS - 19), TOO_LONG)
        self.assertEqual(self.change_end(2, waiting, 3 * DAYS + 5), TOO_LONG)
        self.assertEqual(self.change_end(2, waiting, 3 * DAYS + 4), {"result": "changed"})

    def test_a_longer_one_from_before_the_rule_can_only_get_shorter(self):
        held = self.reserve(1, 0, 2)
        self.owner.execute("update ssc.reservations set ends_at = starts_at + interval '21 days'")
        self.assertEqual([self.change_end(1, held, ends) for ends in (22 * DAYS, 10 * DAYS, 11 * DAYS, -1)],
                         [TOO_LONG, {"result": "changed"}, TOO_LONG, {"result": "changed"}])
        self.assertEqual(self.mine(1), [])

    def test_cancel_one_that_has_not_begun(self):
        held = self.reserve(1, 1, 2)
        self.assertEqual(self.change_end(1, held, 0.5), {"result": "bad_time"})
        self.assertEqual(self.cancel(2, held), {"result": "not_found"})
        self.assertEqual(self.cancel(1, str(uuid.uuid4())), {"result": "not_found"})
        self.assertEqual(self.cancel(1, held), {"result": "cancelled"})
        self.assertEqual(self.cancel(1, held), {"result": "unchanged"})
        self.assertEqual(self.change_end(1, held, 3), {"result": "finished"})
        self.reserve(2, 1, 2)

    # ---------------------------------------------------------------- owners

    def test_an_owner_closes_and_opens_the_machine(self):
        self.member(9, role="owner")
        self.addCleanup(self.owner.execute, "update ssc.machines set open = true, closed_reason = null")

        def set_open(is_open: bool, reason: str | None = None, machine: str = "pc") -> str:
            return self.call("op_set_open", p_token_hash=digest("9"), p_machine=machine, p_open=is_open,
                             p_reason=reason)["result"]

        held = self.reserve(1, 0, 2)
        self.assertEqual([set_open(False, "  "), set_open(False, "repair", "none"), set_open(False, "repair"),
                          set_open(False, "repair")], ["reason_required", "not_found", "updated", "unchanged"])
        self.assertEqual((self.page(1)["open"], self.page(1)["closed_reason"]), (False, "repair"))
        closed = {"result": "closed", "reason": "repair"}
        self.assertEqual((self.try_to_reserve(2, 3, 4), self.change_end(1, held, 3)), (closed, closed))
        self.assertEqual(self.change_end(1, held, -1), {"result": "changed"})
        self.assertEqual([set_open(True), set_open(True)], ["updated", "unchanged"])
        self.reserve(2, 3, 4)

    def test_an_owner_lowers_a_limit_and_sees_what_no_longer_fits(self):
        self.member(9, role="owner")
        self.addCleanup(self.owner.execute,
                        "update ssc.resources set capacity = 36, per_reservation = 36 where name = 'ram_gib'")

        def set_ram(capacity: int, per_reservation: int, resource: str = "ram_gib") -> dict:
            return self.call("op_set_resource", p_token_hash=digest("9"), p_machine="pc", p_resource=resource,
                             p_capacity=capacity, p_per_reservation=per_reservation)

        self.reserve(1, 0, 1, ram(20))
        self.reserve(3, 0, 1, ram(10))
        self.pass_time(2)                                                  # over, though it met what comes next
        self.owner.execute("update ssc.reservations set starts_at = starts_at - interval '9 hours'")
        self.reserve(1, 0, 3, ram(20))
        meeting = [self.reserve(2, 4, 6, ram(20)), self.reserve(3, 5, 7, ram(16))]
        self.assertEqual(set_ram(36, 12), {"result": "updated", "over": []})
        self.assertEqual(set_ram(10, 12), {"result": "out_of_range"})
        self.assertEqual(set_ram(10, 10, "none"), {"result": "not_found"})
        over = set_ram(24, 24)["over"]
        self.assertEqual([(o["id"], o["name"], o["resource"]) for o in over],
                         [(meeting[0], "Member 2", "ram_gib"), (meeting[1], "Member 3", "ram_gib")])
        self.assertEqual(set_ram(24, 24), {"result": "unchanged"})
        self.assertEqual(len(self.mine(2)), 1)

    def test_an_owner_cancels_any_reservation(self):
        self.member(9, role="owner")
        held = self.reserve(1, 0, 2)

        def cancel(reservation: str, reason: str = "broken") -> str:
            return self.call("op_cancel", p_token_hash=digest("9"), p_id=reservation, p_reason=reason)["result"]

        self.assertEqual([cancel(held, " "), cancel(str(uuid.uuid4())), cancel(held), cancel(held)],
                         ["reason_required", "not_found", "cancelled", "unchanged"])
        event = self.call("ax_reservation_events", p_after=0, p_limit=500)["events"][-1]
        self.assertEqual((event["action"], event["detail"]["reason"]), ("operator_cancelled", "broken"))
        ended = self.reserve(1, 0, 2)
        self.change_end(1, ended, -1)
        self.assertEqual(cancel(ended), "finished")

    # ---------------------------------------------------------------- what callers see

    def test_names_are_for_the_member_and_for_owners(self):
        self.member(9, role="owner")
        self.reserve(1, 0, 2, EDIT)
        for viewer, mine, name in ((1, True, "Member 1"), (2, False, None), (9, False, "Member 1")):
            shown = self.page(viewer)["reservations"][0]
            self.assertEqual((shown["mine"], shown["name"], shown["bundle"], shown["amounts"]), (mine, name, "edit", EDIT))
        self.assertNotIn("Member 1", json.dumps(self.page(2)))

    def test_every_caller_gets_the_same_page(self):
        self.reserve(1, 1, 2)
        window = {"p_from": self.at(0), "p_to": self.at(3)}
        site = self.call("web_machines", p_token_hash=digest("1"), **window)
        self.assertEqual({**self.call("tcad_machines", p_linux_account="ssc01", **window), "now": site["now"]}, site)
        machine = site["machines"][0]
        self.assertEqual((machine["id"], machine["name"], machine["open"], machine["state"]), ("pc", "TCAD PC", True, None))
        self.assertEqual(machine["bundles"], [{"name": "all", "amounts": ALL}, {"name": "edit", "amounts": EDIT}])
        self.assertEqual({r["name"]: (r["capacity"], r["per_reservation"]) for r in machine["resources"]},
                         {"swb": (1, 1), "sdevice": (1, 1), "sprocess": (1, 1), "svisual": (1, 1), "sparallel": (1, 1),
                          "sde": (3, 1), "ram_gib": (36, 36)})
        for wrong in ((self.at(1), self.at(0)), (self.at(0), "infinity"), (None, self.at(0))):
            self.assertEqual(self.call("tcad_machines", p_linux_account="ssc01", p_from=wrong[0], p_to=wrong[1]),
                             {"result": "bad_time"})

    def test_what_begins_or_ends_soon(self):                                                    # 16
        soon = self.reserve(1, 0.25, 5, ram(8))
        ending = self.reserve(2, 1, 1.5, ram(1))
        self.reserve(3, 2, 4, ram(1))
        cancelled = self.reserve(3, 1.25, 1.75, ram(1))
        self.cancel(3, cancelled)
        def upcoming(minutes):
            answer = self.call("ax_upcoming_reservations", p_minutes=minutes)
            return [entry["id"] for entry in answer["reservations"]]
        self.assertEqual(upcoming(14), [])
        self.assertEqual(upcoming(15), [soon])
        self.assertEqual(upcoming(90), [soon, ending])
        entry = self.call("ax_upcoming_reservations", p_minutes=15)["reservations"][0]
        self.assertEqual({key: entry[key] for key in ("id", "slack_user_id")}, {"id": soon, "slack_user_id": "U0M01"})
        self.assertEqual(set(entry), {"id", "machine", "slack_user_id", "starts_at", "ends_at"})
        for minutes in (None, 0, 1441):
            self.assertEqual(self.call("ax_upcoming_reservations", expect=400, p_minutes=minutes)["code"], "22023")

    def test_the_events_can_be_read_piece_by_piece(self):
        held = self.reserve(1, 1, 2)
        self.cancel(1, held)
        events = self.call("ax_reservation_events", p_after=0, p_limit=1)["events"]
        events += self.call("ax_reservation_events", p_after=events[0]["id"], p_limit=500)["events"]
        self.assertEqual([(e["action"], e["reservation_id"], e["slack_user_id"]) for e in events],
                         [("booked", held, "U0M01"), ("cancelled", held, "U0M01")])
        self.assertNotIn("example.com", json.dumps(events))
        self.call("ax_reservation_events", expect=400, p_after=0, p_limit=501)

    # ---------------------------------------------------------------- at the same moment, and how fast

    def test_one_of_24_who_reserve_at_once_gets_the_pc(self):
        for number in range(10, 34):
            self.member(number)
        for _ in range(5):
            self.owner.execute("truncate ssc.reservations cascade")
            calls = [(RESERVE, (f"ssc{number}", Jsonb(ALL))) for number in range(10, 34)]
            self.assertEqual(sorted(race(self.stack.owner_url, calls)), ["booked"] + ["short"] * 23)

    def test_three_of_six_who_extend_at_once_get_the_seats(self):
        for number in range(10, 16):
            self.member(number)
        for _ in range(5):
            self.owner.execute("truncate ssc.reservations cascade")
            calls = [(EXTEND, (f"ssc{number}", self.reserve(number, 24 + number, 25 + number, ram(1))))
                     for number in range(10, 16)]
            self.assertEqual(sorted(race(self.stack.owner_url, calls)), ["changed"] * 3 + ["short"] * 3)

    def test_without_the_lock_more_than_one_gets_the_pc(self):
        url = scratch_database(self.stack)
        migrate(url, log=lambda _line: None)
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("insert into ssc.members (slack_user_id, email, linux_account, updated_by) "
                         "select 'U0M' || n, 'm' || n || '@example.com', 'ssc' || n, 'test' from generate_series(10, 11) n")
            without_locks(conn, "ssc._reserve")
        self.assertEqual(overlap(url, [(RESERVE, (f"ssc{number}", Jsonb(ALL))) for number in (10, 11)]),
                         ["booked", "booked"])

    def test_a_member_deactivated_at_the_same_moment_keeps_no_reservation(self):
        self.member(9, role="owner")
        for deactivate in (("select ssc.ax_set_active('U0M01', false, 'U0M09')", ()),
                           ("select ssc.op_update_member(%s, 1, 'member', 'ssc01', false, null, null)", (digest("9"),))):
            for _ in range(10):
                self.owner.execute("truncate ssc.reservations cascade")
                self.owner.execute("update ssc.members set active = true")
                race(self.stack.owner_url, [(RESERVE, ("ssc01", Jsonb(ALL))), deactivate])
                self.assertEqual(self.one("select count(*) from ssc.reservations where state = 'booked'"), 0)

    def test_an_extension_that_waited_for_the_deactivation_gets_nothing(self):
        self.member(9, role="owner")
        held = self.reserve(1, 0, 2)
        url = self.stack.owner_url
        with psycopg.connect(url) as extending, psycopg.connect(url) as deactivating, ThreadPoolExecutor(1) as pool:
            extending.execute("select now()")          # so its now() is before the end that the deactivation writes
            deactivating.execute("select ssc.ax_set_active('U0M01', false, 'U0M09')")
            answer = pool.submit(lambda: extending.execute(EXTEND, ("ssc01", held)).fetchone()[0])
            wait_for_lock(self.owner)
            deactivating.commit()
            self.assertEqual(answer.result(30), "no_account")
        self.assertEqual(self.one("select count(*) from ssc.reservations where ends_at > now()"), 0)

    def test_p95_with_250_reservations_is_under_20_ms(self):
        self.fill_calendar(250)
        times = []
        for _ in range(55):
            with self.owner.transaction(force_rollback=True):
                times.append(measure_db_call_ms(
                    self.owner, "ssc.tcad_reserve('ssc01', gen_random_uuid(), 'pc', now(), now() + interval '3 days', %s)",
                    (Jsonb(ALL),), expected_result="booked"))
        self.assertLessEqual(p95_ms(times[5:]), 20.0)
