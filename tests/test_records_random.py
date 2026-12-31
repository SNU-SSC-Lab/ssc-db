"""1,000 random steps of ax-server and the owners, and what every reader gets after them (SPEC-0004).

Every answer is compared with Rules, a slow and simple copy of the rules. After every step somebody asks for
everything, on the site, with an AI or through the bot in Slack, and must get what Rules says.
"""
import random
from collections import Counter
from datetime import date, timedelta

from psycopg.types.json import Jsonb

from record_rules import FILES, KINDS, LINES, PERSONAL, TEAMS, Rules, shown
from records import ADMIN, MEMBER, OWNER, TEAMMATE, RecordsTest, day, record
from stack import digest

READERS = (MEMBER, TEAMMATE, 3, OWNER, ADMIN)


class RandomRecordsTest(RecordsTest):
    def setUp(self):
        super().setUp()
        self.member(3)
        self.rng = random.Random(20261229)
        self.rules = Rules()
        self.today = self.one("select ssc._today()")
        self.dates = [str(self.today - timedelta(days=days)) for days in range(2, 8)] + ["2026-08-15"]
        self.ids: dict[str, int] = {}                 # of each source_id, the ID that it had last
        self.counts = Counter()

    # ---------------------------------------------------------------- one step

    def ask(self, function: str, *arguments) -> dict:
        given = [Jsonb(a) if isinstance(a, dict) else a for a in arguments]
        return self.one(f"select ssc.{function}({', '.join(['%s'] * len(given))})", *given)

    def given(self, source: str) -> dict:
        """A record that a source of this kind may have. The few pages of Notion are in both of its sources."""
        rng, kind = self.rng, KINDS[source]
        body = "\n".join(rng.sample(LINES, rng.choice((0, 1, 2, 4))))
        content = {"body": body, "files": rng.sample(FILES, rng.choice((0, 0, 1, 2))), "url": None}
        if kind == "slack" or kind == "import" and rng.random() < 0.5:
            when = rng.choice(self.dates)
            given = day(when, source, **content)
        else:
            name = f"{kind}-{rng.randrange(8)}"
            given = record(name, happened_on=rng.choice(self.dates), title=f"{name} {rng.randrange(3)}", **content)
        if rng.random() < 0.05:
            place = rng.choice(("title", "body", "fields", "name", "caption"))
            given |= ({place: PERSONAL} if place in ("title", "body") else {"fields": {"Host": PERSONAL}}
                      if place == "fields" else {"files": [{**FILES[0], place: PERSONAL}]})
        return given

    def open_one(self) -> None:
        name = self.rng.choice(list(KINDS))
        team = self.rng.choice(TEAMS[:2]) if KINDS[name] == "slack" else (
            self.rng.choice((None, *TEAMS)) if KINDS[name] == "import" else None)
        generation = self.rng.choice((None, None, 1, 2))
        ended_on = self.a_day() if team and KINDS[name] == "import" and self.rng.random() < 0.3 else None
        answer = self.ask("ax_open_source", {
            "name": name, "kind": KINDS[name], "title": name, "generation": generation,
            "team": team and {"name": team, "ended_on": ended_on and str(ended_on)}}, f"ssc{ADMIN:02}")
        self.compare("open", answer["result"], self.rules.open(name, team, generation, ended_on))

    def save_one(self) -> None:
        source = self.rng.choice(list(KINDS))
        given = self.given(source)
        answer = self.ask("ax_save_record", source, given)["result"]
        self.compare("save", answer, self.rules.save(source, given))
        if answer in ("created", "updated", "unchanged"):                 # the same again changes nothing
            rows = self.rows()
            self.compare("save", self.ask("ax_save_record", source, given)["result"], "unchanged")
            self.assertEqual(self.rows(), rows)

    def close_one(self) -> None:
        source = self.rng.choice(list(KINDS))
        everything = sorted(self.rules.records)
        seen = None if self.rng.random() < 0.3 else self.rng.sample(everything, len(everything) // 2)
        people = None if self.rng.random() < 0.5 else set(self.rng.sample((MEMBER, TEAMMATE, 3), 1))
        gone = self.one("select count(*) from ssc.records where gone_at is not null")
        answer = self.ask("ax_close_source", source, seen, None if seen is not None else "timeout",
                          people and [f"U0M{number:02}" for number in people])
        self.compare("close" if seen is not None else "failed", answer, self.rules.close(source, seen, people))
        if seen is None:
            self.assertEqual(self.one("select count(*) from ssc.records where gone_at is not null"), gone)

    def drop_one(self) -> None:
        source = self.rng.choice(list(KINDS))
        before = self.rules.sources.get(source)
        sent = [given for given in self.rules.records.values() if given["source"] == source]
        looks = [self.look_as_owner(given["source_id"]) for given in sent]
        answer = self.ask("ax_drop_source", source, f"ssc{ADMIN:02}")
        self.compare("drop", answer, self.rules.drop(source))
        if answer["result"] == "dropped" and self.rng.random() < 0.7:     # the same import comes again as it was
            again = {"name": source, "kind": "import", "title": source, "generation": before.generation,
                     "team": before.team and {"name": before.team}}
            self.assertEqual(self.ask("ax_open_source", again, f"ssc{ADMIN:02}")["result"],
                             self.rules.open(source, before.team, before.generation, None))
            for given in sent:
                self.assertEqual(self.ask("ax_save_record", source, given)["result"], self.rules.save(source, given))
            self.assertEqual([self.look_as_owner(given["source_id"]) for given in sent], looks)

    def withdraw_one(self) -> None:
        name = self.rng.choice(sorted(self.ids))
        if name not in self.rules.records and name not in self.rules.withdrawn:
            return
        file, line = self.rng.choices(
            ((None, None), (shown(self.rng.choice(FILES)), None), (None, self.rng.choice(LINES))), (1, 1, 6))[0]
        answer = self.ask("op_withdraw", digest(str(OWNER)), self.ids[name], file, line, "asked for")
        self.compare("withdraw", answer["result"], self.rules.withdraw(name, file, line))

    def end_one(self) -> None:
        team, ended_on = self.rng.choice(TEAMS), self.rng.choice((None, self.a_day(), self.today + timedelta(days=30)))
        told = self.ask("op_days_after", digest(str(OWNER)), team, ended_on)
        answer = self.ask("op_end_team", digest(str(OWNER)), team, ended_on)
        if answer["result"] == "updated":
            self.assertEqual(told, {"result": "ok", "days": answer["removed"]})
        self.compare("end", answer, self.rules.end(team, ended_on, self.today))

    def a_day(self) -> date:
        return self.today - timedelta(days=self.rng.randrange(2, 8))

    def compare(self, step: str, given: dict | str, expected: dict | str) -> None:
        self.assertEqual(given, expected, step)
        self.counts[step, given if isinstance(given, str) else given["result"]] += 1

    def rows(self) -> tuple[int, int, int]:
        return tuple(self.one(f"select count(*) from ssc.{table}") for table in ("records", "record_files", "files"))

    def look_as_owner(self, name: str) -> dict:
        look = self.ask("web_record", digest(str(OWNER)), self.id_of(name))
        return {key: value for key, value in look.items() if key not in ("id", "copied_at", "gone")}

    # ---------------------------------------------------------------- what the readers get

    def check(self) -> None:
        self.ids |= dict(self.owner.execute("select source_id, id from ssc.records").fetchall())
        reader, place = self.rng.choice(READERS), self.rng.choice(("site", "pc", "slack"))
        expected = self.expected(None if place == "slack" else reader)
        if place == "site":
            self.assertEqual(self.on_the_site(reader), expected)
        else:
            self.assertEqual(self.by_the_ai(reader, place), expected)
            words = self.rng.choice(LINES)
            having = {self.ids[name] for name, one in expected.items() if words in one["body"]}
            answer = self.ask("ax_find_records", self.name_in(place, reader), place, words)
            found = {one["id"] for one in answer["records"]}
            self.assertEqual((found - having, len(found)), (set(), min(10, len(having))))
        self.assertFalse(self.one(                                        # nobody, not even an owner, has a later day
            "select exists (select from ssc.records r join ssc.sources s on s.name = r.source "
            "join ssc.teams t on t.name = s.team where r.kind = 'chat' and r.happened_on > t.ended_on)"))

    def expected(self, reader: int | None) -> dict[str, dict]:
        readable = self.rules.readable(reader)
        for name, one in readable.items():
            self.assertNotIn(name, self.rules.withdrawn)
            self.assertFalse({(name, line) for line in one["body"].split("\n")} & self.rules.lines)
        return readable

    def on_the_site(self, reader: int) -> dict[str, dict]:
        listed = {}
        for generation in (1, 2):
            for kind in (None, "chat"):
                pages = [self.ask("web_records", digest(str(reader)), generation, kind, None, page) for page in (1, 2)]
                rows = [row for page in pages for row in page["records"]]
                self.assertEqual(pages[0]["total"], len(rows))            # so few that two pages are enough
                self.assertEqual({row["kind"] == "chat" for row in rows} - {kind == "chat"}, set())
                listed |= {row["id"]: (row["title"], generation, row["files"]) for row in rows}
        looks = self.each("ssc.web_record(%s, id)", digest(str(reader)))
        is_listed = {look["id"] for look in looks.values() if look["kind"] != "chat" or reader in (OWNER, ADMIN)}
        self.assertEqual(is_listed, set(listed))
        for look in looks.values():
            self.assertFalse({file["sha256"] for file in look["files"]} & self.rules.withdrawn)
            look["files"] = [file["name"] for file in look["files"]]
            if look["id"] in is_listed:
                self.assertEqual(listed[look["id"]], (look["title"], look["generation"], len(look["files"])))
        return self.known_to_the_rules(looks)

    def by_the_ai(self, reader: int, place: str) -> dict[str, dict]:
        return self.known_to_the_rules(
            self.each("ssc.ax_read_record(%s, %s, id)", self.name_in(place, reader), place))

    @staticmethod
    def known_to_the_rules(looks: dict[str, dict]) -> dict[str, dict]:
        return {name: {key: look[key] for key in ("title", "body", "files", "generation", "gone")}
                for name, look in looks.items()}

    def each(self, call: str, *arguments) -> dict[str, dict]:
        """The answers of a function about every record that there ever was, as far as they are ok."""
        answers = self.owner.execute(f"select name, {call} from unnest(%s::text[], %s::bigint[]) as known (name, id)",
                                     (*arguments, list(self.ids), list(self.ids.values())))
        return {name: answer for name, answer in answers if answer["result"] == "ok"}

    def test_1000_steps_give_what_the_rules_say(self):                                          # 26
        steps = {self.save_one: 60, self.open_one: 12, self.close_one: 10, self.end_one: 8, self.withdraw_one: 12,
                 self.drop_one: 5}
        for step in self.rng.choices(list(steps), list(steps.values()), k=1000):
            if self.ids or step != self.withdraw_one:
                step()
                self.check()
        for step, results in {
                "save": ("created", "updated", "unchanged", "removed", "withdrawn", "after_end", "personal_data", "not_found",
                         "bad_request"),
                "open": ("ok", "bad_request"), "close": ("ok",), "failed": ("ok",), "drop": ("dropped", "not_import"),
                "withdraw": ("withdrawn", "already", "not_found"), "end": ("updated", "in_future")}.items():
            for result in results:
                self.assertGreaterEqual(self.counts[step, result], 5, f"{step} {result} is too rare in {self.counts}")
