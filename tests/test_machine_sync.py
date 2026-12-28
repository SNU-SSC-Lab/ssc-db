"""What the PC tells the database, what it gets back, and the calculations an owner stops (SPEC-0002)."""
import uuid

from psycopg.types.json import Jsonb

from stack import ALL, EDIT, TcadTest, digest, measure_db_call_ms, p95_ms, utc


class SampleTest(TcadTest):
    def test_the_page_shows_the_newest_sample(self):
        self.member(1)
        self.sync(ago=0.03, cpu_percent=1)
        self.sync(cpu_percent=70)
        self.sync(ago=0.02, cpu_percent=2)                                       # one that came late
        state = self.page(1)["state"]
        self.assertEqual((state["cpu_percent"], state["ram_used_gib"], state["ram_total_gib"]), (70, 9.5, 60))

    def test_one_sample_a_minute_is_kept_for_30_days(self):
        minute = self.one("select date_trunc('minute', now()) - interval '5 minutes'").isoformat()
        for second, cpu in (("10", 1), ("40", 2), ("20", 3)):
            self.sync(taken_at=minute.replace(":00+", f":{second}+"), cpu_percent=cpu)
        self.assertEqual(self.one("select array_agg(cpu_percent::int) from ssc.machine_samples"), [2])
        self.sync()
        self.pass_time(30 * 24 + 1)
        self.sync()
        self.assertEqual(self.one("select count(*) from ssc.machine_samples"), 1)

    def test_the_same_sample_twice_changes_nothing(self):
        self.member(1)
        self.reserve(1, 0, 2)
        seat = {"resource": "swb", "linux_account": "ssc01", "last_used_at": self.at(0)}
        sample = {"taken_at": self.at(0), "seats": [seat]}

        def rows() -> list:
            return [self.one(f"select jsonb_agg(r) from ssc.{table} r")
                    for table in ("machine_samples", "reservations", "reservation_events")]

        first, before = self.sync(**sample), rows()
        self.assertEqual({**self.sync(**sample), "now": first["now"]}, first)
        self.assertEqual(rows(), before)

    def test_who_holds_a_seat_is_for_the_holder_and_for_owners(self):
        for number in (1, 2):
            self.member(number)
        self.member(9, role="owner")
        self.sync(seats=[{"resource": "swb", "linux_account": "ssc01", "last_used_at": self.at(-2)},
                         {"resource": "sde", "linux_account": "ssc-admin", "last_used_at": self.at(0)}])

        def seats(viewer: int) -> list[tuple]:
            return [(s["resource"], s["holder"], s["holder_name"], s["linux_account"], s["idle_minutes"])
                    for s in self.page(viewer)["state"]["seats"]]

        self.assertEqual(seats(1), [("swb", "me", "Member 1", None, 120), ("sde", "other", None, None, 0)])
        self.assertEqual(seats(2), [("swb", "other", None, None, 120), ("sde", "other", None, None, 0)])
        self.assertEqual(seats(9), [("swb", "other", "Member 1", "ssc01", 120),
                                    ("sde", "other", "ssc-admin", "ssc-admin", 0)])

    def test_the_page_says_whose_calculation_an_owner_can_stop(self):
        for number, role in ((1, "member"), (2, "member"), (9, "owner")):
            self.member(number, role=role)
        self.reserve(1, 0, 2)
        self.sync(seats=[{"resource": "swb", "linux_account": account, "last_used_at": self.at(0)}
                         for account in ("ssc01", "ssc02")])
        for viewer, expected in ((9, [False, True]), (2, [False, False])):
            self.assertEqual([seat["can_stop"] for seat in self.page(viewer)["state"]["seats"]], expected)

    def test_a_malformed_sample_is_refused(self):
        seat = {"resource": "swb", "linux_account": "ssc01", "last_used_at": self.at(0)}
        no_zone = "2026-12-28T05:20:00"
        for wrong in ({"cpu_percent": -1}, {"cpu_percent": "NaN"}, {"ram_used_gib": None}, {"accounts": None},
                      {"taken_at": None}, {"taken_at": "infinity"}, {"taken_at": no_zone}, {"taken_at": self.at(1)},
                      {"seats": {}}, {"seats": ["swb"]}, *({"seats": [{**seat, **wrong_seat}]} for wrong_seat in (
                          {"resource": None}, {"linux_account": 1}, {"last_used_at": no_zone}, {"last_used_at": self.at(1)}))):
            with self.subTest(wrong=wrong):
                sample = {"taken_at": self.at(0), "cpu_percent": 1, "ram_used_gib": 1, "ram_total_gib": 60,
                          "disk_free_gib": 1, "accounts": [], "seats": [seat], **wrong}
                self.assertEqual(self.call("tcad_sync", expect=400, p_machine="pc", p_sample=sample)["code"], "22023")
        self.assertEqual(self.call("tcad_sync", expect=400, p_machine="pc", p_sample=[])["code"], "22023")
        self.assertEqual(self.one("select count(*) from ssc.machine_samples"), 0)

    def test_an_unknown_machine(self):
        sample = {"taken_at": self.at(0), "cpu_percent": 1, "ram_used_gib": 1, "ram_total_gib": 60, "disk_free_gib": 1,
                  "accounts": [], "seats": []}
        self.assertEqual(self.call("tcad_sync", p_machine="none", p_sample=sample), {"result": "not_found"})


class WorkTest(TcadTest):
    """The use of the seats, and what the PC gets to do."""

    def setUp(self):
        super().setUp()
        self.member(1)
        self.member(2)

    def last_used(self, reservation: str):
        """How many hours ago, or None."""
        return self.one("select round(extract(epoch from now() - last_used_at)) / 3600 from ssc.reservations "
                        "where id = %s", reservation)

    def test_the_latest_use_of_a_member_goes_to_the_running_reservation(self):
        running, later, other = self.reserve(1, 0, 2, EDIT), self.reserve(1, 3, 4, EDIT), self.reserve(2, 0, 2, EDIT)
        self.assertIsNone(self.last_used(running))
        self.sync(("sde", 1, 5), ("sde", 1, 1))
        self.assertEqual(self.last_used(running), 1)
        self.sync(("sde", 1, 4))
        self.assertEqual(self.last_used(running), 1)
        self.assertEqual((self.last_used(later), self.last_used(other)), (None, None))

    def test_the_pc_gets_what_runs_or_starts_within_a_day(self):
        running, soon = self.reserve(1, 0, 2), self.reserve(1, 23.9, 25, EDIT)
        self.reserve(2, 24.1, 26, EDIT)
        answer = self.sync()
        self.assertEqual([(r["id"], r["linux_account"], r["amounts"]) for r in answer["reservations"]],
                         [(running, "ssc01", ALL), (soon, "ssc01", EDIT)])
        self.assertEqual(answer["capacity"], {"swb": 1, "sdevice": 1, "sprocess": 1, "svisual": 1, "sparallel": 1,
                                              "sde": 3, "ram_gib": 36})
        self.assertEqual((answer["takeovers"], answer["stop_requests"]), ([], []))

    def test_an_hour_of_waiting_for_a_calculation_is_told_once(self):
        held = self.reserve(1, 0, 9)

        def wait(hours: float) -> list:
            self.sync(waiting=[{"reservation_id": reservation, "linux_account": account, "since": self.at(-hours)}
                               for reservation, account in ((held, "ssc02"), (held, "ssc-admin"), (uuid.uuid4(), "ssc02"))])
            return self.events()[1:]

        self.assertEqual(wait(0.9), [])
        self.assertEqual(wait(1), [("waiting_for_calculation", "ssc01")])
        self.assertEqual(wait(2), [("waiting_for_calculation", "ssc01")])
        detail = self.one("select detail from ssc.reservation_events order by id desc limit 1")
        self.assertEqual(set(detail["linux_accounts"]), {"ssc02", "ssc-admin"})
        self.assertEqual(round((self.at(0) - utc(detail["since"])).total_seconds() / 3600), 1)

    def test_waiting_is_told_of_reservations_that_run(self):
        over, later = self.reserve(1, 0, 1), self.reserve(2, 5, 6)
        self.pass_time(2)
        self.sync(waiting=[{"reservation_id": r, "linux_account": "ssc03", "since": self.at(-1)} for r in (over, later)])
        self.assertNotIn("waiting_for_calculation", [action for action, _ in self.events()])

    def test_who_waits_for_a_calculation_does_not_lose_the_reservation(self):
        held = self.reserve(1, 0, 24)
        self.pass_time(4)
        self.sync(waiting=[{"reservation_id": held, "linux_account": "ssc-admin", "since": self.at(-4)}])
        self.assertEqual(self.take_over(2, held, 6)["result"], "in_use")
        self.pass_time(3)
        self.sync()
        self.assertEqual(self.take_over(2, held, 6)["result"], "asked")

    def test_p95_with_250_reservations_is_under_50_ms(self):
        self.fill_calendar(250)
        self.reserve(1, 0, 20, EDIT)
        seats = [{"resource": "sde", "linux_account": f"ssc{number:02}", "last_used_at": self.at(0).isoformat()}
                 for number in range(1, 31)]
        times = []
        for _ in range(55):
            sample = {"taken_at": self.at(0).isoformat(), "cpu_percent": 1, "ram_used_gib": 1, "ram_total_gib": 60,
                      "disk_free_gib": 1, "accounts": [], "seats": seats}
            times.append(measure_db_call_ms(self.owner, "ssc.tcad_sync('pc', %s)", (Jsonb(sample),), expected_result="ok"))
        self.assertLessEqual(p95_ms(times[5:]), 50.0)


class StopTest(TcadTest):
    """Member 1 runs a calculation. Member 9 is an owner."""

    def setUp(self):
        super().setUp()
        self.member(1)
        self.member(9, role="owner")

    def stop(self, account: str = "ssc01", reason: str = "the next one waits", machine: str = "pc") -> str:
        return self.call("tcad_stop_calculation", p_linux_account="ssc09", p_machine=machine, p_account=account,
                         p_reason=reason)["result"]

    def test_an_owner_asks_and_the_pc_answers(self):
        self.sync(("sdevice", 1, 0))
        self.assertEqual((self.stop(), self.stop()), ("asked", "already_asked"))
        self.assertEqual(self.events(), [("calculation_stop_asked", "ssc01")])
        asked = self.sync(("sdevice", 1, 0))["stop_requests"]
        self.assertEqual([(s["linux_account"], s["reason"]) for s in asked], [("ssc01", "the next one waits")])
        self.assertEqual(self.sync(stopped=[asked[0]["id"]])["stop_requests"], [])
        self.assertEqual(self.stop(), "nothing_runs")

    def test_a_new_reservation_ends_the_request(self):
        self.sync(("sdevice", 1, 0))
        self.assertEqual(self.stop(), "asked")
        self.reserve(1, 0, 2)
        self.assertEqual(self.sync(("sdevice", 1, 0))["stop_requests"], [])
        self.assertEqual(self.stop(), "has_reservation")

    def test_an_account_without_a_member_can_be_stopped(self):
        self.sync(seats=[{"resource": "sprocess", "linux_account": "ssc-admin", "last_used_at": self.at(0)}])
        self.assertEqual(self.call("op_stop_calculation", p_token_hash=digest("9"), p_machine="pc",
                                   p_account="ssc-admin", p_reason="forgotten"), {"result": "asked"})

    def test_refusals(self):
        self.assertEqual((self.stop(reason=" "), self.stop(machine="none"), self.stop()),
                         ("reason_required", "not_found", "no_news"))
        held = self.reserve(1, 0, 2)
        self.sync(("sdevice", 1, 0))
        self.assertEqual(self.stop(), "has_reservation")
        self.call("op_cancel", p_token_hash=digest("9"), p_id=held, p_reason="over")
        self.pass_time(0.1)
        self.assertEqual(self.stop(), "no_news")

    def test_only_an_owner_may(self):
        self.sync(("sdevice", 1, 0))
        for account in ("ssc01", "ssc99"):
            self.assertEqual(self.call("tcad_stop_calculation", p_linux_account=account, p_machine="pc",
                                       p_account="ssc01", p_reason="mine"), {"result": "forbidden"})
        body = self.call("op_stop_calculation", expect=403, p_token_hash=digest("1"), p_machine="pc",
                         p_account="ssc01", p_reason="mine")
        self.assertEqual(body["code"], "42501")
