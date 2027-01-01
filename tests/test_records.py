"""Who reads which record, and what an owner does to them (SPEC-0004).

The numbers beside the tests are acceptance rows of SPEC-0004.
"""
from datetime import timedelta

from records import ADMIN, MEMBER, OWNER, TEAMMATE, RecordsTest, day, pdf, photo, record, sha
from stack import digest

EVERYBODY = (MEMBER, TEAMMATE, OWNER, ADMIN)


class ReadingTest(RecordsTest):
    def test_a_record_reads_as_its_source_wrote_it(self):                                      # 01
        self.open()
        project = self.assert_saved("sessions", record("p", kind="project", title="A project"))
        given = record("s", related=["p", "unknown"], fields={"Day": "Friday", "Topics": ["a", "b"]})
        session = self.assert_saved("sessions", given)
        answer = self.look(MEMBER, session)
        for name in ("kind", "title", "happened_on", "division", "fields", "body", "url"):
            self.assertEqual(answer[name], given[name], name)
        self.assertEqual((answer["id"], answer["generation"], answer["gone"], answer["files"]), (session, 2, False, []))
        self.assertEqual(answer["related"], [{"id": project, "title": "A project"}])
        self.assertEqual(self.look(MEMBER, 999), {"result": "not_found"})

    def test_a_running_team_is_read_by_the_team_and_the_owners(self):                          # 02
        self.open()
        self.open_chat()
        page, chat = self.assert_saved("sessions", record("s")), self.assert_saved("chat", day("2026-11-20"))
        self.assertEqual([member for member in EVERYBODY if self.sees(member, page)], list(EVERYBODY))
        self.assertEqual([member for member in EVERYBODY if self.sees(member, chat)], [TEAMMATE, OWNER, ADMIN])
        for member in (MEMBER, TEAMMATE):
            answer = self.page(member)
            self.assertEqual((answer["kinds"], answer["total"]), (["session"], 1), "a kind or a number tells it too")
        self.assertEqual(self.end_team(self.one("select ssc._today()")), {"result": "updated", "removed": 0})
        self.assertEqual([member for member in EVERYBODY if self.sees(member, chat)], list(EVERYBODY))
        self.assertEqual(self.end_team(None)["result"], "updated")
        self.assertFalse(self.sees(MEMBER, chat))

    def test_a_record_that_leads_to_a_running_team_does_not_name_it(self):                      # 02
        self.open()
        self.open_chat()
        chat = self.assert_saved("chat", day("2026-11-20"))
        session = self.assert_saved("sessions", record("s", related=["chat:2026-11-20"]))
        self.assertEqual(self.look(MEMBER, session)["related"], [])
        self.assertEqual(self.look(TEAMMATE, session)["related"][0]["id"], chat)
        self.assertEqual(self.read(TEAMMATE, session, place="slack")["related"], [])

    def test_the_bot_in_slack_reads_only_what_everybody_may(self):                              # 03
        self.open()
        self.open("papers", team={"name": "B"})
        page, running = self.assert_saved("sessions", record("s")), self.assert_saved("papers", record("p"))
        self.owner.execute("insert into ssc.team_members (team, member_id) values ('B', %s)", (TEAMMATE,))
        for member in (TEAMMATE, OWNER):
            self.assertEqual(self.read(member, running)["result"], "ok")
            self.assertEqual(self.read(member, running, place="slack"), {"result": "not_found"})
            self.assertEqual([found["id"] for found in self.find(member, "title of", place="slack")["records"]], [page])

    def test_the_bot_in_slack_gets_no_talk_at_all(self):                                       # 49
        self.open()
        self.open("old-talks", "import")
        talk = self.assert_saved("old-talks", day("2026-10-01", "old-talks", body="hello Needle"))
        page = self.assert_saved("sessions", record("s", body="a Needle", related=["old-talks:2026-10-01"]))
        for member in (MEMBER, OWNER):
            self.assertEqual([found["id"] for found in self.find(member, "needle")["records"]], [page, talk])
            for asked, expected in (({}, [page]), ({"p_kind": "chat"}, []), ({"p_kind": "session"}, [page])):
                found = self.find(member, "needle", place="slack", **asked)
                self.assertEqual([row["id"] for row in found["records"]], expected)
            self.assertEqual(self.read(member, talk, place="slack"), {"result": "not_found"})
            self.assertEqual(self.read(member, page)["related"][0]["id"], talk)
            self.assertEqual(self.read(member, page, place="slack")["related"], [])

    def test_nobody_else_reads_anything(self):                                                  # 04
        self.open()
        page = self.assert_saved("sessions", record("s"))
        self.owner.execute("update ssc.members set active = false where id = %s", (TEAMMATE,))
        for stranger in (TEAMMATE, 77):
            for function, arguments in (("web_records", {}), ("web_record", {"p_record": page})):
                body = self.call(function, expect=403, p_token_hash=digest(str(stranger)), **arguments)
                self.assertEqual(body["code"], "42501")
            for place in ("pc", "slack"):
                self.assertEqual(self.find(stranger, "one", place=place), {"result": "not_a_member"})
                self.assertEqual(self.read(stranger, page, place=place), {"result": "not_a_member"})
        self.assertEqual(self.read(MEMBER, page, place="web"), {"result": "not_a_member"})
        self.assertEqual(self.find(MEMBER, " "), {"result": "bad_request"})

    def test_an_image_is_shown_as_its_view(self):                                              # 05
        self.open()
        first = True
        files = [pdf("slides"), photo("party", "small", caption="We"), pdf("raw", media_type="image/heic"),
                 pdf("film", sha256=None, bytes=9_000, problem="too_big")]
        event = self.assert_saved("sessions", record("s", files=files))
        self.assertEqual({file["can_open"] for file in self.look(MEMBER, event)["files"]}, {False})
        self.owner.execute("update ssc.files set stored_at = now()")
        slides, party, raw, film = self.look(MEMBER, event)["files"]
        self.assertEqual(party, {"name": "party.jpg", "caption": "We", "problem": None, "sha256": sha("small"), "bytes": 5,
                                 "media_type": "image/webp", "can_open": True})
        self.assertEqual((slides["sha256"], slides["bytes"], slides["can_open"]), (sha("slides"), 10, True))
        self.assertFalse(raw["can_open"])
        for media_type in ("application/octet-stream", "image/jpeg", "application/octet-stream"):
            self.save("sessions", record("s", files=[pdf("late", media_type=media_type)]))
            self.owner.execute("update ssc.files set stored_at = now()")
            self.assertEqual(self.look(MEMBER, event)["files"][0]["can_open"], media_type != "image/jpeg" and first,
                             "what was once called an image is not opened without a view")
            first = False
        files[2]["view"] = {"sha256": sha("raw small"), "bytes": 5}
        self.assertEqual(self.save("sessions", record("s", files=files))["wanted"], [sha("raw small")])
        self.assertEqual(self.look(MEMBER, event)["files"][2]["sha256"], sha("raw small"))
        self.assertEqual([film[name] for name in ("sha256", "bytes", "problem", "can_open")],
                         [None, 9_000, "too_big", False])
        self.assertEqual(self.read(MEMBER, event)["files"], ["slides.pdf", "party.jpg", "raw.pdf", "film.pdf"])

    def test_the_list_has_pages_of_30_and_filters(self):                                       # 06
        self.open()
        for number in range(1, 32):
            self.save("sessions", record(f"s{number:02}", happened_on=f"2026-10-{number:02}", files=[pdf("slides")]))
        self.save("sessions", record("n", kind="notice", title="100% _SURE_", happened_on="2026-09-01"))
        self.save("sessions", record("old", happened_on="2026-08-31"))
        self.close("sessions", ["n"])
        first = self.page()
        self.assertEqual((first["generation"], first["generations"], first["kinds"], first["total"], first["teams"]),
                         (2, [2, 1], ["notice", "session"], 32, None))
        self.assertEqual(first["copied_at"], self.one("select to_jsonb(max(read_at)) from ssc.sources"))
        self.assertEqual([row["happened_on"] for row in first["records"][:2]], ["2026-10-31", "2026-10-30"])
        self.assertEqual((len(first["records"]), first["records"][0]["files"]), (30, 1))
        self.assertEqual([row["title"] for row in self.page(p_page=2)["records"]], ["Title of s01", "100% _SURE_"])
        self.assertEqual((self.page(p_page=3)["records"], self.page(p_page=3)["total"]), ([], 32))
        for asked, total in (({"p_kind": "notice"}, 1), ({"p_words": "0% _sure"}, 1), ({"p_words": "_"}, 1),
                             ({"p_words": "TWO"}, 32), ({"p_words": "two", "p_kind": "notice"}, 1), ({"p_words": ""}, 32),
                             ({"p_words": "nothing"}, 0), ({"p_generation": 1}, 1), ({"p_generation": 7}, 0)):
            with self.subTest(asked=asked):
                self.assertEqual(self.page(**asked)["total"], total)

    def test_the_list_leaves_out_talks_and_an_owner_can_ask_for_them(self):                    # 48
        self.open()
        self.open("old-talks", "import")
        for number in range(1, 32):
            self.save("old-talks", day(f"2026-10-{number:02}", "old-talks", title=f"Talk {number}", body="hello Needle"))
        self.save("sessions", record("s", body="a needle too", happened_on="2026-10-15"))
        self.assertEqual(self.save("old-talks", day("2026-08-31", "old-talks"))["result"], "created")   # all of generation 1
        for member in EVERYBODY:
            is_owner = member in (OWNER, ADMIN)
            with self.subTest(member=member):
                for asked in ({}, {"p_words": "needle"}):
                    page = self.page(member, **asked)
                    self.assertEqual(([row["title"] for row in page["records"]], page["total"]), (["Title of s"], 1))
                    self.assertEqual(page["kinds"], ["chat", "session"] if is_owner else ["session"])
                self.assertEqual(self.page(member, p_page=2)["records"], [])
                talks = [self.page(member, p_kind="chat", p_words="NEEDLE", p_page=page) for page in (1, 2)]
                self.assertEqual([(len(page["records"]), page["total"]) for page in talks],
                                 [(30, 31), (1, 31)] if is_owner else [(0, 0), (0, 0)])
                before = self.page(member, p_generation=1)
                self.assertEqual((before["generations"], before["total"], before["kinds"]), ([2, 1], 0, ["chat"] if is_owner else []))
                self.assertEqual({tuple(self.page(member, **asked)["left_out"]) for asked in (
                    {}, {"p_kind": "chat"}, {"p_kind": "session"}, {"p_generation": 7})}, {("chat",)})

    def test_a_member_still_finds_a_talk_with_the_ai_and_opens_its_link(self):                 # 48
        self.open("old-talks", "import")
        self.open_chat()
        old = self.assert_saved("old-talks", day("2026-10-01", "old-talks", body="hello Needle"))
        running = self.assert_saved("chat", day("2026-11-20", body="hello Needle"))
        for member, expected in ((MEMBER, [old]), (TEAMMATE, [running, old])):
            with self.subTest(member=member):
                for asked in ({}, {"p_kind": "chat"}):
                    self.assertEqual([row["id"] for row in self.find(member, "needle", **asked)["records"]], expected)
                for found in expected:
                    self.assertEqual(self.read(member, found)["body"], "hello Needle")
                    self.assertEqual(self.look(member, found)["body"], "hello Needle")
        self.assertEqual(self.look(MEMBER, running), {"result": "not_found"})

    def test_the_generation_is_that_of_the_team_then_the_source_then_the_date(self):           # 07
        for source, asked, generation in (
                ("by-date", {}, 2), ("by-source", {"generation": 1}, 1), ("team-later", {"team": {"name": "B"}}, 1),
                ("by-team", {"team": {"name": "B"}, "generation": 1}, 1)):
            self.assertEqual(self.open(source, "import", **asked)["result"], "ok")
            self.assert_saved(source, record(source))
        for source, generation in (("by-date", 2), ("by-source", 1), ("team-later", 1), ("by-team", 1)):
            self.assertEqual(self.look(OWNER, self.id_of(source))["generation"], generation, source)
        self.owner.execute("update ssc.generations set started_on = '2026-11-21' where number = 2")
        self.addCleanup(self.owner.execute, "update ssc.generations set started_on = '2026-09-01' where number = 2")
        self.assertEqual(self.look(OWNER, self.id_of("by-date"))["generation"], 1)

    def test_only_owners_get_the_list_of_teams(self):                                          # 06
        self.open_chat()
        self.assertEqual(self.page(OWNER)["teams"], [{"name": "A", "generation": None, "ended_on": None}])
        self.assertIsNone(self.page(TEAMMATE)["teams"])

    def test_the_ai_finds_ten_and_reads_20000_letters(self):                                   # 08
        self.open()
        body = "a" * 1_000 + "Needle" + "b" * 30_000
        for number in range(1, 13):
            self.save("sessions", record(f"s{number:02}", happened_on=f"2026-10-{number:02}", body=body))
        self.save("sessions", record("n", kind="notice", title="A needle", happened_on="2026-08-01"))
        found = self.find(MEMBER, "nEEDLE")["records"]
        self.assertEqual([row["happened_on"] for row in found], [f"2026-10-{number:02}" for number in range(12, 2, -1)])
        self.assertEqual(found[0]["excerpt"], "a" * 300 + "Needle" + "b" * 300)
        self.assertEqual(self.find(MEMBER, "needle", p_kind="notice")["records"][0]["excerpt"], "one\ntwo")
        self.assertEqual(len(self.find(MEMBER, "needle", p_generation=1)["records"]), 1)
        answer = self.read(MEMBER, found[0]["id"])
        self.assertEqual((answer["body"], answer["cut"]), (body[:20_000], True))
        self.assertFalse(self.read(MEMBER, self.id_of("n"))["cut"])


class WithdrawingTest(RecordsTest):
    def test_a_withdrawn_record_never_comes_back(self):                                        # 09
        self.open()
        page = self.assert_saved("sessions", record("s"))
        self.assertEqual(self.withdraw(page), {"result": "withdrawn"})
        self.assertEqual(self.withdraw(page), {"result": "already"})
        self.assertEqual(self.save("sessions", record("s", body="new")), {"result": "withdrawn"})
        self.assertEqual((self.page(OWNER)["total"], self.open()["withdrawn"]), (0, ["s"]))

    def test_a_withdrawn_record_takes_its_files_along(self):                                   # 09
        """Except what another record shows, also as another copy of the same picture."""
        self.open()
        files = [pdf("slides"), pdf("notes"), photo("party", "small"), photo("alone", "tiny")]
        page = self.assert_saved("sessions", record("s", files=files))
        self.assert_saved("sessions", record("t", files=[pdf("notes"), photo("edited", "small")]))
        self.withdraw(page)
        copy = self.save("sessions", record("u", files=files))
        self.assertEqual(sorted(copy["wanted"]), sorted(map(sha, ("notes", "party", "small"))))
        self.assertEqual([file["name"] for file in self.look(MEMBER, self.id_of("u"))["files"]],
                         ["notes.pdf", "party.jpg"])

    def test_a_withdrawn_line_never_comes_back(self):                                          # 09
        self.open()
        given = record("s", body="one\n  secret\ntwo\nsecret")
        page = self.assert_saved("sessions", given)
        self.assertEqual(self.withdraw(page, line="secret"), {"result": "withdrawn"})
        self.assertEqual(self.withdraw(page, line=" secret"), {"result": "already"})
        self.assertEqual(self.look(MEMBER, page)["body"], "one\ntwo")
        self.assertEqual(self.save("sessions", given)["result"], "unchanged")
        self.assert_saved("sessions", {**given, "body": "one\n\nsecret\nthree"}, "updated")
        self.assertEqual(self.look(MEMBER, page)["body"], "one\n\nthree")
        other = self.assert_saved("sessions", record("t", body="secret"))
        self.assertEqual(self.look(MEMBER, other)["body"], "secret")

    def test_a_day_whose_only_line_is_withdrawn_stays_away(self):                              # 09
        self.open_chat()
        chat = self.assert_saved("chat", day("2026-11-20"))
        self.assertEqual(self.withdraw(chat, line="21:03 참여자1: hello")["result"], "withdrawn")
        self.assertEqual(self.page(OWNER)["total"], 0)
        self.assertEqual(self.save("chat", day("2026-11-20"))["result"], "removed")
        self.assertEqual(self.page(OWNER)["total"], 0)

    def test_a_withdrawn_file_leaves_every_record(self):                                       # 09
        self.open()
        given = [record(name, files=[pdf("slides"), pdf("notes")]) for name in ("s", "t")]
        first, second = [self.assert_saved("sessions", one) for one in given]
        self.assertEqual(self.save_part("slides", b"x"), {"result": "ok"})
        self.assertEqual(self.withdraw(first, sha256=sha("slides")), {"result": "withdrawn"})
        self.assertEqual(self.withdraw(second, sha256=sha("slides")), {"result": "already"})
        for page in (first, second):
            self.assertEqual([file["name"] for file in self.look(MEMBER, page)["files"]], ["notes.pdf"])
        self.assertEqual(self.page()["records"][0]["files"], 1)
        self.assertEqual(self.save("sessions", given[0]), {"result": "unchanged", "wanted": [sha("notes")]})
        self.assertEqual(self.save_part("slides", b"x"), {"result": "not_wanted"})
        self.assertEqual(self.one("select count(*) from ssc.file_parts"), 0)

    def test_a_withdrawn_photo_takes_every_copy_of_the_picture_along(self):                    # 09
        """The same picture also comes with other metadata, and as the view that somebody saved from the site."""
        self.open()
        event = self.assert_saved("sessions", record("s", files=[photo("party", "small"),
                                                                 pdf("new", media_type="image/png")]))
        same = self.assert_saved("sessions", record("t", files=[photo("edited", "small"), photo("small", "smaller")]))
        self.assertEqual(self.withdraw(event, sha256=sha("small")), {"result": "withdrawn"})
        later = self.save("sessions", record("u", files=[photo("again", "small"), photo("party", "sharper"),
                                                         photo("new", "small")]))
        self.assertEqual(later["wanted"], [])
        for page in (event, same, self.id_of("u")):
            self.assertEqual(self.look(OWNER, page)["files"], [])

    def test_a_withdrawal_has_a_reason_and_an_owner(self):                                     # 10
        self.open()
        page = self.assert_saved("sessions", record("s", files=[pdf("slides")]))
        self.assertEqual(self.withdraw(page, reason=" "), {"result": "reason_required"})
        self.assertEqual(self.withdraw(page, line="three"), {"result": "not_found"})
        self.assertEqual(self.withdraw(page, sha256=sha("notes")), {"result": "not_found"})
        self.assertEqual(self.withdraw(999), {"result": "not_found"})
        self.assertEqual(self.withdraw(page, sha256=sha("slides"), line="one", expect=400)["code"], "22023")
        self.assertEqual(self.withdraw(page, line=" ", expect=400)["code"], "22023", "a blank line is not the record")
        self.assertEqual(self.withdraw(page, member=MEMBER, expect=403)["code"], "42501")
        self.assertEqual(self.sees(MEMBER, page), True)
        self.withdraw(page, sha256=sha("slides"))
        self.withdraw(page, line="one", reason="a phone number")
        self.withdraw(page)
        self.assertEqual(self.events(), [("file_withdrawn", sha("slides"), {"reason": "asked for"}),
                                         ("line_withdrawn", "s", {"reason": "a phone number"}),
                                         ("record_withdrawn", "s", {"reason": "asked for"})])

    def save_part(self, seed: str, content: bytes) -> dict:
        return self.call("ax_save_file_part", p_sha256=sha(seed), p_part=1, p_parts=1, p_content="\\x" + content.hex())

    def events(self) -> list[tuple]:
        return self.owner.execute("select action, target, detail from ssc.record_events e join ssc.members m "
                                  "on m.id = e.member_id and m.role = 'owner' order by e.id").fetchall()


class EndingTest(RecordsTest):
    def test_days_after_the_end_are_gone_for_everybody(self):                                  # 11
        self.open_chat()
        self.assertEqual(self.open("batch", "import", team={"name": "A"})["result"], "ok")
        before, after = self.assert_saved("chat", day("2026-11-20")), self.assert_saved("chat", day("2026-11-21"))
        paper = self.assert_saved("batch", record("doc", kind="document", happened_on="2026-11-25"))
        for last, days in (("2026-11-21", 0), ("2026-11-20", 1), ("2026-11-19", 2), (None, 0)):
            self.assertEqual(self.days_after(last), {"result": "ok", "days": days})
        self.assertTrue(self.sees(OWNER, after))
        self.assertEqual(self.end_team("2026-11-20"), {"result": "updated", "removed": 1})
        self.assertEqual(self.look(OWNER, after), {"result": "not_found"})
        self.assertEqual((self.sees(MEMBER, before), self.sees(MEMBER, paper)), (True, True))
        self.assertEqual(self.save("chat", day("2026-11-21")), {"result": "after_end"})
        self.assertEqual(self.end_team(None), {"result": "updated", "removed": 0})
        self.assert_saved("chat", day("2026-11-21"))
        self.assertEqual(self.events(), [{"removed": 1, "ended_on": "2026-11-20"}, {"removed": 0, "ended_on": None}])

    def test_a_chat_that_joins_an_ended_team_loses_the_days_after_the_end(self):               # 11
        self.open_chat()
        self.end_team("2026-11-20")
        self.assertEqual(self.open("batch", "import")["result"], "ok")
        self.assert_saved("batch", day("2026-11-21"))
        self.assertEqual(self.open("batch", "import", team={"name": "A"})["records"], [])

    def test_who_may_end_which_team_when(self):                                                # 12
        self.open_chat()
        tomorrow = self.one("select ssc._today()") + timedelta(days=1)
        self.assertEqual(self.end_team(tomorrow), {"result": "in_future"})
        self.assertEqual(self.end_team("2026-11-20", "B"), {"result": "not_found"})
        self.assertEqual((self.days_after(tomorrow), self.days_after("2026-11-20", "B")), ({"result": "in_future"}, {"result": "not_found"}))
        self.assertEqual(self.end_team(None), {"result": "unchanged"})
        for member in (MEMBER, TEAMMATE):
            self.assertEqual(self.end_team("2026-11-20", member=member, expect=403)["code"], "42501")
            self.assertEqual(self.days_after("2026-11-20", member=member, expect=403)["code"], "42501")
        self.assertEqual(self.events(), [])

    def events(self) -> list[dict]:
        return [detail for detail, in self.owner.execute(
            "select detail from ssc.record_events where (action, target) = ('team_ended_on', 'A') order by id")]
