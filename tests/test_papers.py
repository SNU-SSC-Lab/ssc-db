"""The papers of the members, their files and comments, and the pictures of the site (SPEC-0007).

The numbers beside the tests are acceptance rows of SPEC-0007.
"""
import json
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor

from psycopg.types.json import Jsonb

from papers import AUTHOR, FIELDS, PART, VISITOR, PapersTest, hash_of, pdf, webp
from records import MEMBER, OWNER, pdf as record_file, record
from stack import digest, measure_db_call_ms, p95_ms

STATES = ("draft", "members", "public", "taken_down")


class SeeingTest(PapersTest):
    def test_each_state_is_for_whom_the_table_says(self):                                      # 01
        self.owner.execute("insert into ssc.sessions (token_hash, member_id, created_at, expires_at) "
                           "select %s, member_id, now() - interval '2 days', now() - interval '1 day' "
                           "from ssc.sessions where token_hash = %s", (digest("55"), digest(str(OWNER))))
        ran_out = 55
        may_see = {"draft": {AUTHOR, OWNER}, "members": {AUTHOR, OWNER, MEMBER},
                   "public": {AUTHOR, OWNER, MEMBER, VISITOR, ran_out}, "taken_down": {AUTHOR, OWNER}}
        for state in STATES:
            paper = self.publish(state, seed=state)
            for who in (VISITOR, ran_out, MEMBER, AUTHOR, OWNER):
                with self.subTest(state=state, who=who):
                    sees = who in may_see[state]
                    self.assertEqual(self.result("web_paper", who, p_paper=paper), "ok" if sees else "not_found")
                    self.assertEqual(self.result("web_file", who, p_sha256=hash_of(pdf(state))),
                                     "ok" if sees else "not_found")
                    listed = [one["id"] for one in self.ask("web_papers", who)["papers"]]
                    self.assertEqual(paper in listed, sees and state in ("members", "public"))
                    asked = [one["id"] for one in self.ask("web_papers", who, p_state=state)["papers"]]
                    self.assertEqual(paper in asked, sees and (state in ("members", "public") or who == OWNER))
        self.assertEqual(self.result("web_paper", OWNER, p_paper=999), "not_found")

    def test_a_paper_reads_as_it_was_written(self):
        paper = self.publish(title="  A  chip\n", background="\r\none\r\ntwo ", venues=["A contest", " "])
        shown = self.paper(paper, MEMBER)
        files = {slot: {"sha256": hash_of(content), "name": name, "media_type": kind, "bytes": len(content), "ready": True}
                 for slot, content, name, kind in (("pdf", pdf(), "pdf.pdf", "application/pdf"),
                                                   ("page", webp(), "page.webp", "image/webp"))}
        self.assertEqual(shown, {
            **FIELDS, "title": "A chip", "venues": ["A contest"], "id": paper, "state": "public",
            "files": {**files, "thumbnail": None}, "mine": False, "owner_name": "Member 3", "comment_count": 0,
            "missing": None, "taken_down_reason": None})
        visited = self.paper(paper, VISITOR)
        self.assertEqual((visited["owner_name"], visited["comment_count"]), (None, None))
        self.assertEqual(self.ask("web_papers", MEMBER)["papers"], [shown])
        mine = self.paper(paper)
        self.assertEqual((mine["mine"], mine["missing"]), (True, []))

    def test_the_list_has_pages_and_kinds_the_newest_first(self):
        self.owner.execute(
            "insert into ssc.papers (request_id, member_id, kind, state, title, authors, happened_on) "
            "select gen_random_uuid(), (select id from ssc.members where linux_account = 'ssc03'), "
            "       case when n = 5 then 'report' else 'paper' end, 'public', 'n' || n, 'x', date '2026-01-01' + n "
            "  from generate_series(1, 32) n")
        first, second = (self.ask("web_papers", VISITOR, p_page=page) for page in (1, 2))
        self.assertEqual((first["total"], len(first["papers"]), first["papers"][0]["title"]), (32, 30, "n32"))
        self.assertEqual([one["title"] for one in second["papers"]], ["n2", "n1"])
        self.assertEqual([one["title"] for one in self.ask("web_papers", VISITOR, p_kind="report")["papers"]], ["n5"])
        self.assertEqual(self.ask("web_papers", VISITOR, p_page=2**31 - 1)["papers"], [])


class WritingTest(PapersTest):
    def update(self, paper: int, who: int = AUTHOR, **changed) -> dict:
        return self.ask("web_paper_update", who, p_paper=paper, p_fields={**FIELDS, **changed})

    def test_what_is_missing_is_named_until_it_is_there(self):                                 # 02
        empty = {"title": None, "authors": "", "happened_on": None}
        paper = self.create(**empty)
        missing = ["title", "authors", "happened_on", "pdf", "page"]

        def refused():
            for state in ("members", "public"):
                answer = self.ask("web_paper_set_state", p_paper=paper, p_state=state)
                self.assertEqual(answer, {"result": "incomplete", "missing": missing})
            self.assertEqual(self.paper(paper)["missing"], missing)
        refused()
        for field in ("title", "authors", "happened_on"):
            del empty[field]
            self.update(paper, **empty)
            missing.remove(field)
            refused()
        for slot, content in (("pdf", pdf()), ("page", webp())):
            self.upload(paper, slot, content)
            missing.remove(slot)
            if missing:
                refused()
        self.assertEqual(self.result("web_paper_set_state", p_paper=paper, p_state="public"), "updated")
        self.assertEqual(self.result("web_paper_set_state", p_paper=paper, p_state="public"), "unchanged")
        self.assertEqual(self.ask("web_paper_set_state", p_paper=paper, p_state="taken_down", expect=400)["code"], "22023")

    def test_an_edit_does_not_empty_what_others_see(self):                                     # 03
        paper = self.publish()
        before = self.paper(paper)
        for field in ("title", "authors", "happened_on"):
            with self.subTest(field=field):
                self.assertEqual(self.update(paper, **{field: ""}), {"result": "incomplete", "missing": [field]})
        self.assertEqual(self.paper(paper), before)
        self.assertEqual(self.update(paper), {"result": "unchanged"})
        self.assertEqual(self.update(paper, title="Another"), {"result": "updated"})
        self.assertEqual(self.paper(paper, VISITOR)["title"], "Another")

    def test_a_request_sent_twice_is_one_paper(self):                                          # 04
        request = uuid.uuid4()
        first = self.ask("web_paper_create", p_request=request, p_fields=FIELDS)
        again = self.ask("web_paper_create", p_request=request, p_fields={**FIELDS, "title": "Corrected"})
        self.assertEqual((first["result"], again), ("created", {"result": "updated", "id": first["id"]}))
        self.assertEqual([one["title"] for one in self.ask("web_my_papers")["papers"]], ["Corrected"])
        self.assertEqual(self.ask("web_paper_create", MEMBER, p_request=request, p_fields=FIELDS, expect=400)["code"], "22023")

    def test_every_field_has_its_bounds(self):                                                 # 05
        paper = self.create()
        fact = {"label": "가" * 30, "value": "나" * 120}
        right = {
            "kind": ["paper", "poster", "report"], "title": ["가" * 200, None], "title_en": ["a" * 200, ""],
            "authors": ["가" * 300], "venues": [["가" * 150] * 3, [], None], "venues_en": [["a" * 150] * 3],
            "happened_on": ["2028-02-29", None], "background": ["가" * 1000], "facts": [[fact] * 10, [], None],
            "project": ["a" * 64, "a-1", None]}
        wrong = {
            "kind": ["thesis", None, 1], "title": ["가" * 201, 1, ["x"]], "title_en": ["a" * 201], "authors": ["가" * 301],
            "venues": [["a"] * 4, ["가" * 151], "text", [None], [1], {}], "venues_en": [["a"] * 4],
            "happened_on": ["2027-02-29", "27.1.1", "2027-1-1", "infinity", 20270101], "background": ["가" * 1001],
            "facts": [[fact] * 11, [{"label": "x"}], [{**fact, "value": " "}], [{**fact, "label": "가" * 31}], ["x"],
                      [{**fact, "value": 1}], "x"],
            "project": ["A", "a b", "-a", "a" * 65, "a/b"]}
        for field in FIELDS:
            for value in right[field]:
                with self.subTest(field=field, right=value):
                    self.assertIn(self.update(paper, **{field: value})["result"], ("updated", "unchanged"))
            for value in wrong[field]:
                with self.subTest(field=field, wrong=value):
                    self.assertEqual(self.update(paper, **{field: value}), {"result": "bad_request", "field": field})
            without = {name: value for name, value in FIELDS.items() if name != field}
            self.assertEqual(self.ask("web_paper_update", p_paper=paper, p_fields=without)["field"], field)
        longest = {field: values[0] for field, values in right.items()}
        self.assertEqual(self.update(paper, **longest)["result"], "updated")
        self.assertLess(len(json.dumps(longest, ensure_ascii=False).encode()), 15 * 1024, "all of it fits into a request")

    def test_only_the_member_of_a_paper_changes_it(self):                                      # 06
        paper = self.publish()
        for who in (MEMBER, OWNER):
            with self.subTest(who=who):
                self.assertEqual(self.update(paper, who, title="Mine now")["result"], "not_found")
                self.assertEqual(self.begin(paper, "pdf", pdf("b"), who)["result"], "not_found")
                self.assertEqual(self.send_part(paper, "pdf", pdf("b"), 1, who)["result"], "not_found")
                self.assertEqual(self.result("web_paper_set_state", who, p_paper=paper, p_state="draft"), "not_found")
                self.assertEqual(self.result("web_paper_delete", who, p_paper=paper), "not_found")
        self.assertEqual(self.paper(paper)["title"], FIELDS["title"])
        for function, arguments in (("web_my_papers", {}), ("web_paper_delete", {"p_paper": paper}),
                                    ("web_paper_create", {"p_request": uuid.uuid4(), "p_fields": FIELDS})):
            self.assertEqual(self.ask(function, 77, expect=403, **arguments)["code"], "42501")

    def take_down(self, paper: int, down: bool = True, who: int = OWNER, reason: str | None = "a photo", **expected) -> dict:
        return self.ask("op_paper_take_down", who, p_paper=paper, p_down=down, p_reason=reason, **expected)

    def test_what_an_owner_took_down_stays_down(self):                                         # 07
        paper = self.publish()
        self.assertEqual(self.take_down(paper, who=AUTHOR, expect=403)["code"], "42501")
        self.assertEqual(self.take_down(paper, reason=" ")["result"], "reason_required")
        self.assertEqual(self.take_down(999)["result"], "not_found")
        self.assertEqual([self.take_down(paper)["result"] for _ in range(2)], ["taken_down", "unchanged"])
        self.assertEqual(self.paper(paper)["taken_down_reason"], "a photo")
        self.assertIsNone(self.paper(paper, VISITOR))
        for state in ("draft", "members", "public"):
            self.assertEqual(self.result("web_paper_set_state", p_paper=paper, p_state=state), "taken_down")
        self.assertEqual([self.take_down(paper, False)["result"] for _ in range(2)], ["restored", "unchanged"])
        self.assertEqual((self.paper(paper)["state"], self.paper(paper)["taken_down_reason"]), ("draft", None))
        self.assertEqual(self.result("web_paper_set_state", p_paper=paper, p_state="public"), "updated")
        told = self.ask("op_history", OWNER)["papers"]
        self.assertEqual([one["action"] for one in told],
                         ["state_changed", "restored", "taken_down", "state_changed", "created"])
        self.assertEqual((told[2]["actor_name"], told[2]["paper_id"], told[2]["detail"]),
                         ("Member 8", paper, {"reason": "a photo", "old_state": "public"}))

    def test_only_what_others_do_not_see_is_deleted(self):                                     # 08
        for state in STATES:
            paper = self.publish(state)
            hidden = state in ("draft", "taken_down")
            with self.subTest(state=state):
                self.assertEqual(self.result("web_paper_delete", p_paper=paper), "deleted" if hidden else "not_draft")
                self.assertEqual(self.paper(paper) is None, hidden)
        paper = self.publish()
        self.comment(paper)
        self.assertEqual(self.result("web_paper_delete", OWNER, p_paper=paper), "not_found")
        self.set_state(paper, "taken_down")
        self.assertEqual(self.result("web_paper_delete", OWNER, p_paper=paper), "deleted")
        self.assertEqual(self.result("web_paper_delete", OWNER, p_paper=paper), "not_found")

    def test_a_member_has_fifty_papers(self):                                                  # 13
        self.owner.execute("insert into ssc.papers (request_id, member_id, kind) select gen_random_uuid(), id, 'paper' "
                           "from ssc.members, generate_series(1, 49) where linux_account = 'ssc03'")
        self.create()
        self.assertEqual(self.result("web_paper_create", p_request=uuid.uuid4(), p_fields=FIELDS), "limit_reached")
        self.create(MEMBER)


class CommentTest(PapersTest):
    def remove(self, comment: str, who: int) -> str:
        return self.result("web_paper_comment_delete", who, p_id=comment)

    def unread(self, who: int = AUTHOR) -> list[str]:
        page = self.ask("web_my_papers", who)
        self.assertEqual(page["new_comment_count"], len(page["new_comments"]))
        return [one["id"] for one in page["new_comments"]]

    def test_a_visitor_gets_no_comment_and_no_count(self):                                     # 09
        paper = self.publish()
        self.comment(paper, text="between us")
        answer = self.ask("web_paper", VISITOR, p_paper=paper)
        self.assertEqual((answer["comments"], answer["paper"]["comment_count"]), (None, None))
        self.assertNotIn("between us", str(answer))
        self.assertIsNone(self.ask("web_papers", VISITOR)["papers"][0]["comment_count"])
        self.assertEqual(self.paper(paper, MEMBER)["comment_count"], 1)
        self.owner.execute("update ssc.members set active = false where linux_account = 'ssc01'")   # its session is left
        self.assertIsNone(self.ask("web_paper", MEMBER, p_paper=paper)["comments"])
        for who in (MEMBER, 77):
            for function, arguments in (("web_paper_comment", {"p_paper": paper, "p_id": uuid.uuid4(), "p_text": "x"}),
                                        ("web_paper_comment_delete", {"p_id": uuid.uuid4()}),
                                        ("web_paper_comments_read", {})):
                self.assertEqual(self.ask(function, who, expect=403, **arguments)["code"], "42501")

    def test_answers_are_one_level_deep(self):                                                 # 10
        paper, other, draft = self.publish(), self.publish(seed="b"), self.create()
        first = self.comment(paper, text=" why six?\n")
        answers = [self.comment(paper, AUTHOR, parent=first, text="the area"), self.comment(paper, OWNER, parent=first)]
        second = self.comment(paper, OWNER)
        threads = self.comments(paper)
        self.assertEqual([thread["id"] for thread in threads], [second, first])
        self.assertEqual([answer["id"] for answer in threads[1]["replies"]], answers)
        shown = {**threads[1], "at": None, "replies": None}
        self.assertEqual(shown, {"id": first, "name": "Member 1", "by_owner": False, "mine": True, "can_delete": True,
                                 "deleted": False, "text": "why six?", "at": None, "replies": None})
        self.assertEqual([(answer["by_owner"], answer["can_delete"]) for answer in threads[1]["replies"]],
                         [(True, False), (False, False)])

        def refused(**arguments) -> str:
            return self.result("web_paper_comment", MEMBER, **{
                "p_paper": paper, "p_id": uuid.uuid4(), "p_text": "x", "p_parent": None, **arguments})
        self.assertEqual(refused(p_parent=answers[0]), "not_found")
        self.assertEqual(refused(p_paper=other, p_parent=first), "not_found")
        self.assertEqual(refused(p_parent=uuid.uuid4()), "not_found")
        for hidden in (draft, 999):
            self.assertEqual(refused(p_paper=hidden), "not_found")
        self.assertEqual(self.result("web_paper_comment", p_paper=draft, p_id=uuid.uuid4(), p_text="x"), "not_found")
        self.assertEqual([refused(p_text=text) for text in (" \n", None, "가" * 2001, "가" * 2000)],
                         ["bad_request", "bad_request", "bad_request", "added"])
        again = {"p_id": first, "p_text": "why six?"}
        self.assertEqual([refused(**again), refused(**again, p_paper=other), refused(p_id=first)],
                         ["unchanged", "id_conflict", "id_conflict"])

    def test_the_writer_and_owners_delete_a_comment(self):                                     # 11
        paper = self.publish()
        mine, theirs, thread = self.comment(paper), self.comment(paper), self.comment(paper, text="secret words")
        answer = self.comment(paper, OWNER, parent=thread)
        for who in (2, AUTHOR):
            self.assertEqual(self.remove(mine, who), "not_found")
        self.assertEqual([self.remove(mine, MEMBER), self.remove(mine, MEMBER)], ["deleted", "unchanged"])
        self.assertEqual(self.remove(theirs, OWNER), "deleted")
        self.assertEqual(self.remove(str(uuid.uuid4()), OWNER), "not_found")
        self.assertEqual(self.remove(thread, MEMBER), "deleted")
        (left,) = self.comments(paper)
        self.assertEqual((left["id"], left["deleted"], left["name"], left["text"], left["can_delete"], len(left["replies"])),
                         (thread, True, None, None, False, 1))
        self.assertEqual(self.one("select count(*) from ssc.paper_comments where text like '%%secret%%'"), 0)
        self.assertEqual(self.paper(paper, MEMBER)["comment_count"], 1)
        self.assertEqual(self.result("web_paper_comment", MEMBER, p_paper=paper, p_id=uuid.uuid4(), p_text="x",
                                     p_parent=thread), "not_found")
        self.assertEqual(self.remove(answer, OWNER), "deleted")
        self.assertEqual(self.comments(paper), [])
        told = [one["action"] for one in self.ask("op_history", OWNER)["papers"]]
        self.assertEqual(told.count("comment_deleted"), 1, "only the one of somebody else")

    def test_the_member_of_a_paper_reads_the_new_comments(self):                               # 12
        paper = self.publish()
        first, second = self.comment(paper), self.comment(paper)
        answer = self.comment(paper, OWNER, parent=first)
        self.comment(paper, AUTHOR)
        self.assertEqual(self.unread(), [answer, second, first])
        self.assertEqual(self.unread(MEMBER), [])
        new = self.ask("web_my_papers")["new_comments"][0]
        self.assertEqual({**new, "at": None}, {"id": answer, "paper_id": paper, "paper_title": FIELDS["title"], "at": None,
                                               "parent_id": first, "name": "Member 8", "text": "a question"})
        self.ask("web_paper_comments_read", MEMBER)
        self.ask("web_paper_comments_read", MEMBER, p_id=first)
        self.assertEqual(len(self.unread()), 3)
        self.comment(paper, AUTHOR, parent=first)
        self.assertEqual(self.unread(), [second], "an answer says that the thread was read")
        third, _ = self.comment(paper), self.comment(paper)
        self.assertEqual(self.ask("web_paper_comments_read", p_id=third)["new_comment_count"], 2)
        self.assertEqual(self.ask("web_paper_comments_read")["new_comment_count"], 0)
        self.assertEqual(len(self.ask("web_my_papers", MEMBER)["my_comments"]), 4)
        self.ask("web_paper_set_state", p_paper=paper, p_state="draft")
        self.assertEqual(self.ask("web_my_papers", MEMBER)["my_comments"], [])

    def test_a_member_writes_a_hundred_comments_a_day(self):                                   # 13
        paper = self.publish()
        self.owner.execute(
            "insert into ssc.paper_comments (id, paper_id, member_id, text, at) select gen_random_uuid(), %s, m.id, 'x', "
            "case when n <= 99 then now() else now() - interval '1 day' end from ssc.members m, generate_series(1, 150) n "
            "where m.linux_account = 'ssc01'", (paper,))
        self.comment(paper)
        self.assertEqual(self.result("web_paper_comment", MEMBER, p_paper=paper, p_id=uuid.uuid4(), p_text="x"),
                         "limit_reached")
        self.comment(paper, OWNER)


class UploadTest(PapersTest):
    def in_store(self, content: bytes) -> bytes | None:
        """What deploy/files.py would put on the disk."""
        return self.one("select string_agg(content, '' order by part) from ssc.file_parts where sha256 = %s",
                        hash_of(content))

    def test_a_file_comes_in_parts_in_any_order(self):                                         # 14
        paper, content = self.create(), pdf("long", 2 * PART + 5)
        self.assertEqual(self.begin(paper, "pdf", content),
                         {"result": "ok", "part_bytes": PART, "parts": 3, "received": []})
        self.assertEqual(self.send_part(paper, "pdf", content, 3), {"result": "ok", "received": [3]})
        self.assertEqual(self.send_part(paper, "pdf", content, 1), {"result": "ok", "received": [1, 3]})
        self.assertEqual(self.send_part(paper, "pdf", content, 1), {"result": "ok", "received": [1, 3]})
        self.assertEqual(self.begin(paper, "pdf", content)["received"], [1, 3])
        self.assertIsNone(self.paper(paper)["files"]["pdf"])
        self.assertEqual(self.send_part(paper, "pdf", content, 2), {"result": "saved"})
        self.assertEqual(self.in_store(content), content)
        self.assertEqual(self.send_part(paper, "pdf", content, 2), {"result": "saved"}, "the answer got lost")
        self.assertEqual(self.begin(paper, "pdf", content), {"result": "unchanged"})
        self.assertFalse(self.paper(paper)["files"]["pdf"]["ready"])
        self.assertEqual(self.result("web_file", p_sha256=hash_of(content)), "not_found", "it is not on the disk")
        self.store()
        self.assertEqual(self.ask("web_file", p_sha256=hash_of(content)), {
            "result": "ok", "name": "pdf.pdf", "media_type": "application/pdf", "bytes": len(content), "public": False})

    def test_parts_that_come_at_once_are_one_file(self):                                       # 14
        paper, content = self.create(), pdf("long", 4 * PART)
        self.begin(paper, "pdf", content)
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(lambda part: self.send_part(paper, "pdf", content, part)["result"], range(1, 5)))
        self.assertEqual(sorted(results), ["ok", "ok", "ok", "saved"])
        self.assertEqual(self.in_store(content), content)

    def test_what_is_not_what_it_says_never_gets_in(self):                                     # 15
        paper = self.create()
        first, last = pdf("a", PART), b"the end"
        for slot, content, sent, result in (
                ("pdf", first + last, first + b"another", "wrong_content"), ("pdf", b"\n" + pdf(), None, "wrong_type"),
                ("pdf", webp(), None, "wrong_type"), ("page", pdf(), None, "wrong_type"),
                ("page", b"RIFF", None, "wrong_type"), ("page", webp(metadata=8), None, "has_metadata"),
                ("thumbnail", webp(metadata=4), None, "has_metadata")):
            with self.subTest(slot=slot, result=result, content=content[:12]):
                parts = self.begin(paper, slot, content)["parts"]
                for part in range(1, parts + 1):
                    answer = self.send_part(paper, slot, sent or content, part, p_sha256=hash_of(content))
                self.assertEqual(answer, {"result": result})
                self.assertEqual(self.send_part(paper, slot, content, 1), {"result": "not_wanted"})
        self.assertEqual(self.one("select count(*) from ssc.files"), 0)
        self.assertEqual(self.one("select count(*) from ssc.paper_upload_parts"), 0)

    def test_a_part_has_its_number_and_its_size(self):                                         # 15
        paper, content = self.create(), pdf("long", PART + 5)
        self.begin(paper, "pdf", content)
        for wrong in ({"p_part": 0}, {"p_part": 3}, {"p_part": 1, "p_content": "AAAA"}, {"p_part": None},
                      {"p_part": 2, "p_content": "%%%"}, {"p_part": 2, "p_content": None}, {"p_part": 2, "p_content": ""}):
            with self.subTest(wrong=wrong):
                self.assertEqual(self.send_part(paper, "pdf", content, 2, **wrong), {"result": "bad_request"})
        for wrong in ({"p_slot": "slides"}, {"p_sha256": "a" * 63}, {"p_bytes": 0}, {"p_bytes": None}, {"p_name": " "},
                      {"p_name": "a\nb"}, {"p_name": "a" * 201}, {"p_name": None}):
            with self.subTest(wrong=wrong):
                self.assertEqual(self.begin(paper, "pdf", content, **wrong)["result"], "bad_request")
        self.assertEqual(self.begin(paper, "pdf", content)["received"], [])

    def test_the_hash_of_a_file_does_not_open_it(self):                                        # 16
        self.open_chat()
        content = pdf("of a running team")
        given = record_file("x", sha256=hash_of(content), bytes=len(content))
        self.assert_saved("chat", record("chat:1", kind="chat", files=[given]))
        self.owner.execute("update ssc.files set stored_at = now()")
        paper = self.create()
        self.assertEqual(self.begin(paper, "pdf", content)["result"], "ok")
        self.assertIsNone(self.paper(paper)["files"]["pdf"])
        self.assertEqual(self.result("web_file", p_sha256=hash_of(content)), "not_found")
        self.assertEqual(self.send_part(paper, "pdf", content, 1), {"result": "saved"})
        self.assertEqual(self.result("web_file", p_sha256=hash_of(content)), "ok")
        self.assertIsNone(self.in_store(content), "it is on the disk already")

    def test_a_file_and_a_member_have_a_limit(self):                                           # 17
        paper = self.create()
        for slot, most in (("pdf", 20), ("page", 5), ("thumbnail", 1)):
            most *= 1024 * 1024
            self.assertEqual(self.begin(paper, slot, b"x", p_bytes=most + 1), {"result": "too_large", "limit": most})
            self.assertEqual(self.begin(paper, slot, b"x", p_bytes=most)["result"], "ok")
        largest = 20 * 1024 * 1024
        for _ in range(8):
            self.assertEqual(self.begin(self.create(), "pdf", b"x", p_bytes=largest)["result"], "ok")
        papers = [self.create() for _ in range(4)]             # 14 MiB are left
        with ThreadPoolExecutor(4) as pool:
            results = list(pool.map(
                lambda one: self.begin(one, "pdf", b"x", p_bytes=8 * 1024 * 1024)["result"], papers))
        self.assertEqual(sorted(results), ["ok", "storage_full", "storage_full", "storage_full"])
        self.assertEqual(self.begin(papers[results.index("ok")], "pdf", b"y", p_bytes=14 * 1024 * 1024)["result"], "ok",
                         "what gets replaced does not count")
        page = self.ask("web_my_papers")
        self.assertEqual((page["stored_bytes"], page["stored_limit"]), (200 * 1024 * 1024,) * 2)
        self.assertEqual(self.begin(self.create(MEMBER), "pdf", b"x", MEMBER, p_bytes=largest)["result"], "ok")

    def test_what_waits_for_the_disk_has_a_limit(self):                                        # 17
        self.assertEqual(self.one("select ssc._most_waiting_bytes()"), 1024**3)
        limit = "create or replace function ssc._most_waiting_bytes() returns bigint language sql immutable as 'select {}::bigint'"
        self.addCleanup(self.owner.execute, limit.format(1024**3))
        self.owner.execute(limit.format(100))
        for seed in ("a", "b"):                                  # each has 40 bytes, and a deleted paper leaves them waiting
            paper = self.create()
            self.assertEqual(self.upload(paper, "pdf", pdf(seed)), "saved")
            self.ask("web_paper_delete", p_paper=paper)
        paper = self.create()
        self.assertEqual(self.ask("web_my_papers")["stored_bytes"], 0)
        self.assertEqual(self.begin(paper, "pdf", pdf("c")), {"result": "storage_full", "limit": 100})
        self.store()
        self.assertEqual(self.upload(paper, "pdf", pdf("c")), "saved")

    def test_parts_that_nobody_finished_go(self):                                              # 18
        paper, content = self.create(), pdf("long", PART + 5)
        self.begin(paper, "pdf", content)
        self.send_part(paper, "pdf", content, 1)
        theirs = self.create(MEMBER)
        self.begin(theirs, "pdf", pdf(), MEMBER)
        self.assertEqual(self.one("select count(*) from ssc.paper_upload_parts"), 1)
        self.owner.execute("update ssc.paper_uploads set started_at = now() - interval '25 hours' where paper_id = %s", (paper,))
        self.begin(theirs, "pdf", pdf(), MEMBER)
        self.assertEqual(self.one("select count(*) from ssc.paper_upload_parts"), 0)
        self.assertEqual(self.send_part(paper, "pdf", content, 2), {"result": "not_wanted"})

    def test_another_file_for_the_same_place_begins_anew(self):
        paper, first, second = self.create(), pdf("long", PART + 5), pdf("longer", PART + 6)
        self.begin(paper, "pdf", first)
        self.send_part(paper, "pdf", first, 1)
        self.assertEqual(self.begin(paper, "pdf", second)["received"], [])
        self.assertEqual(self.send_part(paper, "pdf", first, 2), {"result": "not_wanted"})

    def test_a_file_that_a_restoration_lost_comes_again(self):
        paper = self.publish("draft")
        self.owner.execute("update ssc.files set stored_at = null")
        self.assertEqual(self.upload(paper, "pdf", pdf()), "saved")
        self.assertEqual(self.in_store(pdf()), pdf())


class SiteFileTest(PapersTest):
    def picture(self, name: str, content: bytes) -> str:
        return self.one("select ssc._set_site_picture(jsonb_populate_record(null::ssc.site_pictures, %s), %s)", Jsonb({
            "name": name, "alt_ko": "글", "alt_en": "text", "width": 640, "height": 480, "sha256": hash_of(content),
            "updated_by": "cli:test"}), content)

    def test_the_site_learns_what_is_public(self):                                             # 19
        self.assertEqual(self.picture("program-study", webp("study")), "created")
        self.assertFalse(self.ask("web_site_pictures", VISITOR)["pictures"][0]["ready"])
        self.publish("public", seed="open")
        self.publish("members", seed="closed")
        self.store()
        for content, name, public in ((webp("study"), "program-study.webp", True), (webp("open"), "page.webp", True),
                                      (webp("closed"), "page.webp", False)):
            with self.subTest(content=content):
                wanted = {"result": "ok", "name": name, "media_type": "image/webp", "bytes": 60, "public": public}
                self.assertEqual(self.ask("web_file", MEMBER, p_sha256=hash_of(content)), wanted)
                self.assertEqual(self.ask("web_file", VISITOR, p_sha256=hash_of(content)),
                                 wanted if public else {"result": "not_found"})
        self.publish("public", seed="closed")
        self.assertTrue(self.ask("web_file", MEMBER, p_sha256=hash_of(webp("closed")))["public"], "one of two is public")
        self.assertEqual(self.ask("web_site_pictures", VISITOR)["pictures"], [{
            "name": "program-study", "alt_ko": "글", "alt_en": "text", "width": 640, "height": 480, "bytes": 60,
            "sha256": hash_of(webp("study")), "media_type": "image/webp", "ready": True}])
        self.assertEqual(self.result("web_file", VISITOR, p_sha256="nothing"), "not_found")

    def test_the_old_file_is_shown_until_the_new_one_is_there(self):                           # 20
        paper = self.publish()
        for seed in ("second", "third"):
            self.upload(paper, "pdf", pdf(seed))
        self.assertEqual(self.paper(paper, VISITOR)["files"]["pdf"]["sha256"], hash_of(pdf()))
        self.assertEqual(self.result("web_file", VISITOR, p_sha256=hash_of(pdf())), "ok")
        self.store()
        self.assertEqual(self.paper(paper, VISITOR)["files"]["pdf"]["sha256"], hash_of(pdf("third")))
        self.assertEqual(self.result("web_file", VISITOR, p_sha256=hash_of(pdf())), "not_found")

    def test_a_withdrawn_file_does_not_bring_back_the_one_it_replaced(self):                   # 22
        paper, draft = self.publish(), self.create()
        self.upload(draft, "pdf", pdf())                                     # so the first file stays in the store
        self.upload(paper, "pdf", pdf("bad"))
        self.store()
        self.owner.execute("update ssc.files set withdrawn_at = now(), stored_at = null where sha256 = %s", (hash_of(pdf("bad")),))
        self.assertIsNone(self.paper(paper, VISITOR)["files"]["pdf"])
        self.assertEqual(self.result("web_file", VISITOR, p_sha256=hash_of(pdf())), "not_found")

    def test_a_file_replaced_before_others_saw_it_is_not_for_them(self):                       # 20
        for state, wider in (("draft", "members"), ("draft", "public"), ("members", "public")):
            with self.subTest(state=state, wider=wider):
                secret, clean = pdf(f"secret {state} {wider}"), pdf(f"clean {state} {wider}")
                paper = self.publish(state, seed=f"{state} {wider}")
                self.upload(paper, "pdf", secret)
                self.store()
                self.upload(paper, "pdf", clean)
                self.assertEqual(self.paper(paper)["files"]["pdf"]["sha256"], hash_of(secret), "the member still sees it")
                self.assertEqual(self.result("web_paper_set_state", p_paper=paper, p_state=wider), "updated")
                for who in (VISITOR, MEMBER, AUTHOR):
                    self.assertEqual(self.result("web_file", who, p_sha256=hash_of(secret)), "not_found")
                shown = self.paper(paper, MEMBER)["files"]["pdf"]
                self.assertEqual((shown["sha256"], shown["ready"]), (hash_of(clean), False))


class LockTest(PapersTest):
    def test_a_file_that_comes_and_a_paper_that_goes_do_not_block_each_other(self):
        for number in range(10):
            paper, content = self.create(), pdf(f"n{number}", PART)
            self.begin(paper, "pdf", content)
            with ThreadPoolExecutor(2) as pool:
                sent = pool.submit(self.send_part, paper, "pdf", content, 1)
                deleted = pool.submit(self.result, "web_paper_delete", p_paper=paper)
                self.assertIn(sent.result()["result"], ("saved", "not_found"))
                self.assertEqual(deleted.result(), "deleted")


class SpeedTest(PapersTest):
    def test_the_pages_are_fast(self):                                                         # 25
        paper = self.publish()
        self.owner.execute(
            "insert into ssc.papers (request_id, member_id, kind, state, title, authors, happened_on, background) "
            "select gen_random_uuid(), member_id, kind, state, title, authors, date '2020-01-01' + n, repeat('가', 1000) "
            "  from ssc.papers, generate_series(1, 299) n where id = %s", (paper,))
        self.owner.execute("insert into ssc.paper_files (paper_id, slot, name, sha256) "
                           "select p.id, f.slot, f.name, f.sha256 from ssc.papers p, ssc.paper_files f "
                           "where f.paper_id = %s and p.id <> f.paper_id", (paper,))
        self.owner.execute(
            "insert into ssc.paper_comments (id, paper_id, member_id, text) select gen_random_uuid(), %s, m.id, 'x' "
            "from ssc.members m, generate_series(1, 100) n", (paper,))
        self.owner.execute("analyze ssc.papers, ssc.paper_files, ssc.paper_comments")
        me = digest(str(MEMBER))
        for call, parameters in (("ssc.web_papers(%s)", (me,)), ("ssc.web_paper(%s, %s)", (paper, me)),
                                 ("ssc.web_file(%s)", (hash_of(pdf()),))):
            with self.subTest(call=call):
                samples = [measure_db_call_ms(self.owner, call, parameters, expected_result="ok")
                           for _ in range(30)]
                self.assertLessEqual(p95_ms(samples), 100)


class SessionTest(PapersTest):
    def test_a_session_tells_the_division_and_the_generation(self):
        self.owner.execute("update ssc.members set division = 'Circuit Design', generation = 2 where linux_account = 'ssc01'")
        (row,) = self.ask("web_session", MEMBER)
        self.assertEqual(list(row), ["member_id", "display_name", "email", "role", "linux_account", "division", "generation"])
        self.assertEqual((row["linux_account"], row["division"], row["generation"]), ("ssc01", "Circuit Design", 2))
        (row,) = self.ask("web_session", OWNER)
        self.assertEqual((row["division"], row["generation"]), (None, None))


if __name__ == "__main__":
    unittest.main()
