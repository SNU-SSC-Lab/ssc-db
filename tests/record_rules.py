"""A slow and simple copy of the rules of SPEC-0004, for tests/test_records_random.py."""
from dataclasses import dataclass, field
from datetime import date

from records import ADMIN, OWNER, pdf, photo, sha

KINDS = {"n1": "notion", "n2": "notion", "c1": "slack", "c2": "slack", "i1": "import", "i2": "import"}
TEAMS = ("A", "B", "C")
LINES = [f"line {number}" for number in range(6)]
# The last three show one picture: twice with other metadata, and once as the view that somebody saved from the site.
FILES = (*map(pdf, ("one", "two", "three", "four", "five", "six", "seven", "eight")),
         photo("party", "small"), photo("edited", "small"), photo("small", "tiny"))
PICTURE = {sha(seed) for seed in ("party", "edited", "small", "tiny")}
PERSONAL = "someone@example.com"


@dataclass
class Team:
    generation: int | None
    ended_on: date | None
    people: set[int] = field(default_factory=set)


@dataclass
class Source:
    kind: str
    team: str | None
    generation: int | None


def shown(file: dict) -> str:
    """The hash that the site gets of a file."""
    return (file["view"] or file)["sha256"]


@dataclass
class Rules:
    """What the functions should answer."""
    teams: dict[str, Team] = field(default_factory=dict)
    sources: dict[str, Source] = field(default_factory=dict)
    records: dict[str, dict] = field(default_factory=dict)        # as they were sent, with their source
    gone: set[str] = field(default_factory=set)
    withdrawn: set[str] = field(default_factory=set)              # source_ids and hashes
    lines: set[tuple[str, str]] = field(default_factory=set)

    def ended_on(self, source: str) -> date | None:
        team = self.sources[source].team
        return team and self.teams[team].ended_on

    def after_end(self, source: str, given: dict) -> bool:
        ended_on = self.ended_on(source)
        return given["kind"] == "chat" and bool(ended_on) and date.fromisoformat(given["happened_on"]) > ended_on

    def forget(self, source_id: str) -> None:
        del self.records[source_id]
        self.gone.discard(source_id)

    def forget_after_end(self) -> int:
        late = [name for name, given in self.records.items() if self.after_end(given["source"], given)]
        for name in late:
            self.forget(name)
        return len(late)

    def body(self, given: dict) -> str:
        return "\n".join(line for line in given["body"].split("\n") if (given["source_id"], line) not in self.lines)

    def files(self, given: dict) -> list[str]:
        return [file["name"] for file in given["files"] if file["sha256"] not in self.withdrawn]

    def content(self, source_id: str) -> tuple | None:
        given = self.records.get(source_id)
        return given and (given["source"], given["title"], given["happened_on"], self.body(given), given["files"])

    # ---------------------------------------------------------------- writing

    def open(self, name: str, team: str | None, generation: int | None, ended_on: date | None) -> str:
        kind = KINDS[name]
        channels = {source.team for other, source in self.sources.items() if other != name and source.kind == "slack"}
        if kind == "slack" and (not team or team in channels):
            return "bad_request"
        if team and team not in self.teams:
            self.teams[team] = Team(None, ended_on)
        if team and generation:
            self.teams[team].generation = generation
        self.sources[name] = Source(kind, team, generation)
        self.forget_after_end()
        return "ok"

    def save(self, source: str, given: dict) -> str:
        name = given["source_id"]
        if source not in self.sources:
            return "not_found"
        if name in self.withdrawn:
            return "withdrawn"
        if self.after_end(source, given):
            return "after_end"
        if PERSONAL in str(given):
            return "personal_data"
        before = self.content(name)
        if before and before[0] != source and {KINDS[before[0]], KINDS[source]} != {"notion"}:
            return "bad_request"
        self.records[name] = {**given, "source": source}
        self.gone.discard(name)
        if given["kind"] == "chat" and not self.body(given) and not given["files"]:
            self.forget(name)
            return "removed"
        return "created" if not before else "updated" if before != self.content(name) else "unchanged"

    def close(self, source: str, seen: list[str] | None, people: set[int] | None) -> dict:
        if source not in self.sources:
            return {"result": "not_found"}
        if people is not None and KINDS[source] != "slack":
            return {"result": "bad_request"}
        team = self.sources[source].team
        if team and people is not None:
            self.teams[team].people = people
        mine = {name for name, given in self.records.items() if given["source"] == source}
        went = mine - set(seen) - self.gone if seen is not None else set()
        back = mine & set(seen) & self.gone if seen is not None else set()
        self.gone = self.gone - back | went
        return {"result": "ok", "gone": len(went), "back": len(back)}

    def drop(self, source: str) -> dict:
        if source not in self.sources:
            return {"result": "not_found"}
        if KINDS[source] != "import":
            return {"result": "not_import"}
        mine = [name for name, given in self.records.items() if given["source"] == source]
        files = sum(len(self.records[name]["files"]) for name in mine)
        for name in mine:
            self.forget(name)
        del self.sources[source]
        return {"result": "dropped", "records": len(mine), "files": files}

    def withdraw(self, name: str, sha256: str | None, line: str | None) -> str:
        if name in self.withdrawn:
            return "already"
        given = self.records[name]
        if sha256:
            if not any(sha256 in (file["sha256"], shown(file)) for file in given["files"]):
                return "not_found"
            if sha256 in self.withdrawn:
                return "already"
            self.withdrawn |= PICTURE if sha256 in PICTURE else {sha256}
        elif line:
            if (name, line) in self.lines:
                return "already"
            if line not in given["body"].split("\n"):
                return "not_found"
            self.lines.add((name, line))
            if given["kind"] == "chat" and not self.body(given) and not given["files"]:
                self.forget(name)
        else:
            self.withdrawn.add(name)
            self.forget(name)
            shown_elsewhere = {file["sha256"] for other in self.records.values() for file in other["files"]}
            for file in given["files"]:
                same = PICTURE if file["sha256"] in PICTURE else {file["sha256"]}
                if not same & shown_elsewhere:
                    self.withdrawn |= same
        return "withdrawn"

    def end(self, team: str, ended_on: date | None, today: date) -> dict:
        if ended_on and ended_on > today:
            return {"result": "in_future"}
        if team not in self.teams:
            return {"result": "not_found"}
        if self.teams[team].ended_on == ended_on:
            return {"result": "unchanged"}
        self.teams[team].ended_on = ended_on
        return {"result": "updated", "removed": self.forget_after_end()}

    # ---------------------------------------------------------------- reading

    def generation(self, given: dict) -> int:
        source = self.sources[given["source"]]
        by_date = 1 if given["happened_on"] < "2026-09-01" else 2
        return source.team and self.teams[source.team].generation or source.generation or by_date

    def readable(self, reader: int | None) -> dict[str, dict]:
        """Every record that a member sees, or without a reader what the bot may tell in Slack: what everybody sees, and no talk."""
        def may(source: Source) -> bool:
            team = source.team and self.teams[source.team]
            return not team or bool(team.ended_on) or reader in (OWNER, ADMIN) or reader in team.people
        return {name: {"title": given["title"], "body": self.body(given), "files": self.files(given),
                       "generation": self.generation(given), "gone": name in self.gone}
                for name, given in self.records.items()
                if may(self.sources[given["source"]]) and (reader is not None or given["kind"] != "chat")}
