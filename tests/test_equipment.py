"""Reserving an FPGA board by the day (SPEC-0005). The numbers beside the tests are its acceptance rows."""
import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import psycopg
from psycopg.types.json import Jsonb

from stack import DatabaseTest, digest, wait_for_lock

MONDAY = date(2026, 3, 2)
OWNER, ADMIN = 8, 9
SHELF, CODE = "synthetic-shelf-4711", "synthetic-code-0815"
RESERVE = "select ssc.web_equipment_reserve(%s, gen_random_uuid(), %s, %s, %s) ->> 'result'"


def day(number) -> str | None:
    return (MONDAY + timedelta(days=number)).isoformat() if isinstance(number, int) else number


class EquipmentTest(DatabaseTest):
    """Days are counted from a Monday, which is today when a test begins. Boards are known by the label of their case.
    Members 1 to 4 have no account on the PC, member 8 is an owner and member 9 an admin."""

    def setUp(self):
        super().setUp()
        for clock in ("ssc._today", "ssc._equipment_now"):
            self.addCleanup(self.owner.execute, self.one("select pg_get_functiondef(%s::regproc)", clock))
        self.go_to(0)
        self.owner.execute("update ssc.equipment_items set condition = 'available', has_cable = case_label <> '36', "
                           "note = null, asset_code = null")
        self.owner.execute("update ssc.equipment_lockers set location = %s, passcode = %s", (SHELF, CODE))
        self.boards = dict(self.owner.execute("select case_label, id from ssc.equipment_items").fetchall())
        for number in range(1, 5):
            self.member(number, account=False)
        self.member(OWNER, role="owner")
        self.member(ADMIN, role="admin")

    def go_to(self, number: int, clock: str = "12:00") -> None:
        self.owner.execute(f"create or replace function ssc._today() returns date language sql stable "
                           f"as $$ select date '{day(number)}' $$")
        self.owner.execute(f"create or replace function ssc._equipment_now() returns timestamp language sql stable "
                           f"as $$ select ssc._today() + time '{clock}' $$")

    # ---------------------------------------------------------------- what a member does

    def ask(self, member: int, function: str, *, expect: int = 200, **arguments):
        return self.call(function, expect=expect, p_token_hash=digest(str(member)), **arguments)

    def try_to_reserve(self, member: int, board: str, starts, ends, *, reservation: str | None = None) -> str:
        return self.ask(member, "web_equipment_reserve", p_id=reservation or uuid.uuid4(), p_item=self.boards.get(board, 0),
                        p_starts_on=day(starts), p_ends_on=day(ends))["result"]

    def reserve(self, member: int, board: str, starts: int, ends: int) -> str:
        """Returns the ID of the new reservation."""
        reservation = str(uuid.uuid4())
        self.assertEqual(self.try_to_reserve(member, board, starts, ends, reservation=reservation), "booked")
        return reservation

    def cancel(self, member: int, reservation: str) -> str:
        return self.ask(member, "web_equipment_cancel", p_id=reservation)["result"]

    def pickup(self, member: int, reservation: str) -> str:
        return self.ask(member, "web_equipment_pickup", p_id=reservation)["result"]

    def give_back(self, member: int, reservation: str, *, cable: bool = True, usable: bool = True, note: str | None = None) -> str:
        return self.ask(member, "web_equipment_return", p_id=reservation, p_has_cable=cable, p_usable=usable,
                        p_note=note)["result"]

    def extend(self, member: int, reservation: str, ends) -> str:
        return self.ask(member, "web_equipment_extend", p_id=reservation, p_ends_on=day(ends))["result"]

    def borrow(self, member: int, board: str, starts: int, ends: int) -> str:
        """Goes to the first day of a new reservation and picks the board up. Returns its ID."""
        reservation = self.reserve(member, board, starts, ends)
        self.go_to(starts)
        self.assertEqual(self.pickup(member, reservation), "picked_up")
        return reservation

    # ---------------------------------------------------------------- what an owner does

    def assign(self, member_id: int, board: str, starts: int, ends: int, reason: str | None = "a second board for a team",
               *, asker: int = OWNER, reservation: str | None = None) -> str:
        return self.ask(asker, "op_equipment_reserve", p_id=reservation or uuid.uuid4(), p_member_id=member_id,
                        p_item=self.boards.get(board, 0), p_starts_on=day(starts), p_ends_on=day(ends), p_reason=reason)["result"]

    def resolve(self, reservation: str, action: str, *, cable: bool | None = None, reason: str | None = "seen at the locker",
                asker: int = OWNER) -> str:
        return self.ask(asker, "op_equipment_resolve", p_id=reservation, p_action=action, p_has_cable=cable,
                        p_reason=reason)["result"]

    def update_board(self, board: str, condition: str = "available", *, cable: bool = True, note: str | None = None,
                     asset_code: str | None = None, asker: int = OWNER) -> str:
        return self.ask(asker, "op_equipment_update_item", p_item=self.boards.get(board, 0), p_condition=condition,
                        p_has_cable=cable, p_note=note, p_asset_code=asset_code)["result"]

    def set_locker(self, location: str | None, passcode: str | None, *, asker: int = ADMIN, locker: str = "main",
                   expect: int = 200) -> dict:
        return self.ask(asker, "op_equipment_set_locker", expect=expect, p_locker=locker, p_location=location,
                        p_passcode=passcode)

    # ---------------------------------------------------------------- what is there

    def page(self, member: int, starts: int = 0, ends: int = 28) -> dict:
        return self.ask(member, "web_equipment", p_from=day(starts), p_to=day(ends))

    def board(self, member: int, label: str, starts: int = 0, ends: int = 28) -> dict:
        """What the page shows a member of one board."""
        (board,) = [item for item in self.page(member, starts, ends)["items"] if item["case_label"] == label]
        return board

    def mine(self, member: int) -> list[dict]:
        return self.page(member)["my_reservations"]

    def lockers(self, member: int) -> list[dict | None]:
        """What the page tells a member about the locker, for each own reservation."""
        return [reservation["locker"] for reservation in self.mine(member)]

    def events(self, *names: str) -> list[tuple]:
        """(event, board, member, detail) of these events, or of all."""
        return self.owner.execute(
            "select e.event, i.case_label, m.display_name, e.detail from ssc.equipment_events e "
            "left join ssc.equipment_items i on i.id = e.item_id left join ssc.members m on m.id = e.member_id "
            "where e.event = any(%s) or %s order by e.id", (list(names), not names)).fetchall()

    def id_of(self, member: int) -> int:
        return self.one("select id from ssc.members where slack_user_id = %s", f"U0M{member:02}")

    def status(self, reservation: str) -> str:
        return self.one("select status from ssc.equipment_reservations where id = %s", reservation)


class ReservingTest(EquipmentTest):
    def test_any_active_member_reserves_a_board_at_once(self):                                  # 01
        held = str(uuid.uuid4())
        self.assertEqual(self.try_to_reserve(1, "8", 1, 3, reservation=held), "booked")
        self.assertEqual([(r["id"], r["item_id"], r["starts_on"], r["ends_on"], r["status"]) for r in self.mine(1)],
                         [(held, self.boards["8"], day(1), day(3), "reserved")])
        self.assertEqual(self.try_to_reserve(1, "8", 1, 3, reservation=held), "unchanged")
        for changed in ((1, "8", 1, 4), (1, "9", 1, 3), (2, "8", 1, 3)):
            with self.subTest(changed=changed):
                self.assertEqual(self.try_to_reserve(*changed, reservation=held), "id_conflict")
        self.assertEqual(self.one("select count(*) from ssc.equipment_reservations"), 1)
        self.cancel(1, held)
        self.assertEqual(self.try_to_reserve(1, "8", 1, 3, reservation=held), "id_conflict")

    def test_how_long_and_how_far_ahead(self):                                                  # 02
        for starts, ends, result in ((0, 0, "booked"), (0, 6, "booked"), (0, 7, "out_of_range"), (28, 28, "booked"),
                                     (28, 34, "booked"), (29, 29, "out_of_range"), (-1, 0, "out_of_range"),
                                     (3, 2, "out_of_range"), (None, 3, "out_of_range"), (3, None, "out_of_range"),
                                     (3, "infinity", "out_of_range"), ("-infinity", 3, "out_of_range")):
            with self.subTest(starts=starts, ends=ends):
                self.owner.execute("truncate ssc.equipment_reservations cascade")
                self.assertEqual(self.try_to_reserve(1, "8", starts, ends), result)

    def test_a_member_has_one_board(self):                                                      # 03
        self.assertIsNone(self.page(1)["refusal"])
        held = self.reserve(1, "8", 3, 5)
        self.assertEqual(self.try_to_reserve(1, "9", 20, 21), "limit_reached")
        self.assertEqual(self.page(1)["refusal"], "limit_reached")
        self.assertEqual(self.cancel(1, held), "cancelled")
        held = self.borrow(1, "9", 3, 5)
        self.assertEqual(self.try_to_reserve(1, "8", 20, 21), "limit_reached")
        self.assertEqual(self.give_back(1, held), "returned")
        self.reserve(1, "9", 3, 4)

    def test_the_days_of_a_board_never_overlap(self):                                           # 04
        self.reserve(1, "8", 3, 5)
        for starts, ends in ((3, 5), (1, 3), (5, 8), (4, 4), (2, 6)):
            with self.subTest(starts=starts, ends=ends):
                self.assertEqual(self.try_to_reserve(2, "8", starts, ends), "overlap")
        self.reserve(2, "8", 1, 2)
        self.reserve(3, "8", 6, 7)
        self.reserve(4, "9", 3, 5)

    def test_a_board_that_is_not_there_or_not_available(self):                                  # 05
        self.assertEqual(self.try_to_reserve(1, "no such board", 0, 1), "not_found")
        for condition in ("broken", "lost", "retired"):
            self.owner.execute("update ssc.equipment_items set condition = %s where case_label = '8'", (condition,))
            self.assertEqual((self.try_to_reserve(1, "8", 0, 1), self.board(1, "8")["refusal"]), ("unavailable",) * 2)
        self.owner.execute("update ssc.equipment_lockers set passcode = null")
        self.assertEqual((self.try_to_reserve(1, "9", 0, 1), self.board(1, "9")["refusal"]), ("unavailable",) * 2)

    def test_only_the_member_cancels_and_only_before_the_pickup(self):                          # 06
        held = self.reserve(1, "8", 0, 2)
        self.assertEqual([self.cancel(2, held), self.cancel(OWNER, held), self.cancel(1, str(uuid.uuid4()))],
                         ["not_found"] * 3)
        self.assertEqual([self.cancel(1, held), self.cancel(1, held)], ["cancelled", "unchanged"])
        self.assertEqual(self.mine(1), [])
        held = self.borrow(2, "8", 0, 2)
        self.assertEqual(self.cancel(2, held), "already_picked_up")

    def test_nobody_without_a_session(self):                                                    # 07
        self.owner.execute("update ssc.members set active = false where slack_user_id = 'U0M02'")
        window, one = {"p_from": day(0), "p_to": day(1)}, {"p_id": uuid.uuid4()}
        for function, arguments in {
                "web_equipment": window, "web_equipment_cancel": one, "web_equipment_pickup": one,
                "web_equipment_return": {**one, "p_has_cable": True, "p_usable": True, "p_note": None},
                "web_equipment_extend": {**one, "p_ends_on": day(1)},
                "web_equipment_reserve": {**one, "p_item": 1, "p_starts_on": day(0), "p_ends_on": day(1)}}.items():
            for member in (2, 77):
                with self.subTest(function=function, member=member):
                    self.assertEqual(self.ask(member, function, expect=403, **arguments)["code"], "42501")

    def test_the_page_shows_ten_boards_and_only_the_days_of_others(self):                       # 08
        first, second = self.reserve(1, "8", 1, 3), self.reserve(2, "8", 10, 12)
        page = self.page(1)
        self.assertEqual((page["result"], page["today"]), ("ok", day(0)))
        self.assertEqual([(board["model"], board["case_label"], board["has_cable"]) for board in page["items"]],
                         [("Arty A7-100T", label, label != "36") for label in ("8", "9", "10", "11", "14", "36")]
                         + [("Nexys A7-100T", label, True) for label in ("n3", "n4", "n12", "n13")])
        own = {"starts_on": day(1), "ends_on": day(3), "mine": True, "id": first, "status": "reserved", "name": "Member 1"}
        others = {"starts_on": day(10), "ends_on": day(12), "mine": False, "id": None, "status": None, "name": None}
        self.assertEqual(self.board(1, "8")["reservations"], [own, others])
        self.assertEqual(self.board(OWNER, "8")["reservations"],
                         [{**own, "mine": False}, {**others, "id": second, "status": "reserved", "name": "Member 2"}])
        self.assertNotIn("Member 2", json.dumps(page))
        for starts, ends, shown in ((3, 9, [day(1)]), (4, 9, []), (4, 10, [day(10)]), (12, 12, [day(10)])):
            with self.subTest(starts=starts, ends=ends):
                self.assertEqual([r["starts_on"] for r in self.board(1, "8", starts, ends)["reservations"]], shown)
        for wrong in ((1, 0), (None, 1), (1, None)):
            self.assertEqual(self.ask(1, "web_equipment", expect=400, p_from=day(wrong[0]), p_to=day(wrong[1]))["code"],
                             "22023")

    def test_the_note_and_the_asset_code_are_for_owners(self):                                  # 08
        self.owner.execute("update ssc.equipment_items set note = 'loose jumper', asset_code = 'synthetic-1' "
                           "where case_label = '8'")
        seen = {member: (self.board(member, "8")["note"], self.board(member, "8")["asset_code"]) for member in (1, OWNER)}
        self.assertEqual(seen, {1: (None, None), OWNER: ("loose jumper", "synthetic-1")})


class PickupTest(EquipmentTest):
    def test_the_first_day_and_the_next(self):                                                  # 09
        for today, result, until in ((2, "too_early", 4), (3, "picked_up", 4), (4, "picked_up", 4), (5, "expired", None)):
            with self.subTest(today=today):
                self.owner.execute("truncate ssc.equipment_reservations cascade")
                self.go_to(0)
                held = self.reserve(1, "8", 3, 6)
                self.go_to(today)
                self.assertEqual([r["pickup_until"] for r in self.mine(1)], [day(until)] if until else [])
                self.assertEqual(self.pickup(1, held), result)
        self.assertEqual(self.pickup(2, held), "not_found")

    def test_one_day_is_picked_up_on_that_day(self):                                            # 09
        held = self.reserve(1, "8", 3, 3)
        self.go_to(3)
        self.assertEqual(self.mine(1)[0]["pickup_until"], day(3))
        self.go_to(4)
        self.assertEqual(self.pickup(1, held), "expired")

    def test_a_repeat_of_a_pickup_changes_nothing(self):                                        # 09
        held = self.borrow(1, "8", 0, 3)
        self.assertEqual(self.pickup(1, held), "unchanged")
        self.assertEqual(self.give_back(1, held), "returned")
        self.assertEqual(self.pickup(1, held), "unchanged")
        cancelled = self.reserve(1, "8", 0, 3)
        self.cancel(1, cancelled)
        self.assertEqual(self.pickup(1, cancelled), "expired")
        self.assertEqual([event for event, *_ in self.events()], ["booked", "picked_up", "returned", "booked", "cancelled"])

    def test_who_does_not_come_loses_the_board_to_the_next_without_the_control(self):           # 10
        missed = self.reserve(1, "8", 3, 9)
        self.go_to(4)
        self.assertEqual(self.try_to_reserve(2, "8", 5, 6), "overlap")
        self.go_to(5)
        self.assertEqual((self.mine(1), self.board(2, "8")["reservations"], self.page(1)["refusal"]), ([], [], None))
        self.reserve(2, "8", 5, 6)
        self.assertEqual(self.status(missed), "no_show")
        self.assertEqual(self.events("no_show"), [("no_show", "8", "Member 1", {})])
        self.reserve(1, "9", 5, 6)

    def test_who_does_not_come_may_reserve_another_board(self):                                 # 10
        missed = self.reserve(1, "8", 0, 6)
        self.go_to(2)
        self.reserve(1, "9", 2, 3)
        self.assertEqual((self.status(missed), self.cancel(1, missed)), ("no_show", "unchanged"))


class LateTest(EquipmentTest):
    def late(self) -> tuple[str, str]:
        """Member 1 has board 8 until day 3 and keeps it. Member 2 has it from day 4 to day 8. Returns both IDs."""
        self.owner.execute("truncate ssc.equipment_reservations cascade")
        self.go_to(0)
        return self.borrow(1, "8", 0, 3), self.reserve(2, "8", 4, 8)

    def test_the_next_one_waits_and_has_until_the_day_after_the_return(self):                   # 11
        for back, last in ((4, 5), (6, 7), (7, 8), (8, 8)):
            with self.subTest(back=back):
                late, waiting = self.late()
                self.go_to(back)
                self.assertEqual(self.pickup(2, waiting), "previous_not_returned")
                (own,) = self.mine(2)
                self.assertEqual((own["pickup_refusal"], own["pickup_until"], own["locker"]),
                                 ("previous_not_returned", day(8), None))
                self.assertEqual(self.give_back(1, late), "returned")
                self.go_to(last)
                (own,) = self.mine(2)
                self.assertEqual((own["pickup_refusal"], own["pickup_until"]), (None, day(last)))
                self.assertEqual(self.pickup(2, waiting), "picked_up")

    def test_the_time_after_a_late_return_ends_too(self):                                       # 11
        late, waiting = self.late()
        self.go_to(5)
        self.give_back(1, late)
        self.go_to(7)
        self.assertEqual((self.pickup(2, waiting), self.status(waiting)), ("expired", "no_show"))

    def test_a_board_that_never_comes_back_is_no_fault_of_the_next_one(self):                   # 12
        for closes in (lambda _: self.assertEqual(self.try_to_reserve(3, "8", 9, 9), "item_overdue"),
                       lambda waiting: self.assertEqual(self.pickup(2, waiting), "expired"),
                       lambda _: self.assertEqual(self.try_to_reserve(2, "9", 9, 9), "booked")):
            late, waiting = self.late()
            self.go_to(9)
            self.assertEqual(self.mine(2), [])
            closes(waiting)
            self.assertEqual(self.status(waiting), "cancelled")
            self.assertEqual(self.events("no_show", "cancelled_by_club"),
                             [("cancelled_by_club", "8", "Member 2", {"cause": "previous_not_returned"})])
            self.assertEqual(self.give_back(1, late), "returned")

    def test_who_is_late_gets_nothing_new_and_nobody_gets_the_board(self):                      # 13
        late = self.borrow(1, "8", 0, 3)
        self.assertEqual((self.page(1)["refusal"], self.board(3, "8")["refusal"]), ("limit_reached", None))
        self.go_to(4)
        self.assertEqual((self.page(1)["refusal"], self.board(3, "8")["refusal"]), ("has_overdue", "item_overdue"))
        self.assertEqual((self.try_to_reserve(1, "9", 5, 6), self.extend(1, late, 5)), ("has_overdue", "has_overdue"))
        self.assertEqual(self.try_to_reserve(3, "8", 20, 21), "item_overdue")
        self.assertEqual([r["ends_on"] for r in self.board(3, "8", 4, 9)["reservations"]], [day(3)])
        self.assertEqual(self.give_back(1, late), "returned")
        self.reserve(1, "9", 5, 6)
        self.reserve(3, "8", 4, 5)


class ReturnTest(EquipmentTest):
    def test_a_return_frees_the_board_on_the_same_day(self):                                    # 14
        held = self.borrow(1, "8", 0, 6)
        self.go_to(2)
        self.assertEqual(self.give_back(2, held), "not_found")
        self.assertEqual([self.give_back(1, held), self.give_back(1, held, usable=False, note="late thought")],
                         ["returned", "unchanged"])
        self.assertEqual(self.board(1, "8")["condition"], "available")
        self.borrow(2, "8", 2, 4)
        waiting = self.reserve(3, "9", 3, 4)
        self.assertEqual(self.give_back(3, waiting), "not_picked_up")
        self.cancel(3, waiting)
        self.assertEqual(self.give_back(3, waiting), "not_picked_up")

    def test_the_cable_is_asked_for_and_missed_once(self):                                      # 15
        for board, brought, missed, there in (("8", True, 0, True), ("8", False, 1, False), ("8", False, 0, False),
                                              ("8", True, 0, True), ("36", False, 0, False)):
            with self.subTest(board=board, brought=brought, missed=missed):
                self.owner.execute("truncate ssc.equipment_reservations cascade")
                self.give_back(1, self.borrow(1, board, 0, 1), cable=brought)
                self.assertEqual(self.events("cable_missing"), [("cable_missing", board, "Member 1", {})] * missed)
                self.assertEqual(self.board(1, board)["has_cable"], there)

    def test_a_board_that_does_not_work_goes_out_of_use(self):                                  # 16
        held = self.borrow(1, "8", 0, 2)
        waiting = [self.reserve(2, "8", 3, 4), self.reserve(4, "8", 5, 6)]
        other = self.reserve(3, "9", 3, 4)
        for note in (None, "  "):
            self.assertEqual(self.give_back(1, held, usable=False, note=note), "note_required")
        self.assertEqual(self.give_back(1, held, usable=False, note=" no power "), "returned")
        self.assertEqual([self.status(r) for r in (held, *waiting, other)], ["returned", "cancelled", "cancelled", "reserved"])
        self.assertEqual((self.board(OWNER, "8")["condition"], self.board(OWNER, "8")["note"]), ("broken", "no power"))
        self.assertEqual(self.events("returned_unusable", "cancelled_by_club"),
                         [("returned_unusable", "8", "Member 1", {"note": "no power"}),
                          ("cancelled_by_club", "8", "Member 2", {"cause": "broken"}),
                          ("cancelled_by_club", "8", "Member 4", {"cause": "broken"})])

    def test_a_return_answers_both_questions(self):                                             # 14
        held = self.borrow(1, "8", 0, 2)
        for wrong in ({"cable": None}, {"usable": None}):
            answer = self.ask(1, "web_equipment_return", expect=400, p_id=held, p_note="note",
                              p_has_cable=wrong.get("cable", True), p_usable=wrong.get("usable", True))
            self.assertEqual(answer["code"], "22023")
        self.assertEqual(self.status(held), "picked_up")


class ExtendTest(EquipmentTest):
    def test_from_the_day_before_the_end_for_up_to_seven_days(self):                            # 17
        held = self.borrow(1, "8", 0, 4)
        self.go_to(2)
        self.assertEqual(self.extend(1, held, 5), "too_early")
        self.assertEqual(self.extend(1, held, 4), "unchanged")
        self.go_to(3)
        for ends in (12, 3, None, "infinity"):
            with self.subTest(ends=ends):
                self.assertEqual(self.extend(1, held, ends), "out_of_range")
        self.assertEqual([self.extend(1, held, 11), self.extend(1, held, 11)], ["extended", "unchanged"])
        self.assertEqual([(r["id"], r["starts_on"], r["ends_on"]) for r in self.mine(1)], [(held, day(0), day(11))])
        self.assertEqual(self.extend(2, held, 12), "not_found")
        self.assertEqual(self.try_to_reserve(2, "8", 11, 12), "overlap")

    def test_twice_on_one_day_and_as_often_as_wanted(self):                                     # 17
        held = self.borrow(1, "8", 0, 1)
        for today, ends in ((1, 2), (1, 9), (9, 16), (15, 23)):
            self.go_to(today)
            self.assertEqual(self.extend(1, held, ends), "extended")
        self.assertEqual([detail for *_, detail in self.events("extended")],
                         [{"old_ends_on": day(old), "new_ends_on": day(new)} for old, new in ((1, 2), (2, 9), (9, 16), (16, 23))])

    def test_not_into_the_reservation_of_the_next(self):                                        # 18
        held = self.borrow(1, "8", 0, 2)
        waiting = self.reserve(2, "8", 5, 6)
        self.go_to(2)
        self.assertEqual([self.extend(1, held, ends) for ends in (5, 8, 4)], ["overlap", "overlap", "extended"])
        self.cancel(2, waiting)
        self.go_to(4)
        self.assertEqual(self.extend(1, held, 8), "extended")

    def test_only_a_board_that_is_there_and_not_late(self):                                     # 18
        waiting = self.reserve(1, "8", 1, 3)
        self.assertEqual(self.extend(1, waiting, 4), "not_picked_up")
        self.go_to(1)
        self.pickup(1, waiting)
        self.go_to(4)
        self.assertEqual(self.extend(1, waiting, 5), "has_overdue")
        self.give_back(1, waiting)
        self.assertEqual(self.extend(1, waiting, 5), "not_picked_up")


class LockerTest(EquipmentTest):
    LOCKER = {"location": SHELF, "passcode": CODE}

    def test_the_locker_is_shown_from_the_first_day_until_the_return(self):                     # 19
        held = self.reserve(1, "8", 2, 4)
        for today, shown in ((0, [None]), (1, [None]), (2, [self.LOCKER]), (3, [self.LOCKER]), (4, [])):
            self.go_to(today)
            self.assertEqual(self.lockers(1), shown, f"not picked up on day {today}")
        self.go_to(3)
        self.pickup(1, held)
        for today in (3, 4, 5, 30):
            self.go_to(today)
            self.assertEqual(self.lockers(1), [self.LOCKER], f"picked up, day {today}")
        self.give_back(1, held)
        self.assertEqual(self.lockers(1), [])

    def test_the_locker_is_not_shown_while_the_one_before_has_the_board(self):                  # 19
        late = self.borrow(1, "8", 0, 1)
        self.reserve(2, "8", 2, 5)
        self.go_to(2)
        self.assertEqual((self.lockers(1), self.lockers(2)), ([self.LOCKER], [None]))
        self.give_back(1, late)
        self.assertEqual((self.lockers(1), self.lockers(2)), ([], [self.LOCKER]))

    def test_the_locker_is_not_shown_after_a_cancellation(self):                                # 19
        held = self.reserve(1, "8", 0, 2)
        self.assertEqual(self.lockers(1), [self.LOCKER])
        self.cancel(1, held)
        self.assertEqual(self.lockers(1), [])


class OwnerTest(EquipmentTest):
    def test_an_owner_gives_a_member_a_second_board(self):                                      # 20
        self.reserve(1, "8", 0, 3)
        second = str(uuid.uuid4())
        self.assertEqual([self.assign(1, "9", 0, 3, reason) for reason in (None, " ")], ["reason_required"] * 2)
        self.assertEqual([self.assign(1, "9", 0, 3, reservation=second) for _ in range(2)], ["booked", "unchanged"])
        self.assertEqual(self.assign(1, "9", 0, 3, "another reason", reservation=second), "id_conflict")
        self.assertEqual(self.assign(1, "10", 0, 3), "booked")
        self.assertEqual([r["item_id"] for r in self.mine(1)], [self.boards[board] for board in ("8", "9", "10")])
        self.assertEqual(self.pickup(1, second), "picked_up")
        self.assertEqual(self.one("select array_agg(actor_id) from ssc.equipment_events where reservation_id = %s", second),
                         [self.id_of(OWNER), self.id_of(1)])

    def test_only_the_one_board_rule_yields_to_an_owner(self):                                  # 20
        self.borrow(1, "8", 0, 1)
        self.update_board("9", "broken")
        for changed, result in (((2, "8", 1, 3), "overlap"), ((2, "9", 0, 1), "unavailable"), ((2, "10", 0, 7), "out_of_range"),
                                ((2, "10", 29, 29), "out_of_range"), ((77, "10", 0, 1), "not_found"),
                                ((2, "no such board", 0, 1), "not_found")):
            with self.subTest(changed=changed):
                self.assertEqual(self.assign(*changed), result)
        self.go_to(2)
        self.assertEqual((self.assign(2, "8", 5, 6), self.assign(1, "10", 5, 6)), ("item_overdue", "has_overdue"))
        self.owner.execute("update ssc.members set active = false where id = 3")
        self.assertEqual(self.assign(3, "10", 5, 6), "not_found")

    def test_a_condition_that_changes_cancels_what_is_reserved(self):                           # 21
        for condition in ("broken", "lost", "retired"):
            with self.subTest(condition=condition):
                self.owner.execute("truncate ssc.equipment_reservations cascade")
                waiting = [self.reserve(1, "8", 0, 2), self.reserve(2, "8", 9, 10)]
                self.assertEqual([self.update_board("8", condition, note="as told") for _ in range(2)], ["updated", "unchanged"])
                self.assertEqual([self.status(r) for r in waiting], ["cancelled"] * 2)
                self.assertEqual(self.events("cancelled_by_club"),
                                 [("cancelled_by_club", "8", f"Member {member}", {"cause": condition}) for member in (1, 2)])
                self.assertEqual(self.events("marked_lost"),
                                 [("marked_lost", "8", None, {"reason": "as told"})] if condition == "lost" else [])
                self.assertEqual(self.update_board("8"), "updated")
                self.reserve(1, "8", 0, 2)

    def test_a_board_that_somebody_has_keeps_its_condition(self):                               # 21
        held = self.borrow(1, "8", 0, 2)
        self.assertEqual(self.update_board("8", "retired", note="to the department"), "has_active_loan")
        self.assertIsNone(self.board(OWNER, "8")["note"])
        self.assertEqual(self.update_board("8", cable=False, note="bent pin", asset_code="synthetic-1"), "updated")
        board = self.board(OWNER, "8")
        self.assertEqual((board["condition"], board["has_cable"], board["note"], board["asset_code"]),
                         ("available", False, "bent pin", "synthetic-1"))
        self.assertEqual(self.update_board("8", cable=True), "updated")
        self.assertEqual((self.board(OWNER, "8")["note"], self.board(OWNER, "8")["asset_code"]), (None, None))
        self.assertEqual(self.update_board("no such board"), "not_found")
        self.assertEqual(self.status(held), "picked_up")

    def test_an_owner_cancels_returns_and_gives_up(self):                                       # 22
        waiting, held, gone = self.reserve(1, "8", 5, 6), self.borrow(2, "9", 0, 1), self.borrow(3, "10", 0, 1)
        after = self.reserve(4, "10", 5, 6)
        returned = self.borrow(OWNER, "11", 0, 1)
        self.give_back(OWNER, returned)
        for reason in (None, " "):
            self.assertEqual(self.resolve(waiting, "cancel", reason=reason), "reason_required")
        for reservation, action in ((waiting, "return"), (waiting, "lost"), (held, "cancel"), (returned, "cancel"),
                                    (returned, "lost")):
            with self.subTest(action=action):
                self.assertEqual(self.resolve(reservation, action, cable=True), "not_allowed")
        for reservation, action, status in ((waiting, "cancel", "cancelled"), (held, "return", "returned"), (gone, "lost", "lost")):
            with self.subTest(action=action):
                self.assertEqual([self.resolve(reservation, action, cable=False) for _ in range(2)], ["resolved", "unchanged"])
                self.assertEqual(self.status(reservation), status)
        self.assertEqual(self.resolve(str(uuid.uuid4()), "cancel"), "not_found")
        seen = {"reason": "seen at the locker"}
        self.assertEqual(self.events("cancelled_by_club", "cable_missing", "marked_lost"),
                         [("cancelled_by_club", "8", "Member 1", {"cause": "operator", **seen}), ("cable_missing", "9", "Member 2", {}),
                          ("marked_lost", "10", "Member 3", seen), ("cancelled_by_club", "10", "Member 4", {"cause": "lost"})])
        self.assertEqual((self.board(1, "10")["condition"], self.status(after)), ("lost", "cancelled"))
        self.assertEqual(self.one("select return_note from ssc.equipment_reservations where id = %s", held), seen["reason"])
        for action, cable in (("return", None), ("sell", True), (None, True)):
            self.assertEqual(self.ask(OWNER, "op_equipment_resolve", expect=400, p_id=held, p_action=action, p_has_cable=cable,
                                      p_reason="no")["code"], "22023")

    def test_an_admin_sets_the_locker(self):                                                    # 23
        self.reserve(1, "8", 0, 1)
        self.assertEqual(self.set_locker(" shelf two ", " 2222 "), {"result": "updated"})
        self.assertEqual(self.lockers(1), [{"location": "shelf two", "passcode": "2222"}])
        self.assertEqual(self.set_locker("x", "y", locker="other"), {"result": "not_found"})
        for wrong in ((None, "1"), ("a", None), (" ", "1"), ("a", ""), ("a" * 201, "1"), ("a", "1" * 201)):
            with self.subTest(wrong=wrong):
                self.assertEqual(self.set_locker(*wrong), {"result": "bad_request"})
        self.assertEqual(self.lockers(1), [{"location": "shelf two", "passcode": "2222"}])
        self.assertEqual(self.owner.execute("select event, item_id, reservation_id, member_id, actor_id, detail "
                                            "from ssc.equipment_events where event <> 'booked'").fetchall(),
                         [("locker_updated", None, None, None, self.id_of(ADMIN), {})])
        self.assertEqual(self.one("select updated_by from ssc.equipment_lockers"), f"web:{self.id_of(ADMIN)}")

    def test_which_tier_may_do_what(self):                                                      # 24
        self.member(7, role="superadmin")
        held = self.reserve(1, "8", 0, 1)
        calls = {"op_equipment_update_item": {"p_item": 0, "p_condition": "available", "p_has_cable": True, "p_note": None,
                                              "p_asset_code": None},
                 "op_equipment_reserve": {"p_id": uuid.uuid4(), "p_member_id": 1, "p_item": 0, "p_starts_on": day(0),
                                          "p_ends_on": day(1), "p_reason": "team"},
                 "op_equipment_resolve": {"p_id": uuid.uuid4(), "p_action": "cancel", "p_has_cable": None, "p_reason": "no"},
                 "op_equipment_set_locker": {"p_locker": "none", "p_location": "a", "p_passcode": "b"}}
        for function, arguments in calls.items():
            may = (ADMIN, 7) if function == "op_equipment_set_locker" else (OWNER, ADMIN, 7)
            for asker in (1, OWNER, ADMIN, 7, 77):
                with self.subTest(function=function, asker=asker):
                    answer = self.ask(asker, function, expect=200 if asker in may else 403, **arguments)
                    self.assertEqual(answer.get("result", answer.get("code")), "not_found" if asker in may else "42501")
        self.assertEqual(self.status(held), "reserved")


class NoticesTest(EquipmentTest):
    def ax(self, after: int | None = 0, limit: int = 500, **changed) -> list[dict]:
        return self.call("ax_equipment_events", p_after=after, p_limit=limit)["events"]

    def daily(self) -> list[tuple]:
        """What a call of the control writes of the three daily notices, as (event, member, day)."""
        last = self.one("select coalesce(max(id), 0) from ssc.equipment_events")
        return [(e["event"], e["display_name"], e["on_date"]) for e in self.ax(last) if e["on_date"]]

    def test_the_daily_notices_come_once_a_day_from_nine_on(self):                              # 25
        late = self.borrow(1, "8", 0, 3)
        self.reserve(2, "8", 4, 8)
        self.reserve(3, "9", 0, 6)                          # never picked up, so nothing is due tomorrow
        for today, notices in ((1, []), (2, [("due_tomorrow", "Member 1", day(2))]), (3, []),
                               (4, [("overdue", "Member 1", day(4)), ("previous_overdue", "Member 2", day(4))]),
                               (5, [("overdue", "Member 1", day(5)), ("previous_overdue", "Member 2", day(5))])):
            for clock, expected in (("00:00", []), ("08:59:59", []), ("09:00", notices), ("09:01", []), ("23:59:59", [])):
                with self.subTest(today=today, clock=clock):
                    self.go_to(today, clock)
                    self.assertEqual(self.daily(), expected)
        self.give_back(1, late)
        self.go_to(6, "09:00")
        self.assertEqual(self.daily(), [])

    def test_a_day_that_the_control_missed_is_not_told_later(self):                             # 25
        self.borrow(1, "8", 0, 3)
        self.go_to(6, "10:00")
        self.assertEqual(self.daily(), [("overdue", "Member 1", day(6))])

    def test_who_extends_is_reminded_again(self):                                               # 25
        held = self.borrow(1, "8", 0, 1)
        self.assertEqual(self.daily(), [("due_tomorrow", "Member 1", day(0))])
        self.extend(1, held, 2)
        self.assertEqual(self.daily(), [])
        self.go_to(1)
        self.assertEqual(self.daily(), [("due_tomorrow", "Member 1", day(1))])

    def test_the_control_closes_what_is_past(self):                                             # 26
        missed, late = self.reserve(3, "9", 0, 6), self.borrow(1, "8", 0, 3)
        waiting = self.reserve(2, "8", 4, 5)
        self.go_to(6, "00:01")
        self.assertEqual([(e["event"], e["display_name"], e["detail"]) for e in self.ax()][-2:],
                         [("no_show", "Member 3", {}), ("cancelled_by_club", "Member 2", {"cause": "previous_not_returned"})])
        self.assertEqual([self.status(r) for r in (missed, late, waiting)], ["no_show", "picked_up", "cancelled"])
        self.assertEqual(len(self.ax()), len(self.events()))

    def test_the_events_can_be_read_piece_by_piece(self):                                       # 27
        held = self.borrow(1, "8", 0, 3)
        self.set_locker("shelf two", "2222")
        first = self.ax(None, 1)
        self.assertEqual({key: value for key, value in first[0].items() if key not in ("id", "at")},
                         {"event": "booked", "on_date": None, "detail": {}, "model": "Arty A7-100T", "case_label": "8",
                          "reservation_id": held, "starts_on": day(0), "ends_on": day(3), "slack_user_id": "U0M01",
                          "display_name": "Member 1"})
        rest = self.ax(first[0]["id"])
        self.assertEqual([(e["event"], e["case_label"], e["slack_user_id"]) for e in rest],
                         [("picked_up", "8", "U0M01"), ("locker_updated", None, None)])
        self.assertEqual(self.ax(rest[-1]["id"]), [])
        self.assertNotIn("example.com", json.dumps(first + rest))
        for limit in (None, 0, 501):
            self.assertEqual(self.call("ax_equipment_events", expect=400, p_after=0, p_limit=limit)["code"], "22023")

    def test_an_event_of_a_slow_writer_is_not_skipped(self):                                    # 27
        url = self.stack.owner_url
        with psycopg.connect(url) as slow, ThreadPoolExecutor(1) as pool:
            slow.execute(RESERVE, (digest("1"), self.boards["n13"], day(0), day(1)))
            self.reserve(2, "8", 0, 1)                      # its event is newer, and there before the other one
            answer = pool.submit(self.ax)
            wait_for_lock(self.owner)
            slow.commit()
            self.assertEqual([(e["event"], e["display_name"]) for e in answer.result(30)],
                             [("booked", "Member 1"), ("booked", "Member 2")])


class LeavingTest(EquipmentTest):
    def test_who_leaves_loses_what_waits_and_the_owners_hear_of_what_is_out(self):              # 28
        deactivations = (lambda: self.call("ax_set_active", p_slack_user_id="U0M01", p_active=False, p_actor="U0M08"),
                         lambda: self.ask(OWNER, "op_update_member", p_member_id=self.id_of(1), p_role="member",
                                          p_linux_account="", p_active=False, p_division="", p_generation=None))
        for deactivate in deactivations:
            self.owner.execute("truncate ssc.equipment_reservations cascade")
            self.owner.execute("update ssc.members set active = true, linux_account = 'ssc01' where slack_user_id = 'U0M01'")
            held = self.borrow(1, "8", 0, 3)
            self.assertEqual([self.assign(1, "9", 0, 3), self.assign(1, "9", 9, 9)], ["booked"] * 2)
            others = self.reserve(2, "9", 5, 6)
            self.assertEqual([deactivate(), deactivate()], ["updated", "unchanged"])
            self.assertEqual(self.owner.execute("select status, count(*) from ssc.equipment_reservations where member_id = %s "
                                                "group by 1 order by 1", (self.id_of(1),)).fetchall(),
                             [("cancelled", 2), ("picked_up", 1)])
            self.assertEqual((self.status(held), self.status(others)), ("picked_up", "reserved"))
            self.assertEqual(sorted(self.events("cancelled", "inactive_holder", "cancelled_by_club"), key=str),
                             [("cancelled", "9", "Member 1", {"cause": "member_inactive"})] * 2
                             + [("inactive_holder", "8", "Member 1", {})])
            self.owner.execute("insert into ssc.sessions (token_hash, member_id, expires_at) values (%s, %s, now() + interval '1 day') "
                               "on conflict do nothing", (digest("1"), self.id_of(1)))

    def test_a_list_of_changes_takes_every_member_who_leaves(self):                             # 28
        self.member(7, role="superadmin")
        held = [self.reserve(number, board, 0, 2) for number, board in ((1, "8"), (2, "9"), (3, "10"))]
        results = self.owner.execute("select result from ssc._change_members(null, 'cli:test', %s)", (Jsonb(
            [{"slack_user_id": "U0M02", "active": False}, {"slack_user_id": "U0M01", "active": False},
             {"slack_user_id": "U0M03", "division": "Digital"}]),)).fetchall()
        self.assertEqual(results, [("updated",)] * 3)
        self.assertEqual([self.status(r) for r in held], ["cancelled", "cancelled", "reserved"])

    def test_the_account_on_the_pc_does_not_matter(self):                                       # 28
        self.owner.execute("update ssc.members set linux_account = 'ssc01' where slack_user_id = 'U0M01'")
        held = self.reserve(1, "8", 0, 2)
        self.ask(OWNER, "op_update_member", p_member_id=self.id_of(1), p_role="member", p_linux_account="", p_active=True,
                 p_division="", p_generation=None)
        self.assertEqual(self.status(held), "reserved")
