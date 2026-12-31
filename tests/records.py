"""Helpers for the tests of the records (SPEC-0004)."""
import hashlib

from stack import DatabaseTest, digest

MEMBER, TEAMMATE, OWNER, ADMIN = 1, 2, 8, 9


def sha(seed: str) -> str:
    """The hash of a made-up file, or of a person."""
    return hashlib.sha256(seed.encode()).hexdigest()


def pdf(seed: str, **changed) -> dict:
    return {"key": f"key-{seed}", "name": f"{seed}.pdf", "caption": None, "sha256": sha(seed), "bytes": 10,
            "media_type": "application/pdf", "view": None, "problem": None, **changed}


def photo(seed: str, view: str, **changed) -> dict:
    return pdf(seed, name=f"{seed}.jpg", media_type="image/jpeg", view={"sha256": sha(view), "bytes": 5}, **changed)


def record(source_id: str, **changed) -> dict:
    """What ax-server sends of a session. A changed value of None is sent as null."""
    return {"source_id": source_id, "kind": "session", "title": f"Title of {source_id}", "happened_on": "2026-11-20",
            "division": "Circuit Design", "fields": {"Day": "Friday"}, "related": [], "body": "one\ntwo",
            "url": "https://example.com/page", "edited_at": "2026-11-21T02:10:00Z", "files": [], **changed}


def day(date: str, source: str = "chat", **changed) -> dict:
    """What ax-server sends of a day in a chat."""
    return record(f"{source}:{date}", **{"kind": "chat", "happened_on": date, "url": None, "edited_at": None,
                                         "body": "21:03 참여자1: hello", **changed})


class RecordsTest(DatabaseTest):
    """A test that starts with no record and four members: one, one of the team, an owner and an admin."""

    def setUp(self):
        super().setUp()
        self.owner.execute("truncate ssc.sources, ssc.teams, ssc.files, ssc.withdrawals restart identity cascade")
        self.member(MEMBER)
        self.member(TEAMMATE)
        self.member(OWNER, role="owner")
        self.member(ADMIN, role="admin")

    # ---------------------------------------------------------------- what ax-server does

    def open(self, name: str = "sessions", kind: str = "notion", *, account: int = ADMIN, **changed) -> dict:
        return self.call("ax_open_source", p_linux_account=f"ssc{account:02}",
                         p_source={"name": name, "kind": kind, "title": name, **changed})

    def open_chat(self, team: str = "A") -> None:
        """A running team with one channel, and TEAMMATE in it."""
        self.assertEqual(self.open("chat", "slack", team={"name": team})["result"], "ok")
        self.assertEqual(self.close("chat", people=[TEAMMATE])["result"], "ok")

    def save(self, source: str, given: dict, **participants: int) -> dict:
        return self.call("ax_save_record", p_source=source, p_record=given,
                         p_participants={sha(person): number for person, number in participants.items()})

    def assert_saved(self, source: str, given: dict, result: str = "created") -> int | None:
        """Returns the ID of the record, or None if it is gone."""
        self.assertEqual(self.save(source, given)["result"], result)
        return self.id_of(given["source_id"])

    def close(self, source: str, seen: list[str] | None = None, *, people: list[int] | None = None, **changed) -> dict:
        return self.call("ax_close_source", **{
            "p_source": source, "p_seen": [] if seen is None else seen,
            "p_people": people and [f"U0M{number:02}" for number in people], **changed})

    # ---------------------------------------------------------------- what the readers get

    def id_of(self, source_id: str) -> int | None:
        return self.one("select max(id) from ssc.records where source_id = %s", source_id)

    def page(self, member: int = MEMBER, **asked) -> dict:
        return self.call("web_records", p_token_hash=digest(str(member)), **asked)

    def look(self, member: int, record_id: int) -> dict:
        return self.call("web_record", p_token_hash=digest(str(member)), p_record=record_id)

    def find(self, member: int, words: str, *, place: str = "pc", **asked) -> dict:
        return self.call("ax_find_records", p_asker=self.name_in(place, member), p_place=place, p_words=words, **asked)

    def read(self, member: int, record_id: int, *, place: str = "pc") -> dict:
        return self.call("ax_read_record", p_asker=self.name_in(place, member), p_place=place, p_record=record_id)

    @staticmethod
    def name_in(place: str, member: int) -> str:
        return {"pc": "ssc", "slack": "U0M"}.get(place, "?") + f"{member:02}"

    def sees(self, member: int, record_id: int) -> bool:
        """Whether a member gets the record from each of the four functions. They must agree, but the list of the site has a
        talk only for an owner or above, who asks for talks."""
        title, kind = self.owner.execute("select title, kind from ssc.records where id = %s", (record_id,)).fetchone()
        answers = {
            self.look(member, record_id)["result"] == "ok",
            self.read(member, record_id)["result"] == "ok",
            record_id in [found["id"] for found in self.find(member, title)["records"]]}
        self.assertEqual(len(answers), 1, "the functions disagree")
        sees = answers.pop()
        lists = {asked: record_id in [found["id"] for found in self.page(member, p_words=title, p_kind=asked)["records"]]
                 for asked in (None, kind)}
        self.assertEqual(lists, {None: False, kind: sees and member in (OWNER, ADMIN)} if kind == "chat"
                         else {None: sees, kind: sees}, "the list of the site")
        return sees

    # ---------------------------------------------------------------- what an owner does

    def withdraw(self, record_id: int, *, sha256: str | None = None, line: str | None = None,
                 reason: str | None = "asked for", member: int = OWNER, **expected) -> dict:
        return self.call("op_withdraw", p_token_hash=digest(str(member)), p_record=record_id, p_sha256=sha256,
                         p_line=line, p_reason=reason, **expected)

    def days_after(self, day: str | None, team: str = "A", *, member: int = OWNER, **expected) -> dict:
        return self.call("op_days_after", p_token_hash=digest(str(member)), p_team=team, p_day=day, **expected)

    def end_team(self, ended_on: str | None, team: str = "A", *, member: int = OWNER, **expected) -> dict:
        return self.call("op_end_team", p_token_hash=digest(str(member)), p_team=team, p_ended_on=ended_on, **expected)
