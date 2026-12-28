"""Reserving an FPGA board by the day (SPEC-0005). The numbers beside the tests are its acceptance rows."""
import json
import uuid
from datetime import date, timedelta

from stack import DatabaseTest, digest

MONDAY = date(2026, 3, 2)
OWNER, ADMIN = 8, 9
SHELF, CODE = "synthetic-shelf-4711", "synthetic-code-0815"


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

    # ---------------------------------------------------------------- what is there

    def page(self, member: int, starts: int = 0, ends: int = 28) -> dict:
        return self.ask(member, "web_equipment", p_from=day(starts), p_to=day(ends))

    def board(self, member: int, label: str, starts: int = 0, ends: int = 28) -> dict:
        """What the page shows a member of one board."""
        (board,) = [item for item in self.page(member, starts, ends)["items"] if item["case_label"] == label]
        return board

    def mine(self, member: int) -> list[dict]:
        return self.page(member)["my_reservations"]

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
        self.reserve(1, "9", 20, 21)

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
        self.reserve(2, "8", 0, 2)

    def test_nobody_without_a_session(self):                                                    # 07
        self.owner.execute("update ssc.members set active = false where slack_user_id = 'U0M02'")
        window, one = {"p_from": day(0), "p_to": day(1)}, {"p_id": uuid.uuid4()}
        for function, arguments in {
                "web_equipment": window, "web_equipment_cancel": one,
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
