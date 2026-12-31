"""Who may change whom, and what a change does (SPEC-0001). The commands of members.sh are in test_members_cli.py."""
import json
from itertools import product

import psycopg
from psycopg.types.json import Jsonb

from ssc_db.rest import rpc
from stack import TcadTest, digest, race

TIERS = ("member", "owner", "admin", "superadmin")


class MembersTest(TcadTest):
    def update(self, asker: int, member: int, *, expect: int = 200, **changed):
        """Send the owners' screen of a member, who has the same number and ID, with some fields changed."""
        columns = ("role", "linux_account", "active", "division", "generation")
        now = self.owner.execute(f"select {', '.join(columns)} from ssc.members where id = %s", (member,)).fetchone()
        return self.call("op_update_member", expect=expect, p_token_hash=digest(str(asker)), p_member_id=member,
                         **{f"p_{column}": value for column, value in (dict(zip(columns, now)) | changed).items()})

    def register(self, asker: int, member: int, *, expect: int = 200, **changed):
        return self.call("ax_register_member", expect=expect, **{
            "p_slack_user_id": f"U0M{member:02}", "p_email": f"m{member:02}@example.com",
            "p_display_name": f"Member {member}", "p_actor": f"U0M{asker:02}", **changed})

    def set_active(self, asker: int, member: int, active: bool, *, expect: int = 200):
        return self.call("ax_set_active", expect=expect, p_slack_user_id=f"U0M{member:02}", p_active=active,
                         p_actor=f"U0M{asker:02}")

    def member_row(self, member: int, columns: str) -> tuple:
        return self.owner.execute(f"select {columns} from ssc.members where slack_user_id = %s",
                                  (f"U0M{member:02}",)).fetchone()


class TiersTest(MembersTest):
    """The table of the tiers. Member 1 asks, member 2 is changed, and member 9 is always a superadmin."""

    def tiers(self, *roles: str) -> None:
        self.owner.execute("truncate ssc.members restart identity cascade")
        for number, role in enumerate(roles, start=1):
            self.member(number, role=role)
        self.member(9, role="superadmin")

    def check(self, allowed: bool, ask, *arguments, **changed) -> None:
        answer = ask(*arguments, expect=200 if allowed else 403, **changed)
        self.assertEqual(answer if allowed else answer["code"], "updated" if allowed else "42501")

    def test_a_role_changes_only_below_an_admin_or_by_a_superadmin(self):
        may_make = {"member": (), "owner": (), "admin": ("member", "owner"), "superadmin": TIERS}
        for asker, before, after in product(TIERS, repeat=3):
            if before != after:
                with self.subTest(asker=asker, before=before, after=after):
                    self.tiers(asker, before)
                    allowed = {before, after} <= set(may_make[asker])
                    self.check(allowed, self.update, 1, 2, role=after)
                    self.assertEqual(self.member_row(2, "role::text"), (after if allowed else before,))

    def test_anything_else_changes_only_from_a_tier_above(self):
        below = {"member": (), "owner": ("member",), "admin": ("member", "owner"), "superadmin": TIERS}
        for asker, target in product(TIERS, repeat=2):
            for change in ({"division": "Analog"}, {"linux_account": None}, {"active": False}):
                with self.subTest(asker=asker, target=target, change=change):
                    self.tiers(asker, target)
                    self.check(target in below[asker], self.update, 1, 2, **change)

    def test_the_bot_changes_plain_members_only_whoever_it_names(self):
        for asker, target in product(TIERS, repeat=2):
            self.tiers(asker, target)
            for ask, change in ((self.register, {"p_display_name": "New name"}), (self.register, {"p_email": "new@example.com"}),
                                (self.set_active, {"active": False})):
                with self.subTest(asker=asker, target=target, ask=ask.__name__, change=change):
                    before = self.member_row(2, "to_jsonb(members)")
                    allowed = target == "member" and asker != "member"
                    self.check(allowed, ask, 1, 2, **change)
                    self.assertEqual(self.member_row(2, "to_jsonb(members)") == before, not allowed)

    def test_the_login_of_the_bot_does_not_open_the_account_of_a_superadmin(self):
        """Somebody has the login of the bot and nothing else, except a Google account of their own."""
        self.tiers()
        (victim,) = [row["slack_user_id"] for row in self.call("ax_members") if row["role"] == "superadmin"]
        status, _ = rpc(self.stack, "ax_register_member", self.tokens["ssc_ax"], {
            "p_slack_user_id": victim, "p_email": "thief@example.com", "p_display_name": "Member 9", "p_actor": victim})
        login = self.call("web_login", p_email="thief@example.com", p_google_sub="thief", p_token_hash=digest("thief"),
                          p_ttl="1 day")
        opened = [row["role"] for row in self.call("web_session", p_token_hash=digest("thief"))]
        self.assertEqual((status, login, opened), (403, "not_registered", []))

    def test_nobody_raises_themselves(self):
        for role, wanted in product(TIERS[:3], TIERS):
            if role != wanted:
                with self.subTest(role=role, wanted=wanted):
                    self.tiers(role)
                    self.check(False, self.update, 1, 1, role=wanted)
        self.tiers("superadmin")
        self.check(True, self.update, 1, 1, role="member")
        self.check(False, self.update, 1, 1, role="superadmin")

    def test_owners_and_above_register_new_people_as_members(self):
        self.tiers("member")
        self.assertEqual(self.register(1, 7, expect=403)["code"], "42501")
        self.assertIsNone(self.member_row(7, "id"))
        for asker in TIERS[1:]:
            with self.subTest(asker=asker):
                self.tiers(asker)
                self.assertEqual(self.register(1, 7), "created")
                self.assertEqual(self.member_row(7, "role::text, active"), ("member", True))

    def test_owners_and_above_manage_reservations(self):
        for asker in TIERS:
            self.tiers(asker, "member")
            self.sync(("swb", 2, 0))
            is_owner = asker != "member"
            for function, arguments in {
                "op_members": {},
                "op_set_open": {"p_machine": "pc", "p_open": True, "p_reason": None},
                "op_set_resource": {"p_machine": "pc", "p_resource": "swb", "p_capacity": 1, "p_per_reservation": 1},
                "op_stop_calculation": {"p_machine": "pc", "p_account": "ssc02", "p_reason": "too long"},
                "op_cancel": {"p_id": self.reserve(2, 1, 2), "p_reason": "broken"},
            }.items():
                with self.subTest(asker=asker, function=function):
                    self.call(function, expect=200 if is_owner else 403, p_token_hash=digest("1"), **arguments)
            with self.subTest(asker=asker):
                self.assertEqual(self.call("tcad_stop_calculation", p_linux_account="ssc01", p_machine="pc",
                                           p_account="ssc09", p_reason="too long")["result"],
                                 "nothing_runs" if is_owner else "forbidden")
                self.assertEqual(self.page(1)["state"]["seats"][0]["linux_account"], "ssc02" if is_owner else None)

    def test_a_button_counts_only_from_an_active_owner_or_above(self):
        self.tiers("owner", "member")
        self.owner.execute("update ssc.members set active = false where id = 1")
        for actor in ("U0M01", "U0M02", "U0M77", "ssc09", "", None):
            with self.subTest(actor=actor):
                self.assertEqual(self.register(1, 7, p_actor=actor, expect=403)["code"], "42501")
                self.assertEqual(self.call("ax_set_active", expect=403, p_slack_user_id="U0M02", p_active=False,
                                           p_actor=actor)["code"], "42501")


class ChangesTest(MembersTest):
    """Member 1 is the only superadmin."""

    def setUp(self):
        super().setUp()
        for number, role in enumerate(("superadmin", "member", "member"), start=1):
            self.member(number, role=role)

    def test_the_last_active_superadmin_stays(self):
        self.member(4, role="superadmin", active=False)
        self.assertEqual(self.update(1, 1, role="admin"), "last_operator")
        self.assertEqual(self.update(1, 1, active=False), "last_operator")
        self.assertEqual(self.member_row(1, "role::text, active"), ("superadmin", True))
        self.assertEqual(self.update(1, 4, active=True), "updated")
        self.assertEqual(self.update(1, 1, active=False), "updated")

    def test_one_of_two_who_demote_each_other_stays(self):                                   # defect 5
        demote = "select ssc.op_update_member(%s, %s, 'member', %s, true, null, null)"
        for _ in range(20):
            self.owner.execute("update ssc.members set role = 'superadmin' where id < 3")
            answers = race(self.stack.owner_url, [(demote, (digest("1"), 2, "ssc02")),
                                                  (demote, (digest("2"), 1, "ssc01"))])
            self.assertEqual(sorted(answers), ["42501", "updated"])
            self.assertEqual(self.one("select count(*) from ssc.members where role = 'superadmin'"), 1)

    def test_an_empty_field_empties_the_column(self):
        self.assertEqual(self.update(1, 2, division=" Digital ", generation=2), "updated")
        shown = next(row for row in self.call("op_members", p_token_hash=digest("1")) if row["member_id"] == 2)
        self.assertEqual((shown["division"], shown["generation"]), ("Digital", 2))
        self.assertEqual(self.update(1, 2, division="Digital"), "unchanged")
        self.assertEqual(self.update(1, 2, division="", generation=None, linux_account=""), "updated")
        cached = next(row for row in self.call("ax_members") if row["slack_user_id"] == "U0M02")
        self.assertEqual((cached["division"], cached["generation"], cached["linux_account"]), (None, None, None))
        for wrong in ({"generation": 0}, {"generation": 100}, {"division": "x" * 51}, {"role": None}, {"active": None}):
            with self.subTest(wrong=wrong):
                self.update(1, 2, expect=400, **wrong)

    def test_answers_that_change_nothing(self):
        self.owner.execute("update ssc.members set active = false where id = 3")
        for answer, expected in (
            (self.update(1, 2, linux_account="SSC03"), "account_taken"),
            (self.update(1, 2, linux_account=" SSC02"), "unchanged"),
            (self.set_active(1, 77, False), "not_found"),
            (self.set_active(1, 2, True), "unchanged"),
            (self.register(1, 2), "unchanged"),
            (self.register(1, 7, p_email=" M02@example.com"), "email_taken"),
            (self.register(1, 3, p_email="m02@example.com"), "email_taken"),
            (self.call("op_update_member", p_token_hash=digest("1"), p_member_id=77, p_role="member", p_linux_account="",
                       p_active=True, p_division="", p_generation=None), "not_found"),
        ):
            self.assertEqual(answer, expected)
        self.assertEqual(self.one("select count(*) from ssc.member_events"), 0)

    def test_who_comes_back_has_the_same_tier_and_account(self):
        self.member(4, role="owner")
        for member, leave, come_back in ((2, lambda: self.set_active(1, 2, False), lambda: self.register(1, 2)),
                                         (4, lambda: self.update(1, 4, active=False), lambda: self.update(1, 4, active=True))):
            before = self.member_row(member, "role::text, linux_account, active")
            self.assertEqual(leave(), "updated")
            self.assertEqual(self.one("select count(*) from ssc.sessions where member_id = %s", member), 0)
            self.assertIn(come_back(), ("reactivated", "updated"))
            self.assertEqual(self.member_row(member, "role::text, linux_account, active"), before)

    def test_an_old_page_does_not_undo_what_changed_since(self):
        page = {row["member_id"]: row for row in self.call("op_members", p_token_hash=digest("1"))}[2]
        self.assertEqual(self.set_active(1, 2, False), "updated")
        self.assertEqual(self.update(1, 2, active=True, division="Digital", updated_at=page["updated_at"]), "changed")
        self.assertEqual(self.member_row(2, "active, division"), (False, None))
        page = {row["member_id"]: row for row in self.call("op_members", p_token_hash=digest("1"))}[2]
        self.assertEqual(self.update(1, 2, division="Digital", updated_at=page["updated_at"]), "updated")
        self.assertEqual(self.member_row(2, "active, division"), (False, "Digital"))
        self.assertEqual(self.update(1, 2, active=True), "updated")                  # a site that does not send it yet

    def test_one_of_two_who_fill_in_the_same_page_is_told(self):
        self.member(4, role="superadmin")
        save = "select ssc.op_update_member(%s, 2, 'member', 'ssc02', true, %s, null, %s)"
        for number in range(10):
            (seen,) = self.member_row(2, "updated_at")
            answers = race(self.stack.owner_url, [(save, (digest("1"), f"One {number}", seen)),
                                                  (save, (digest("4"), f"Four {number}", seen))])
            self.assertEqual(sorted(answers), ["changed", "updated"])

    def test_a_new_email_forgets_the_google_account_and_its_sessions(self):
        self.owner.execute("update ssc.members set google_sub = 'sub-' || id")
        self.assertEqual(self.register(1, 2, p_display_name="New name"), "updated")
        self.assertEqual(self.register(1, 3, p_email="new@example.com"), "updated")
        self.assertEqual((self.member_row(2, "google_sub"), self.member_row(3, "google_sub")), (("sub-2",), (None,)))
        self.assertEqual(self.one("select array_agg(member_id order by member_id) from ssc.sessions"), [1, 2])

    def test_a_list_that_names_a_member_twice_is_refused(self):
        twice = Jsonb([{"slack_user_id": "U0M01", "role": role} for role in ("member", "superadmin")])
        with self.assertRaises(psycopg.errors.InvalidParameterValue):
            self.owner.execute("select ssc._change_members(null, 'cli:test', %s)", (twice,))
        self.assertEqual(self.member_row(1, "role::text"), ("superadmin",))

    def test_names_have_no_tab_and_no_line_break(self):
        self.assertEqual(self.register(1, 2, p_display_name=" New\tname\n"), "updated")
        self.assertEqual(self.update(1, 2, division="Analog\r\nRF"), "updated")
        self.assertEqual(self.member_row(2, "display_name, division"), ("New name", "Analog RF"))

    def test_an_event_says_who_changed_what(self):
        self.register(1, 4)
        self.update(1, 4, linux_account="ssc04")
        self.set_active(1, 4, False)
        self.register(1, 4, p_email="new@example.com")
        self.update(1, 4, role="admin")
        events = self.owner.execute("select actor, action, detail from ssc.member_events order by id").fetchall()
        self.assertEqual(events, [
            (actor, action, {"fields": fields, "old_role": old_role, "role": role, "linux_account": account, "active": active})
            for actor, action, fields, old_role, role, account, active in (
                ("ax:U0M01", "registered", [], None, "member", None, True),
                ("web:1", "updated", ["linux_account"], "member", "member", "ssc04", True),
                ("ax:U0M01", "deactivated", ["active"], "member", "member", "ssc04", False),
                ("ax:U0M01", "activated", ["email", "active"], "member", "member", "ssc04", True),
                ("web:1", "updated", ["role"], "member", "admin", "ssc04", True))])


class HistoryTest(MembersTest):
    """Member 1 is a superadmin, member 2 an owner and member 3 a plain member."""

    def setUp(self):
        super().setUp()
        for number, role in enumerate(("superadmin", "owner", "member"), start=1):
            self.member(number, role=role)

    def by_hand(self, member: int, **change) -> None:
        """What an operator does with deploy/members.sh."""
        self.owner.execute("select ssc._change_members(null, 'cli:tester', %s)",
                           (Jsonb([{"slack_user_id": f"U0M{member:02}", **change}]),))

    def test_the_bot_hears_of_every_change_to_the_rights_of_an_owner_or_above(self):
        self.update(1, 2, division="Digital")                                                       # not told
        self.update(1, 2, role="admin")
        self.update(1, 2, role="member")
        self.update(1, 3, linux_account=None)                                                       # not told
        self.update(1, 3, role="owner")
        self.by_hand(3, email="new@example.com")
        self.update(1, 3, active=False)
        self.update(1, 3, active=True)
        self.set_active(1, 2, False)                                                                # not told
        self.register(1, 2)                                                                         # not told
        self.register(1, 2, p_email="other@example.com")                                            # not told
        self.by_hand(4, email="m04@example.com", role="owner")
        self.by_hand(5, email="m05@example.com")                                                    # not told
        events = self.call("ax_member_events", p_after=0, p_limit=500)["events"]
        self.assertEqual([(e["slack_user_id"], e["actor"], e["actor_slack_user_id"], e["action"], e["detail"]["fields"],
                           e["detail"]["old_role"], e["detail"]["role"]) for e in events], [
            ("U0M02", "web:1", "U0M01", "updated", ["role"], "owner", "admin"),
            ("U0M02", "web:1", "U0M01", "updated", ["role"], "admin", "member"),
            ("U0M03", "web:1", "U0M01", "updated", ["role"], "member", "owner"),
            ("U0M03", "cli:tester", None, "updated", ["email"], "owner", "owner"),
            ("U0M03", "web:1", "U0M01", "deactivated", ["active"], "owner", "owner"),
            ("U0M03", "web:1", "U0M01", "activated", ["active"], "owner", "owner"),
            ("U0M04", "cli:tester", None, "registered", [], None, "owner")])
        self.assertEqual(set(events[0]), {"id", "at", "slack_user_id", "display_name", "actor", "actor_slack_user_id",
                                          "action", "detail"})
        self.assertNotIn("example.com", json.dumps(events))
        first = self.call("ax_member_events", p_after=0, p_limit=1)["events"]
        rest = self.call("ax_member_events", p_after=first[-1]["id"], p_limit=500)["events"]
        self.assertEqual(first + rest, events)
        for limit in (None, 0, 501):
            self.assertEqual(self.call("ax_member_events", expect=400, p_after=0, p_limit=limit)["code"], "22023")

    def test_events_from_before_do_not_stop_the_feed(self):
        self.owner.execute(
            "insert into ssc.member_events (member_id, actor, action, detail) values (1, 'web:login', 'google_linked', '{}'), "
            "(2, 'web:1', 'updated', '{\"role\": \"operator\", \"active\": true}'), "
            "(2, 'web:1', 'updated', '{\"fields\": [\"role\"], \"role\": \"owner\", \"active\": true}')")
        events = self.call("ax_member_events", p_after=0, p_limit=500)["events"]
        self.assertEqual([event["id"] for event in events], [3])
        self.assertEqual(len(self.call("op_history", p_token_hash=digest("2"))["members"]), 3)

    def test_owners_and_above_read_the_last_changes_of_members_and_records(self):
        self.update(1, 3, division="Digital")
        self.by_hand(3, display_name="New name")
        for day in (1, 2):
            self.owner.execute("insert into ssc.record_events (member_id, action, target, detail) "
                               "values (2, 'record_withdrawn', %s, '{\"reason\": \"asked for\"}')", (f"page-{day}",))
        history = self.call("op_history", p_token_hash=digest("2"))
        self.assertEqual([(e["actor"], e["actor_name"], e["display_name"], e["detail"]["fields"]) for e in history["members"]],
                         [("cli:tester", None, "New name", ["display_name"]), ("web:1", "Member 1", "New name", ["division"])])
        self.assertEqual([(e["actor_name"], e["action"], e["target"], e["detail"]) for e in history["records"]],
                         [("Member 2", "record_withdrawn", f"page-{day}", {"reason": "asked for"}) for day in (2, 1)])
        self.assertEqual(set(history["members"][0]), {"id", "at", "actor", "actor_name", "member_id", "display_name",
                                                      "action", "detail"})
        self.assertEqual(set(history["records"][0]), {"id", "at", "actor_name", "action", "target", "detail"})
        last = self.call("op_history", p_token_hash=digest("1"), p_limit=1)
        self.assertEqual((last["members"], last["records"]), (history["members"][:1], history["records"][:1]))
        self.assertEqual(self.call("op_history", expect=403, p_token_hash=digest("3"))["code"], "42501")
        self.assertEqual(self.call("op_history", expect=403, p_token_hash=digest("nobody"))["code"], "42501")
        for limit in (None, 0, 501):
            self.assertEqual(self.call("op_history", expect=400, p_token_hash=digest("1"), p_limit=limit)["code"], "22023")
