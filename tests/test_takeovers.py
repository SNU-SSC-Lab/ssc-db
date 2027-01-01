"""Taking over a reservation that nobody uses (SPEC-0002)."""
import uuid
from datetime import timedelta

from psycopg.types.json import Jsonb

from stack import ALL, EDIT, TcadTest, digest, measure_db_call_ms, p95_ms, race, utc

TEN_MINUTES = 1 / 6
LONGEST = 3 * 24


class DefectTest(TcadTest):
    """The defects 1 to 4 of the plan of 2026-12-28, each as its victim sees it."""

    def setUp(self):
        super().setUp()
        for number in range(1, 6):
            self.member(number)

    def test_defect_1_an_idle_holder_kept_the_pc_for_three_weeks(self):
        held = self.reserve(1, 0, LONGEST)
        self.pass_time(5)
        self.sync(("swb", 1, 4))
        self.assertEqual(self.take_over(2, held, 4)["result"], "asked")
        self.sync(("swb", 1, 4))
        self.pass_time(TEN_MINUTES)
        self.sync(("swb", 1, 4 + TEN_MINUTES))
        self.assertEqual([r["amounts"] for r in self.mine(2)], [ALL])
        self.assertEqual(self.mine(1), [])

    def test_defect_2_a_holder_who_never_came_could_not_be_replaced(self):
        held = self.reserve(1, 0, LONGEST)
        self.pass_time(3)
        self.sync()
        self.assertEqual(self.take_over(2, held, 4)["result"], "asked")
        self.sync()
        self.pass_time(TEN_MINUTES)
        self.sync()
        self.assertEqual([r["amounts"] for r in self.mine(2)], [ALL])

    def test_defect_3_a_deactivated_member_kept_the_reservations(self):
        self.member(9, role="owner")
        for number, deactivate in (
                (1, lambda: self.call("ax_set_active", p_slack_user_id="U0M01", p_active=False, p_actor="U0M09")),
                (2, lambda: self.call("op_update_member", p_token_hash=digest("9"), p_role="member", p_active=False,
                                      p_linux_account="ssc02", p_member_id=2, p_division=None, p_generation=None))):
            with self.subTest(number=number):
                self.owner.execute("truncate ssc.reservations cascade")
                self.reserve(number, 0, 24)
                self.reserve(number, 48, 72)
                self.assertEqual(deactivate(), "updated")
                self.reserve(3, 0, LONGEST)

    def test_defect_4_the_page_offered_what_the_action_refused(self):
        for holder in (1, 2, 3):
            self.reserve(holder, 0, 24, EDIT)
        self.pass_time(4)
        self.sync(("sde", 1, 4), ("sde", 2, 1), ("sde", 3, 4))
        self.take_over(4, self.mine(1)[0]["id"], 10, EDIT)
        shown = self.page(5)["reservations"]
        answers = [self.take_over(5, r["id"], 10, EDIT)["result"] for r in shown]
        self.assertEqual([r["can_take_over"] for r in shown], [False, False, True])
        self.assertEqual(answers, ["already_asked", "in_use", "asked"])


class TakeoverTest(TcadTest):
    """Member 1 holds the whole PC and left it four hours ago. Member 2 asks for it."""

    def setUp(self):
        super().setUp()
        for number in range(1, 4):
            self.member(number)
        self.member(9, role="owner")
        self.held = self.reserve(1, 0, 24)
        self.pass_time(4)
        self.sync()

    def ask(self, ends: float = 6, amounts: dict = ALL) -> str:
        """Returns the ID that the reservation of member 2 will have."""
        new = str(uuid.uuid4())
        self.assertEqual(self.take_over(2, self.held, ends, amounts, p_id=new)["result"], "asked")
        return new

    def later(self) -> None:
        """The PC hears of the takeover, ten minutes pass, and it tells that nobody came."""
        self.sync()
        self.pass_time(TEN_MINUTES)
        self.sync()

    def ids(self, member: int) -> list[str]:
        return [reservation["id"] for reservation in self.mine(member)]

    # ---------------------------------------------------------------- how it goes

    def test_the_one_before_is_told_and_has_ten_minutes(self):
        new = self.ask()
        told = self.sync()["takeovers"]
        self.assertEqual([(t["reservation_id"], t["linux_account"]) for t in told], [(self.held, "ssc01")])
        self.assertEqual(utc(told[0]["closes_at"]) - utc(told[0]["requested_at"]), timedelta(minutes=10))
        self.assertEqual(self.page(3)["reservations"][0]["takeover_closes_at"], told[0]["closes_at"])
        self.pass_time(TEN_MINUTES)
        self.sync(ago=0.01)                                       # measured just before the ten minutes were over
        self.assertEqual((self.ids(1), self.ids(2)), ([self.held], []))
        self.assertEqual(self.sync()["takeovers"], [])
        self.assertEqual((self.ids(1), self.ids(2)), ([], [new]))
        self.assertEqual(self.events()[1:], [("takeover_asked", "ssc01"), ("taken_over", "ssc01"), ("booked", "ssc02")])

    def test_who_uses_tcad_again_keeps_the_reservation(self):
        self.ask()
        self.pass_time(TEN_MINUTES)
        self.assertEqual(self.sync(("swb", 1, 0.1))["takeovers"], [])
        self.assertEqual((self.ids(1), self.ids(2)), ([self.held], []))
        self.assertEqual(self.events()[-1], ("takeover_withdrawn", "ssc02"))
        self.assertEqual(self.take_over(2, self.held, 6)["result"], "in_use")

    def test_a_use_just_before_the_question_counts_too(self):
        self.ask()
        self.pass_time(TEN_MINUTES)
        self.sync(("swb", 1, TEN_MINUTES + 0.005))
        self.assertEqual((self.ids(1), self.ids(2)), ([self.held], []))

    def test_the_ten_minutes_begin_when_the_pc_hears_of_it(self):
        new = self.ask()
        self.pass_time(0.5)
        told = self.sync()["takeovers"]
        self.assertEqual([(t["id"], round((utc(t["closes_at"]) - self.at(0)).total_seconds() / 60)) for t in told],
                         [(told[0]["id"], 10)])
        self.assertEqual((self.ids(1), self.ids(2)), ([self.held], []))
        self.pass_time(TEN_MINUTES)
        self.sync()
        self.assertEqual((self.ids(1), self.ids(2)), ([], [new]))

    def test_a_pc_whose_clock_is_ahead_ends_nothing_early(self):
        self.ask()
        self.sync()
        self.pass_time(0.1)
        self.sync(ago=-0.08)
        self.assertEqual(self.ids(1), [self.held])

    def test_extending_is_no_use(self):
        new = self.ask()
        self.assertEqual(self.change_end(1, self.held, 48), {"result": "changed"})
        self.later()
        self.assertEqual((self.ids(1), self.ids(2)), ([], [new]))

    def test_it_begins_at_once_when_the_one_before_ends_early(self):
        new = self.ask()
        self.change_end(1, self.held, -1)
        self.assertEqual(self.ids(2), [new])

    def test_it_begins_at_once_when_an_owner_cancels_the_one_before(self):
        new = self.ask()
        self.call("op_cancel", p_token_hash=digest("9"), p_id=self.held, p_reason="broken")
        self.assertEqual(self.ids(2), [new])

    def test_it_begins_at_once_when_the_one_before_is_deactivated(self):
        new = self.ask()
        self.call("ax_set_active", p_slack_user_id="U0M01", p_active=False, p_actor="U0M09")
        self.assertEqual(self.ids(2), [new])

    def test_it_begins_with_the_next_sample_when_the_one_before_runs_out(self):
        self.change_end(1, self.held, 0.05)
        new = self.ask()
        self.pass_time(0.06)
        self.sync()
        self.assertEqual(self.ids(2), [new])

    def test_a_deactivated_asker_leaves_the_one_before_alone(self):
        self.ask()
        self.call("ax_set_active", p_slack_user_id="U0M02", p_active=False, p_actor="U0M09")
        self.later()
        self.assertEqual(self.ids(1), [self.held])
        self.assertEqual(self.events()[-1], ("takeover_withdrawn", "ssc02"))

    def test_who_loses_the_account_leaves_the_place_too(self):
        def without_account(member: int) -> None:
            self.assertEqual(self.call("op_update_member", p_token_hash=digest("9"), p_member_id=member, p_role="member",
                                       p_linux_account=None, p_active=True, p_division=None, p_generation=None),
                             "updated")
        self.ask()
        without_account(2)
        self.later()
        self.assertEqual(self.ids(1), [self.held])
        self.assertEqual(self.events()[-1], ("takeover_withdrawn", None))
        self.reserve(1, 48, 50)
        without_account(1)
        self.reserve(3, 0, LONGEST)

    def test_the_one_before_stays_when_the_new_one_no_longer_fits(self):
        self.addCleanup(self.owner.execute,
                        "update ssc.resources set capacity = 36, per_reservation = 36 where name = 'ram_gib'")
        self.ask(amounts={**ALL, "ram_gib": 30})
        self.call("op_set_resource", p_token_hash=digest("9"), p_machine="pc", p_resource="ram_gib",
                  p_capacity=20, p_per_reservation=20)
        self.later()
        self.assertEqual((self.ids(1), self.ids(2)), ([self.held], []))
        self.assertEqual(self.events()[-1], ("takeover_refused", "ssc02"))

    def test_the_one_before_stays_when_the_pc_was_away_until_the_new_end(self):
        self.ask(ends=1)
        self.pass_time(2)
        self.later()
        self.assertEqual((self.ids(1), self.ids(2)), ([self.held], []))
        self.assertEqual(self.events()[-1], ("takeover_refused", "ssc02"))

    # ---------------------------------------------------------------- the answers

    def test_booked_at_once_when_there_is_room(self):
        self.assertEqual(self.take_over(2, self.held, 6, EDIT), {"result": "booked"})
        self.assertEqual(self.ids(1), [self.held])

    def test_a_question_is_answered_the_same_way_twice(self):
        new = str(uuid.uuid4())
        first = self.take_over(2, self.held, 6, p_id=new)
        again = {"result": "already_asked", "closes_at": first["closes_at"]}
        self.assertEqual(self.take_over(2, self.held, 6, p_id=new), again)
        self.assertEqual(self.take_over(2, self.held, 9), again)
        self.assertEqual(self.take_over(3, self.held, 6), again)

    def test_refusals_because_of_the_reservation(self):
        self.member(5, account=False)
        later = self.reserve(1, 30, 31)
        for member, target, result in ((2, str(uuid.uuid4()), "not_found"), (1, self.held, "mine"),
                                       (1, later, "mine"), (5, self.held, "no_account")):
            with self.subTest(result=result):
                self.assertEqual(self.take_over(member, target, 6), {"result": result})
        self.assertEqual(self.take_over(2, later, 31), {"result": "not_running"})
        self.sync(("swb", 1, 2.9))
        answer = self.take_over(2, self.held, 6)
        self.assertEqual((answer["result"], round((self.at(0) - utc(answer["last_used_at"])).total_seconds())),
                         ("in_use", 2.9 * 3600))

    def test_no_news_when_the_pc_is_silent_for_five_minutes(self):
        self.pass_time(0.09)
        self.assertFalse(self.page(2)["reservations"][0]["can_take_over"])
        self.assertEqual(self.take_over(2, self.held, 6), {"result": "no_news"})

    def test_a_takeover_lasts_three_days_at_most(self):
        self.assertEqual(self.take_over(2, self.held, LONGEST + 0.1), {"result": "too_long", "max_days": 3})
        new = self.ask(ends=LONGEST)
        self.later()
        self.assertEqual(self.ids(2), [new])

    def test_refusals_because_of_the_new_reservation(self):
        self.reserve(3, 5, 7, {**EDIT, "ram_gib": 20})
        own = self.reserve(2, 9, 10, EDIT)
        for ends, amounts, answer in (
                (8, {**ALL, "ram_gib": 17}, {"result": "short", "resource": "ram_gib", "missing": 1}),
                (9.5, ALL, {"result": "overlaps", "id": own}),
                (0.1, ALL, {"result": "bad_time"}),
                (-1, ALL, {"result": "bad_time"}),
                (4, {"swb": 1, "ram_gib": 8}, {"result": "out_of_range", "resource": None})):
            with self.subTest(answer=answer):
                given = self.take_over(2, self.held, ends, amounts)
                given.pop("at", None)
                self.assertEqual(given, answer)
        self.assertEqual(self.take_over(2, self.held, 6, p_id=self.held), {"result": "id_taken"})
        self.assertEqual(self.ids(1), [self.held])

    def test_a_closed_machine_takes_no_questions(self):
        self.addCleanup(self.owner.execute, "update ssc.machines set open = true, closed_reason = null")
        self.call("op_set_open", p_token_hash=digest("9"), p_machine="pc", p_open=False, p_reason="repair")
        self.assertFalse(self.page(2)["reservations"][0]["can_take_over"])
        self.assertEqual(self.take_over(2, self.held, 6), {"result": "closed", "reason": "repair"})

    def test_the_page_offers_nothing_to_who_has_a_reservation_now(self):
        own = self.reserve(3, 0.1, 1, EDIT)
        shown = {r["id"]: r["can_take_over"] for r in self.page(3)["reservations"]}
        self.assertEqual(shown, {self.held: False, own: False})
        self.assertEqual(self.take_over(3, self.held, 6), {"result": "overlaps", "id": own})

    # ---------------------------------------------------------------- the time that it holds

    def test_nobody_else_gets_the_time_while_it_is_open(self):
        self.change_end(1, self.held, 2)
        new = self.ask()
        self.assertEqual(self.try_to_reserve(3, 3, 4)["result"], "short")
        self.reserve(3, 6, 8)
        self.assertEqual(self.try_to_reserve(2, 5, 7, EDIT), {"result": "overlaps", "id": new})
        self.assertEqual(self.try_to_reserve(3, 9, 10, p_id=new), {"result": "id_taken"})
        self.later()
        self.assertEqual(self.ids(2), [new])

    def test_what_neither_of_the_two_needs_stays_free(self):
        self.ask(amounts={**ALL, "ram_gib": 20})
        self.assertEqual(self.try_to_reserve(3, 0, 6, {**EDIT, "ram_gib": 17})["result"], "short")
        self.reserve(3, 0, 6, {**EDIT, "ram_gib": 16})
        self.later()
        self.assertEqual(len(self.mine(2)), 1)

    def test_a_short_reservation_cannot_slip_in_before_it_begins(self):
        self.ask(amounts={**ALL, "ram_gib": 36})
        self.assertEqual(self.try_to_reserve(3, 0, 0.1, EDIT)["result"], "short")

    def test_one_of_ten_who_ask_at_once_is_first(self):
        for number in range(10, 20):
            self.member(number)
        results = race(self.stack.owner_url, [(
            "select ssc.tcad_take_over(%s, %s, gen_random_uuid(), now() + interval '6 hours', %s) ->> 'result'",
            (f"ssc{number}", self.held, Jsonb(ALL))) for number in range(10, 20)])
        self.assertEqual(sorted(results), ["already_asked"] * 9 + ["asked"])

    def test_a_deactivation_and_a_sample_at_the_same_moment_start_it_once(self):
        for _ in range(10):
            new = self.ask()
            self.sync()
            self.pass_time(TEN_MINUTES)
            sample = {"taken_at": self.at(0).isoformat(), "cpu_percent": 1, "ram_used_gib": 1, "ram_total_gib": 60,
                      "disk_free_gib": 1, "accounts": [], "seats": []}
            race(self.stack.owner_url, [("select ssc.ax_set_active('U0M01', false, 'U0M09')", ()),
                                        ("select ssc.tcad_sync('pc', %s) ->> 'result'", (Jsonb(sample),))])
            self.assertEqual(self.ids(2), [new])
            self.owner.execute("truncate ssc.reservations cascade")
            self.owner.execute("update ssc.members set active = true")
            self.open_session(1, 1)
            self.held = self.reserve(1, 0, 24)
            self.pass_time(4)
            self.sync()

    def test_p95_with_250_reservations_is_under_20_ms(self):
        self.fill_calendar(250)
        times = []
        for _ in range(55):
            with self.owner.transaction(force_rollback=True):
                times.append(measure_db_call_ms(
                    self.owner, "ssc.tcad_take_over('ssc02', %s, gen_random_uuid(), now() + interval '20 hours', %s)",
                    (self.held, Jsonb(ALL)), expected_result="asked"))
        self.assertLessEqual(p95_ms(times[5:]), 20.0)
