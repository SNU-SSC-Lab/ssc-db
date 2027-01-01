"""1,500 random requests, with time that passes and use that comes and goes (SPEC-0002).

Every answer is compared with Rules, a slow and simple copy of the rules. After every step the database must keep
seven promises, which are checked on its rows and not with that copy.
"""
import random
import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from psycopg.types.json import Jsonb

from stack import ALL, EDIT, TcadTest, utc

HOUR = timedelta(hours=1)
IDLE = 3 * HOUR
GRACE = timedelta(minutes=10)
LONGEST = timedelta(days=3, minutes=5)          # the minutes are for clocks that are ahead
CAPACITY = {"swb": 1, "sdevice": 1, "sprocess": 1, "svisual": 1, "sparallel": 1, "sde": 3, "ram_gib": 36}
MEMBERS = range(1, 9)


@dataclass
class Reservation:
    id: uuid.UUID
    member: int
    starts: datetime
    ends: datetime
    amounts: dict
    used: datetime | None = None
    booked: bool = True

    def covers(self, moment: datetime) -> bool:
        return self.booked and self.starts <= moment < self.ends

    def last_in_use(self) -> datetime:
        return max(self.starts, self.used or self.starts)


@dataclass
class Takeover:
    target: Reservation
    member: int
    id: uuid.UUID
    ends: datetime
    amounts: dict
    asked: datetime
    closes: datetime
    heard: bool = False
    open: bool = True


def answer(result: str, **fields) -> dict:
    return {"result": result, **fields}


@dataclass
class Rules:
    """What the functions should answer. It looks at every moment at which anything changes."""
    now: datetime
    reservations: list[Reservation] = field(default_factory=list)
    takeovers: list[Takeover] = field(default_factory=list)

    def waiting(self) -> list[Takeover]:
        return [t for t in self.takeovers if t.open]

    def taken(self, resource: str, moment: datetime, skip: Reservation | None) -> int:
        amount = sum(r.amounts.get(resource, 0) for r in self.reservations if r is not skip and r.covers(moment))
        for t in self.waiting():
            if t.target is not skip and t.asked <= moment < t.ends:
                before = t.target.amounts.get(resource, 0) if t.target.covers(moment) else 0
                amount += max(t.amounts.get(resource, 0) - before, 0)
        return amount

    def short(self, starts: datetime, ends: datetime, amounts: dict, skip: Reservation | None = None) -> dict | None:
        changes = {starts}
        for r in self.reservations:
            changes |= {r.starts, r.ends}
        for t in self.waiting():
            changes |= {t.asked, t.ends}
        for moment in sorted(c for c in changes if starts <= c < ends):
            for resource in sorted(amounts):
                missing = self.taken(resource, moment, skip) + amounts[resource] - CAPACITY[resource]
                if missing > 0:
                    return answer("short", resource=resource, at=moment, missing=missing)
        return None

    def overlaps(self, member: int, starts: datetime, ends: datetime, skip: Reservation | None = None) -> dict | None:
        own = [(r.starts, r.ends, r.id) for r in self.reservations if r.member == member and r.booked and r is not skip]
        own += [(t.asked, t.ends, t.id) for t in self.waiting() if t.member == member]
        meeting = sorted(o for o in own if o[0] < ends and o[1] > starts and o[1] > self.now)
        return answer("overlaps", id=str(meeting[0][2])) if meeting else None

    @staticmethod
    def too_long(starts: datetime, ends: datetime) -> dict | None:
        return answer("too_long", max_days=3) if ends - starts > LONGEST else None

    def reserve(self, member: int, new: uuid.UUID, starts: datetime, ends: datetime, amounts: dict) -> dict:
        future = [r for r in self.reservations if r.member == member and r.booked and r.starts > self.now]
        refusal = (self.too_long(starts, ends) or starts > self.now and len(future) >= 2 and answer("too_many")
                   or self.overlaps(member, starts, ends) or self.short(starts, ends, amounts))
        if refusal:
            return refusal
        self.reservations.append(Reservation(new, member, starts, ends, amounts))
        return answer("booked")

    def cancel(self, r: Reservation) -> dict:
        if not r.booked:
            return answer("unchanged")
        if r.ends <= self.now:
            return answer("finished")
        if r.starts <= self.now:
            return answer("started")
        r.booked = False
        return answer("cancelled")

    def change_end(self, r: Reservation, ends: datetime) -> dict:
        if not r.booked or r.ends <= self.now:
            return answer("finished")
        if r.starts <= self.now:
            ends = max(ends, self.now)
        if ends <= r.starts:
            return answer("bad_time")
        if ends > r.ends:
            refusal = self.too_long(r.starts, ends) or self.overlaps(r.member, r.ends, ends, r) or self.short(r.ends, ends, r.amounts, r)
            if refusal:
                return refusal
        r.ends = ends
        self.settle(None)
        return answer("changed")

    def take_over(self, member: int, r: Reservation, new: uuid.UUID, ends: datetime, amounts: dict) -> dict:
        if r.member == member:
            return answer("mine")
        asked = next((t for t in self.waiting() if t.target is r), None)
        if not (asked and asked.member == member):
            booking = self.reserve(member, new, self.now, ends, amounts)
            if booking["result"] != "short":
                return booking
        if asked:
            return answer("already_asked", closes_at=asked.closes)
        if not r.covers(self.now):
            return answer("not_running")
        if r.last_in_use() > self.now - IDLE:
            return answer("in_use", last_used_at=r.used)
        refusal = ends <= self.now + GRACE and answer("bad_time") or self.short(self.now, ends, amounts, r)
        if refusal:
            return refusal
        self.takeovers.append(Takeover(r, member, new, ends, amounts, self.now, self.now + GRACE))
        return answer("asked", closes_at=self.now + GRACE)

    def use(self, uses: dict[int, datetime]) -> None:
        for t in self.waiting():
            if not t.heard and t.closes <= self.now:
                t.closes = self.now + GRACE
            t.heard = True
        for r in self.reservations:
            if r.member in uses and r.covers(self.now):
                r.used = max(uses[r.member], r.used or uses[r.member])
        self.settle(self.now)

    def deactivate(self, member: int) -> None:
        for t in self.waiting():
            t.open = t.open and t.member != member
        for r in self.reservations:
            if r.member == member and r.booked and r.ends > self.now:
                r.ends, r.booked = (self.now, True) if r.starts < self.now else (r.ends, False)
        self.settle(None)

    def settle(self, measured: datetime | None) -> None:
        for t in self.waiting():
            if t.target.last_in_use() > t.asked - IDLE:
                t.open = False
            elif not t.target.covers(self.now) or (measured and measured >= t.closes):
                t.open = False
                if t.ends > self.now:
                    t.target.ends = min(t.target.ends, self.now)
                    self.reservations.append(Reservation(t.id, t.member, self.now, t.ends, t.amounts))


class RandomSequenceTest(TcadTest):
    def setUp(self):
        super().setUp()
        for member in MEMBERS:
            self.member(member)
        self.member(99, role="owner")
        self.rng = random.Random(20261228)
        self.passed = timedelta(0)            # the story is this far ahead of the clock of the database
        self.rules = Rules(self.one("select now()"))
        self.truth: dict[uuid.UUID, datetime] = {}    # when each reservation was used last, as the PC measured it
        self.rows: dict[uuid.UUID, dict] = {}         # the reservations after the last step
        self.done: set[int] = set()                   # the takeovers that were done then
        self.counts = Counter()

    # ---------------------------------------------------------------- one step

    def ask(self, function: str, *arguments) -> dict | str:
        """Call a function with times of the story. Within one transaction now() stands still."""
        marks = ", ".join(["%s"] * len(arguments))
        given = [a - self.passed if isinstance(a, datetime) else Jsonb(a) if isinstance(a, dict) else a for a in arguments]
        body = self.one(f"select ssc.{function}({marks})", *given)
        if isinstance(body, dict):
            for name in ("at", "closes_at", "last_used_at"):
                if body.get(name):
                    body[name] = utc(body[name]) + self.passed
        return body

    def request(self) -> None:
        """One member asks for something, and the answer must be the one of the rules."""
        rng, rules = self.rng, self.rules
        rules.reservations = live = [r for r in rules.reservations if r.ends > rules.now - HOUR]
        running = [r for r in live if r.covers(rules.now)]
        idle = [r for r in running if r.last_in_use() <= rules.now - IDLE]
        without = sorted(set(MEMBERS) - {r.member for r in running})
        member = rng.choice(rng.choice((MEMBERS, without or MEMBERS)))
        account = f"ssc{member:02}"
        new = uuid.UUID(int=rng.getrandbits(128), version=4)
        amounts = {**rng.choice((ALL, EDIT)), "ram_gib": rng.choice((1, 8, 16, 24))}
        kind = rng.choices(("reserve", "take_over", "change_end", "cancel"), (35, 40, 20, 5))[0]
        actor = None
        if kind == "reserve" or not live:
            kind = "reserve"
            starts = rules.now + rng.choice((0, 0, 1, 5, 30, 60)) * HOUR
            arguments = member, new, starts, starts + rng.choice((0.1, 1, 4, 24, 72, 100)) * HOUR, amounts
            given = self.ask("tcad_reserve", account, new, "pc", *arguments[2:])
        elif kind == "take_over":
            target = rng.choice(rng.choice([some for some in (idle, idle, running, live) if some]))
            arguments = member, target, new, rules.now + rng.choice((0.1, 1, 6, 40, 100)) * HOUR, amounts
            given = self.ask("tcad_take_over", account, target.id, *arguments[2:])
        else:
            r = rng.choice(live)
            actor = r.id
            arguments = (r,) if kind == "cancel" else (r, r.ends + rng.choice((-200, -2, 0.05, 1, 12, 48)) * HOUR)
            given = self.ask(f"tcad_{kind}", f"ssc{r.member:02}", r.id, *arguments[1:])
        self.assertEqual(given, getattr(rules, kind)(*arguments), kind)
        self.counts[kind, given["result"]] += 1
        self.check(allowed={actor})

    def sample(self) -> None:
        """The PC measures: some members with a reservation use TCAD, and some did a while ago."""
        running = [r for r in self.rules.reservations if r.covers(self.rules.now)]
        uses = {r.member: self.rules.now - self.rng.choice((0, 0, 0.1, 2, 4)) * HOUR
                for r in running if self.rng.random() < 0.15}
        for r in running:
            if r.member in uses:
                self.truth[r.id] = max(uses[r.member], self.truth.get(r.id, uses[r.member]))
        due = [t for t in self.rules.waiting() if t.heard and t.closes <= self.rules.now]
        self.ask("tcad_sync", "pc", {
            "taken_at": self.one("select now()").isoformat(), "cpu_percent": 1, "ram_used_gib": 1, "ram_total_gib": 60,
            "disk_free_gib": 1, "accounts": [], "seats": [
                {"resource": "sde", "linux_account": f"ssc{member:02}", "last_used_at": (used - self.passed).isoformat()}
                for member, used in uses.items()]})
        self.rules.use(uses)
        self.check()
        for t in due:                                                            # 3: ten minutes, and only use saves
            state = self.one("select state from ssc.takeovers where new_id = %s order by id desc limit 1", t.id)
            used = self.truth.get(t.target.id, t.target.starts) > t.asked - IDLE
            self.assertEqual(state, "withdrawn" if used else "done")

    def deactivate(self) -> None:
        member = self.rng.choice(MEMBERS)
        theirs = {id for id, row in self.rows.items() if row["member"] == member}
        self.ask("ax_set_active", f"U0M{member:02}", False, "U0M99")
        self.owner.execute("update ssc.members set active = true")
        self.rules.deactivate(member)
        self.check(allowed=theirs)

    # ---------------------------------------------------------------- the seven promises

    def check(self, allowed: set = frozenset()) -> None:
        """allowed holds the reservations whose own member, or an owner, changed them in this step."""
        before, now = self.rows, self.rules.now
        self.rows = {row[0]: {"member": row[1], "starts": row[2] + self.passed, "ends": row[3] + self.passed,
                              "amounts": row[4], "booked": row[5]} for row in self.owner.execute(
            "select r.id, right(m.linux_account, 2)::int, starts_at, ends_at, amounts, state = 'booked' "
            "from ssc.reservations r join ssc.members m on m.id = r.member_id "
            "where ends_at > now() - interval '4 hours'")}                      # time passes by 3.5 hours at most
        done = {row[0] for row in self.owner.execute("select id from ssc.takeovers where state = 'done'")}
        takeovers = [(row[0], row[1], row[2] + self.passed, *row[3:]) for row in self.owner.execute(
            "select t.reservation_id, t.new_id, t.ends_at, t.amounts, t.state, e.id is not null "
            "from ssc.takeovers t left join ssc.reservation_events e "
            "  on e.actor = 'takeover:' || t.id and e.action = 'takeover_refused' "
            "where t.state = 'open' or t.id = any(%s)", (list(done - self.done),))]
        self.done = done
        live = [row for row in self.rows.values() if row["booked"] and row["ends"] > now]

        def taken(resource: str, moment: datetime, without: uuid.UUID | None = None) -> int:
            return sum(row["amounts"].get(resource, 0) for id, row in self.rows.items() if id != without
                       and row["booked"] and row["ends"] > now and row["starts"] <= moment < row["ends"])

        for resource, capacity in CAPACITY.items():                              # 1: never more than there is
            for row in live:
                self.assertLessEqual(taken(resource, row["starts"]), capacity)
        for id, row in before.items():                                           # 2: use protects
            if self.rows.get(id, row) != row and id not in allowed:
                in_use = max(row["starts"], self.truth.get(id, row["starts"]))
                self.assertGreaterEqual(now - in_use, IDLE, "somebody lost a reservation that was in use")
        for target, new, ends, amounts, state, refused in takeovers:
            if state == "done":                                                  # 4: it became a reservation, or why not
                self.assertTrue(refused or self.rows[new]["starts"] <= now < self.rows[new]["ends"])
            else:                                                                # 5: nobody else gets the held time
                for moment in [now] + [row["starts"] for row in live if now < row["starts"] < ends]:
                    for resource, amount in amounts.items():
                        self.assertLessEqual(taken(resource, moment, without=target) + amount, CAPACITY[resource])
        for member in MEMBERS:                                                   # 6: one at a time for each member
            own = sorted((row["starts"], row["ends"]) for row in live if row["member"] == member)
            for one, following in zip(own, own[1:]):
                self.assertLessEqual(one[1], following[0])
        for row in live:                                                         # 7: nothing lasts longer than allowed
            self.assertLessEqual(row["ends"] - row["starts"], LONGEST)

    def test_1500_requests_get_the_answers_of_the_rules(self):
        self.sample()
        for _ in range(1500):
            with self.owner.transaction():
                self.rules.now = self.one("select now()") + self.passed
                self.request()
                if self.rng.random() < 0.02:
                    self.deactivate()
            if self.rng.random() < 0.3:
                hours = self.rng.choice((0.05, 0.2, 3.5))
                self.pass_time(hours)
                self.passed += timedelta(hours=hours)
                with self.owner.transaction():
                    self.rules.now = self.one("select now()") + self.passed
                    self.sample()
        self.counts.update(("closed", state) for state, in self.owner.execute("select state from ssc.takeovers"))
        for case in (("reserve", "booked"), ("reserve", "short"), ("reserve", "overlaps"), ("reserve", "too_many"),
                     ("reserve", "too_long"), ("take_over", "too_long"), ("change_end", "too_long"),
                     ("take_over", "asked"), ("take_over", "booked"), ("take_over", "already_asked"), ("take_over", "in_use"),
                     ("take_over", "short"), ("change_end", "changed"), ("change_end", "short"), ("change_end", "overlaps"),
                     ("cancel", "cancelled"), ("closed", "done"), ("closed", "withdrawn")):
            self.assertGreaterEqual(self.counts[case], 5, f"{case} is too rare in {self.counts}")
