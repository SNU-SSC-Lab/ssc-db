"""How ax-server copies a source into the database (SPEC-0004).

The numbers beside the tests are acceptance rows of SPEC-0004.
"""
from concurrent.futures import ThreadPoolExecutor

import psycopg
from psycopg.types.json import Jsonb

from ssc_db.migrate import migrate
from records import ADMIN, MEMBER, OWNER, TEAMMATE, RecordsTest, day, pdf, photo, record, sha
from stack import digest, overlap, scratch_database, wait_for_lock

SAVE = "select ssc.ax_save_record(%s, %s) ->> 'result'"
END = "select ssc.op_end_team(%s, 'A', '2026-11-20') ->> 'result'"
WITHDRAW = "select ssc.op_withdraw(%s, %s, %s, %s, 'asked for') ->> 'result'"
PART = "select ssc.ax_save_file_part(%s, 1, 2, 'x') ->> 'result'"
# Put together here, so that no scanner takes them for real ones.
PERSONAL = ("someone@example.com", "010-1234-5678", "01012345678", "+82 10 1234 5678", "02-880-1234", "(031) 123-4567",
            "xoxb" + "-synthetic", "ghp_" + "a1" * 18, "sk-" + "a1b2" * 8, "AKIA" + "A1B2" * 4,
            "eyJ" + "a1b2" * 4 + "." + "a1b2" * 4, "-----BEGIN " + "PRIVATE KEY-----", "<@U0SYNTH01> hi",
            "010 - 1234 - 5678", "(010) 1234-5678", "010\u20131234\u20135678")
# A letter of Korean may stand right before a token or a number.
PERSONAL += tuple("토큰은" + text for text in PERSONAL)
HARMLESS = ("2026-11-20 21:03", "0.18 um, 1.8 V@25C", "1,234,567", "a <- b", "task-management-system-for-everyone",
            "https://example.com/a?b=c", "12345678901234", "3.3V@100MHz", "참여자2: 0101 1100", sha("file"),
            "입력 0111111111 출력 01000001", "0.02 1000 2000", "desk-1234567890123456789012")


class CopyingTest(RecordsTest):
    def count(self, table: str) -> int:
        return self.one(f"select count(*) from ssc.{table}")

    def part(self, seed: str, part: int, parts: int, content: bytes) -> str:
        return self.one("select ssc.ax_save_file_part(%s, %s, %s, %s) ->> 'result'", sha(seed), part, parts, content)

    # ---------------------------------------------------------------- records

    def test_a_copy_follows_its_record(self):                                                  # 13
        self.open()
        given = record("s", files=[pdf("slides"), pdf("notes")])
        page = self.assert_saved("sessions", given)
        self.owner.execute("update ssc.records set copied_at = now() - interval '1 day'")
        self.assert_saved("sessions", given, "unchanged")
        self.assertTrue(self.one("select copied_at = max(copied_at) over () and copied_at > now() - interval '1 hour' "
                                 "from ssc.records"))
        self.assertEqual((self.count("records"), self.count("record_files"), self.count("files")), (1, 2, 2))
        for change in ({"title": "New"}, {"body": "new"}, {"fields": {}}, {"edited_at": "2026-11-22T00:00:00Z"},
                       {"files": [pdf("notes")]}, {"files": [pdf("notes", caption="Read me")]}, {"related": ["p"]}):
            with self.subTest(change=change):
                given.update(change)
                self.assertEqual(self.assert_saved("sessions", given, "updated"), page)
                self.assert_saved("sessions", given, "unchanged")
        self.assertEqual([file["caption"] for file in self.look(MEMBER, page)["files"]], ["Read me"])

    def test_a_page_moves_between_the_databases_of_notion_only(self):                          # 14
        self.open("sessions")
        self.open("projects")
        self.open("batch", "import")
        page = self.assert_saved("sessions", record("s"))
        self.assertEqual(self.assert_saved("projects", record("s"), "updated"), page)
        self.assertEqual(self.close("sessions"), {"result": "ok", "gone": 0, "back": 0})
        self.assertEqual(self.save("batch", record("s")), {"result": "bad_request"})
        self.assert_saved("batch", record("doc", kind="document"))
        self.assertEqual(self.save("sessions", record("doc")), {"result": "bad_request"})

    def test_personal_data_is_refused_wherever_it_stands(self):                                # 15
        self.open()
        places = (lambda text: {"title": text}, lambda text: {"body": f"one\n{text}\ntwo"},
                  lambda text: {"fields": {"Topics": ["a", f"see {text}"]}},
                  lambda text: {"files": [pdf("slides", name=text)]},
                  lambda text: {"files": [pdf("slides", caption=text)]})
        for text in PERSONAL:
            for number, place in enumerate(places):
                with self.subTest(text=text, place=number):
                    self.assertEqual(self.save("sessions", record("s", **place(text)), someone=1),
                                     {"result": "personal_data"})
        for person in ("0a1b2c3d-1234-4abc-8def-0123456789ab", "0A1B2C3D12344ABC8DEF0123456789AB"):
            for fields in ({"Host": person}, {"Hosts": [person]}):
                self.assertEqual(self.save("sessions", record("s", fields=fields)), {"result": "personal_data"})
        self.assertEqual((self.count("records"), self.count("files"), self.open()["participants"]), (0, 0, {}))
        for text in HARMLESS:
            for number, place in enumerate(places):
                with self.subTest(text=text, place=number):
                    self.assertIn(self.save("sessions", record("s", **place(text)))["result"], ("created", "updated"))

    def test_a_record_of_the_wrong_shape_leaves_nothing(self):                                 # 16
        self.open()
        wrong = [{name: None} for name in ("source_id", "kind", "title", "happened_on", "fields", "related", "body",
                                           "files")]
        wrong += [{"kind": "recipe"}, {"happened_on": "soon"}, {"fields": []}, {"source_id": " "},
                  {"url": "javascript:alert(1)"}, {"files": {}}, {"files": [pdf("slides", sha256="abc")]},
                  {"files": [pdf("slides", bytes=None)]}, {"files": [pdf("slides", problem="too_big")]},
                  {"files": [pdf("slides", sha256=None)]}, {"files": [pdf("slides", sha256=None, problem="lost")]},
                  {"files": [pdf("slides", key=None)]}, {"files": [pdf("slides", media_type="Image/JPEG")]}]
        for change in wrong:
            with self.subTest(change=change):
                self.assertEqual(self.save("sessions", {**record("s"), **change}, someone=1), {"result": "bad_request"})
        self.assertEqual(self.save("sessions", None), {"result": "bad_request"})
        self.assertEqual((self.count("records"), self.count("files"), self.open()["participants"]), (0, 0, {}))
        self.assertEqual(self.save("nowhere", record("s")), {"result": "not_found"})

    def test_a_participant_keeps_the_number(self):                                             # 17
        self.open_chat()
        self.assertEqual(self.save("chat", day("2026-11-20"), ann=1, bob=2)["result"], "created")
        self.assertEqual(self.save("chat", day("2026-11-21"), bob=2, eve=3)["result"], "created")
        for wrong in ({"ann": 4}, {"dan": 3}, {"dan": 4, "joe": 4}, {"dan": 0}):
            with self.subTest(wrong=wrong):
                self.assertEqual(self.save("chat", day("2026-11-22"), **wrong), {"result": "bad_request"})
        self.assertEqual(self.call("ax_save_record", p_source="chat", p_record=day("2026-11-22"),
                                   p_participants={"U0SYNTH01": 4}), {"result": "bad_request"})
        self.assertEqual(self.open("chat", "slack", team={"name": "A"})["participants"],
                         {sha("ann"): 1, sha("bob"): 2, sha("eve"): 3})

    def test_an_empty_day_is_removed(self):                                                    # 18
        self.open_chat()
        self.assert_saved("chat", day("2026-11-20"))
        self.assertEqual(self.save("chat", day("2026-11-20", body="", files=[pdf("slides")]))["result"], "updated")
        for _ in range(2):
            self.assertEqual(self.save("chat", day("2026-11-20", body=" \n")), {"result": "removed", "wanted": []})
            self.assertEqual(self.count("records"), 0)

    # ---------------------------------------------------------------- files

    def test_a_file_is_wanted_until_all_of_it_came(self):                                      # 19
        self.open()
        given = record("s", files=[pdf("slides", bytes=10), photo("party", "small")])
        self.assertEqual(sorted(self.save("sessions", given)["wanted"]), sorted(map(sha, ("slides", "party", "small"))))
        self.assertEqual(self.part("slides", 1, 2, b"01234567"), "ok")
        self.assertIn(sha("slides"), self.save("sessions", given)["wanted"])
        self.assertEqual(self.part("slides", 2, 2, b"89"), "ok")
        self.assertEqual(self.part("slides", 2, 2, b"89"), "not_wanted")
        self.assertNotIn(sha("slides"), self.save("sessions", given)["wanted"])
        self.owner.execute("update ssc.files set stored_at = now() where sha256 = %s", (sha("small"),))
        self.assertFalse(self.open()["records"][0]["complete"])
        self.assertEqual(self.part("party", 1, 1, b"0123456789"), "ok")
        known, = self.open()["records"]
        self.assertTrue(known["complete"])
        self.assertEqual(known["files"], [{"key": f"key-{seed}", "sha256": sha(seed)} for seed in ("slides", "party")])

    def test_a_known_file_needs_only_its_hash(self):                                           # 19
        self.open()
        self.assert_saved("sessions", record("s", files=[photo("party", "small")]))
        short = pdf("party", name="party.jpg", bytes=None, media_type=None)
        page = self.assert_saved("sessions", record("t", files=[short, short]))
        self.assertEqual([file["sha256"] for file in self.look(MEMBER, page)["files"]], [sha("small")] * 2)
        self.assertEqual(self.assert_saved("sessions", record("s", files=[short]), "unchanged"), self.id_of("s"))

    def test_an_unreadable_file_is_tried_again(self):                                          # 19
        self.open()
        for problem, complete in (("unreadable", False), ("too_big", True), ("link_only", True)):
            self.save("sessions", record("s", files=[pdf("slides", sha256=None, problem=problem)]))
            self.assertEqual(self.open()["records"][0]["complete"], complete, problem)

    def test_parts_that_are_no_parts(self):                                                    # 20
        self.open()
        self.save("sessions", record("s", files=[pdf("slides")]))
        for part, parts, content in ((0, 1, b"x"), (2, 1, b"x"), (1, 1, b""), (1, 1, bytes(8 * 1024 * 1024 + 1))):
            self.assertEqual(self.part("slides", part, parts, content), "bad_request")
        self.assertEqual(self.part("notes", 1, 1, b"x"), "not_wanted")

    # ---------------------------------------------------------------- sources

    def test_what_a_source_may_be(self):                                                       # 21
        for result, name, kind, changed in (
                ("ok", "sessions", "notion", {}), ("ok", "sessions", "notion", {"title": "New"}),
                ("wrong_kind", "sessions", "slack", {"team": {"name": "A"}}), ("bad_request", "x", "email", {}),
                ("bad_request", "x", None, {}), ("bad_request", None, "notion", {}), ("bad_request", "x", "slack", {}),
                ("bad_request", "x", "notion", {"title": None}), ("bad_request", "x", "notion", {"generation": 7}),
                ("bad_request", "x", "slack", {"team": {"name": "A", "ended_on": "2026-11-20"}}),
                ("bad_request", "x", "import", {"team": {"name": "A", "ended_on": "2999-01-01"}}),
                # Without a team a source is for everybody, so half a team must not pass for none.
                *(("bad_request", "x", "import", {"team": team})
                  for team in ("A", {}, [], {"nam": "A"}, {"name": None}, {"name": " "}, {"ended_on": None})),
                ("ok", "chat", "slack", {"team": {"name": "A"}}), ("bad_request", "x", "slack", {"team": {"name": "A"}})):
            with self.subTest(name=name, kind=kind, changed=changed):
                self.assertEqual(self.open(name, kind, **changed)["result"], result)
        for account in (MEMBER, OWNER):
            self.assertEqual(self.open("batch", "import", account=account), {"result": "forbidden"})
        self.assertEqual(self.one("select array_agg(name order by name) from ssc.sources"), ["chat", "sessions"])

    def test_an_import_says_when_a_new_team_ended(self):                                       # 21
        for ended_on, expected in (("2026-11-20", "2026-11-20"), ("2026-11-10", "2026-11-20")):
            self.assertEqual(self.open("batch", "import", team={"name": "A", "ended_on": ended_on})["ended_on"], expected)
        self.end_team(None)
        self.assertIsNone(self.open("batch", "import", team={"name": "A", "ended_on": "2026-11-20"})["ended_on"])

    def test_a_night_that_saw_everything_marks_what_is_gone(self):                             # 22
        self.open()
        page = self.assert_saved("sessions", record("s"))
        self.assert_saved("sessions", record("t"))
        self.assertEqual(self.close("sessions", p_seen=None, p_problem="timeout")["result"], "ok")
        self.assertIsNone(self.page()["copied_at"], "nothing was read to the end yet")
        self.assertEqual(self.close("sessions", ["t"]), {"result": "ok", "gone": 1, "back": 0})
        self.assertIsNotNone(self.page()["copied_at"])
        self.assertEqual([self.look(MEMBER, page)[name] for name in ("result", "gone", "url")], ["ok", True, None])
        for problem in (None, "timeout"):
            seen = None if problem else ["t"]
            self.assertEqual(self.close("sessions", p_seen=seen, p_problem=problem),
                             {"result": "ok", "gone": 0, "back": 0})
        self.assertEqual(self.one("select problem from ssc.sources"), "timeout")
        self.assertEqual(self.close("sessions", ["s", "t"]), {"result": "ok", "gone": 0, "back": 1})
        self.assertFalse(self.look(MEMBER, page)["gone"])
        self.close("sessions", ["t"])
        self.assertEqual(self.save("sessions", record("s"))["result"], "unchanged")
        self.assertFalse(self.look(MEMBER, page)["gone"], "a record that is saved is there")
        self.assertEqual(self.close("nowhere"), {"result": "not_found"})
        for seen, problem in ((None, None), ([], "timeout")):
            self.assertEqual(self.close("sessions", p_seen=seen, p_problem=problem), {"result": "bad_request"})

    def test_the_team_is_who_is_in_the_channel(self):                                          # 23
        self.open_chat()
        chat = self.assert_saved("chat", day("2026-11-20"))
        self.assertTrue(self.sees(TEAMMATE, chat))
        self.assertEqual(self.close("chat", ["chat:2026-11-20"])["result"], "ok")
        self.assertTrue(self.sees(TEAMMATE, chat), "a night that did not read the channel changes nothing")
        self.assertEqual(self.close("chat", p_seen=None, p_problem="timeout", people=[MEMBER, 77])["result"], "ok")
        self.assertEqual((self.sees(MEMBER, chat), self.sees(TEAMMATE, chat)), (True, False))
        self.open("batch", "import", team={"name": "A"})
        self.assertEqual(self.close("batch", people=[TEAMMATE]), {"result": "bad_request"})
        self.assertFalse(self.sees(TEAMMATE, chat), "only the channel says who is in the team")

    def test_a_dropped_import_comes_again_as_before(self):                                     # 24
        self.open()
        kept = self.assert_saved("sessions", record("s", files=[pdf("slides")]))
        source = {"name": "batch", "kind": "import", "team": {"name": "A", "ended_on": "2026-11-25"}}
        given = [day("2026-11-20", files=[pdf("slides"), pdf("notes")]), record("doc", kind="document", body="one\ntwo")]
        answers = []
        for _ in range(2):
            self.assertEqual(self.open(**source)["records"], [])
            for one in given:
                self.assertEqual(self.save("batch", one, ann=1)["result"], "created")
            answers.append([{**self.look(MEMBER, self.id_of(one["source_id"])), "id": 0, "copied_at": 0}
                            for one in given])
            self.assertEqual(self.drop("batch"), {"result": "dropped", "records": 2, "files": 2})
            self.assertIsNone(self.id_of("doc"))
        self.assertEqual(answers[0], answers[1])
        self.assertEqual(len(self.look(MEMBER, kept)["files"]), 1)
        self.assertEqual(self.one("select count(*) from ssc.record_events where action = 'source_dropped'"), 2)

    def test_what_an_owner_withdrew_outlives_a_drop(self):                                     # 24
        self.open("batch", "import")
        given = record("doc", kind="document", body="one\nsecret")
        self.withdraw(self.assert_saved("batch", given), line="secret")
        self.withdraw(self.assert_saved("batch", record("other")))
        self.drop("batch")
        self.open("batch", "import")
        self.assertEqual(self.look(MEMBER, self.assert_saved("batch", given))["body"], "one")
        self.assertEqual(self.save("batch", record("other")), {"result": "withdrawn"})

    def test_who_drops_what(self):                                                             # 24
        self.open()
        self.open("batch", "import")
        self.assertEqual(self.drop("batch", OWNER), {"result": "forbidden"})
        self.assertEqual(self.drop("sessions"), {"result": "not_import"})
        self.assertEqual(self.drop("nowhere"), {"result": "not_found"})

    def drop(self, source: str, member: int = ADMIN) -> dict:
        return self.call("ax_drop_source", p_source=source, p_linux_account=f"ssc{member:02}")


class RaceTest(RecordsTest):
    def meanwhile(self, first: tuple, then: tuple) -> str:
        """Makes one call and, before its transaction ends, another one that has to wait. Returns the second answer."""
        url = self.stack.owner_url
        with psycopg.connect(url) as one, psycopg.connect(url) as other, ThreadPoolExecutor(1) as pool:
            one.execute(*first)
            answer = pool.submit(lambda: other.execute(*then).fetchone()[0])
            wait_for_lock(self.owner)
            one.commit()
            return answer.result(30)

    def test_a_day_saved_while_the_team_ends_is_after_the_end(self):                           # 25
        self.open_chat()
        self.assertEqual(self.meanwhile((END, (digest(str(OWNER)),)), (SAVE, ("chat", Jsonb(day("2026-11-21"))))),
                         "after_end")

    def test_a_line_withdrawn_while_the_record_is_saved_stays_away(self):                      # 25
        self.open()
        page = self.assert_saved("sessions", record("s"))
        given = record("s", body="one\ntwo\nthree")
        self.assertEqual(self.meanwhile((WITHDRAW, (digest(str(OWNER)), page, None, "two")),
                                        (SAVE, ("sessions", Jsonb(given)))), "updated")
        self.assertEqual(self.look(MEMBER, page)["body"], "one\nthree")

    def test_no_part_stays_of_a_file_withdrawn_while_it_comes(self):                           # 25
        self.open()
        for seed, part_first, answer in (("slides", False, "not_wanted"), ("notes", True, "withdrawn")):
            page = self.assert_saved("sessions", record(seed, files=[pdf(seed)]))
            part, withdrawal = (PART, (sha(seed),)), (WITHDRAW, (digest(str(OWNER)), page, sha(seed), None))
            self.assertEqual(self.meanwhile(*((part, withdrawal) if part_first else (withdrawal, part))), answer)
            self.assertEqual(self.one("select count(*) from ssc.file_parts"), 0)

    def test_without_the_lock_a_day_after_the_end_is_stored(self):                             # 25
        url = scratch_database(self.stack)
        migrate(url, log=lambda _line: None)
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("insert into ssc.members (slack_user_id, email, role, updated_by) "
                         "values ('U0M08', 'm08@example.com', 'owner', 'test')")
            conn.execute("insert into ssc.sessions (token_hash, member_id, expires_at) values (%s, 1, 'infinity')",
                         (digest(str(OWNER)),))
            conn.execute("select ssc.ax_open_source(%s)", (Jsonb(
                {"name": "chat", "kind": "slack", "title": "chat", "team": {"name": "A"}}),))
            conn.execute("create or replace function ssc._lock_records() returns void language sql as ''")
        self.assertEqual(overlap(url, [(END, (digest(str(OWNER)),)), (SAVE, ("chat", Jsonb(day("2026-11-21"))))]),
                         ["updated", "created"])
