"""The commands of deploy/members.sh (SPEC-0001): what a roster may say, and what import, set and list do."""
import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

from psycopg.conninfo import make_conninfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "deploy"))

import members_lib  # noqa: E402
from stack import TcadTest, digest  # noqa: E402

TOP = "U0TOP01\ttop@example.com\tTop\tssc01\tsuperadmin\n"


class RosterTest(unittest.TestCase):
    def test_reads_a_file_from_a_spreadsheet(self):
        self.assertEqual(members_lib.read_roster(
            "\ufeff# comment line\r\n"
            "slack_user_id\temail\tdisplay_name\tlinux_account\trole\tdivision\tgeneration\r\n"
            "\r\n"
            "U0TOP01\t Top.One@Example.COM \t Top One \t SSC01 \t SuperAdmin \t Analog \t 2 \r\n"
            "U0MEM01\tmem.one@example.com\tMember One\t\t\t\t1\r\n"
            "U0MEM02\tmem.two@example.com\tMember Two\r\n"
        ), {
            "line 4": {"slack_user_id": "U0TOP01", "email": "top.one@example.com", "display_name": "Top One",
                       "linux_account": "ssc01", "role": "superadmin", "division": "Analog", "generation": "2"},
            "line 5": {"slack_user_id": "U0MEM01", "email": "mem.one@example.com", "display_name": "Member One",
                       "generation": "1"},
            "line 6": {"slack_user_id": "U0MEM02", "email": "mem.two@example.com", "display_name": "Member Two"},
        })

    def test_an_error_names_the_line_and_the_column_and_quotes_nothing(self):
        secret = ("U0SECRET9", "secret.person@example.com", "Secret Person")
        sid, mail, name = secret
        for row, reason in (
            (("BADID", mail, name), "invalid slack_user_id"),
            ((sid, "not-an-email", name), "invalid email"),
            ((sid, "x" * 250 + "@example.com", name), "invalid email"),
            ((sid, mail, "   "), "invalid display_name"),
            ((sid, mail, name, "root"), "invalid linux_account"),
            ((sid, mail, name, "", "operator"), "invalid role"),
            ((sid, mail, name, "", "", "x" * 51), "invalid division"),
            ((sid, mail, name, "", "", "", "0"), "invalid generation"),
            ((sid, mail, name, "", "", "", "second"), "invalid generation"),
            ((sid, mail), r"expected 3 to 7 tab-separated columns \(got 2\)"),
            ((sid, mail, name, "", "", "", "", "more"), r"expected 3 to 7 tab-separated columns \(got 8\)"),
            (("U0TOP01", mail, name), r"duplicate slack_user_id \(first seen on line 1\)"),
            ((sid, "TOP@example.com", name), r"duplicate email \(first seen on line 1\)"),
            ((sid, mail, name, "SSC01"), r"duplicate linux_account \(first seen on line 1\)"),
        ):
            with self.subTest(reason=reason), self.assertRaisesRegex(ValueError, rf"\Aline 2: {reason}\Z") as raised:
                members_lib.read_roster(TOP + "\t".join(row))
            self.assertFalse([value for value in secret if value in str(raised.exception)])

    def test_a_roster_without_a_member_is_an_error(self):
        for empty in ("", "  \n# only comment\n", "slack_user_id\temail\tdisplay_name\n"):
            with self.subTest(empty=empty), self.assertRaisesRegex(ValueError, "no member"):
                members_lib.read_roster(empty)


class CommandTest(TcadTest):
    def members(self, *argv: str, roster: str = "", refused: str | None = None) -> list[str]:
        """Run a command in a session of another time zone. Returns its lines, or checks why it was refused."""
        url = make_conninfo(self.stack.owner_url, options="-c TimeZone=Asia/Seoul")
        with mock.patch("sys.stdin", io.StringIO(roster)), contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            code = members_lib.main(["--url", url, "--user", "tester", *argv])
        self.assertEqual((code, err.getvalue()), (0, "") if refused is None else (1, f"members: {refused}\n"))
        if refused:
            self.assertEqual(out.getvalue(), "")
        return out.getvalue().splitlines()

    def rows(self, columns: str = "slack_user_id, email, linux_account, role::text") -> list[tuple]:
        return self.owner.execute(f"select {columns} from ssc.members order by slack_user_id").fetchall()

    def test_thirty_members_go_through_plan_and_import_once(self):
        roster = TOP + "".join(f"U0M{n:02}\tm{n:02}@example.com\tMember {n}\tssc{n:02}\t\tDigital\t{1 + n % 2}\n"
                               for n in range(2, 31))
        plan = self.members("import", "--plan", roster=roster)
        self.assertEqual(plan[-1], "plan: created=30 updated=0 unchanged=0 (nothing was changed)")
        self.assertEqual(plan[0], "line 1: created: role=superadmin, account=ssc01, active=yes")
        self.assertEqual((self.rows(), self.one("select count(*) from ssc.member_events")), ([], 0))
        self.assertEqual(self.members("import", roster=roster),
                         plan[:-1] + ["imported: created=30 updated=0 unchanged=0"])
        self.assertEqual(self.owner.execute("select distinct actor, action from ssc.member_events").fetchall(),
                         [("cli:tester", "registered")])
        everything = "select jsonb_agg(m order by id), (select count(*) from ssc.member_events) from ssc.members m"
        before = self.owner.execute(everything).fetchone()
        self.assertEqual(self.members("import", roster=roster)[-1], "imported: created=0 updated=0 unchanged=30")
        self.assertEqual(self.owner.execute(everything).fetchone(), before)

    def test_the_first_import_needs_a_superadmin(self):
        for role in ("member", "owner", "admin"):
            self.members("import", roster=TOP.replace("superadmin", role), refused="an active superadmin has to remain")
        self.assertEqual(self.rows(), [])
        self.members("import", roster="U0M02\tm02@example.com\tMember\n" + TOP)
        self.assertEqual(len(self.rows()), 2)

    def test_two_members_swap_their_emails_and_accounts(self):                               # defect 6
        self.members("import", roster=TOP + "U0M02\tm02@example.com\tTwo\tssc02\nU0M03\tm03@example.com\tThree\tssc03\n")
        self.open_session(2, self.one("select id from ssc.members where slack_user_id = 'U0M02'"))
        held = self.reserve(2, 1, 2)
        swap = "U0M02\tm03@example.com\tTwo\tssc03\nU0M03\tm02@example.com\tThree\tssc02\n"
        for argv in (["--plan"], []):
            self.assertEqual(self.members("import", *argv, roster=swap)[:-1], [
                "line 1: updated (email, linux_account): role=member, account=ssc03, active=yes",
                "line 2: updated (email, linux_account): role=member, account=ssc02, active=yes"])
        self.assertEqual(self.rows()[:2], [("U0M02", "m03@example.com", "ssc03", "member"),
                                           ("U0M03", "m02@example.com", "ssc02", "member")])
        self.assertEqual([r["id"] for r in self.mine(3)], [held])

    def test_a_refused_line_undoes_the_whole_import(self):
        self.members("import", roster=TOP + "U0M02\tm02@example.com\tTwo\tssc02\n")
        before = self.rows()
        for last, column in (("U0M04\tm02@example.com\tFour\n", "email"),
                             ("U0M04\tm04@example.com\tFour\tssc02\n", "linux_account")):
            for argv in (["--plan"], []):
                self.members("import", *argv, roster="U0M03\tm03@example.com\tThree\n" + last,
                             refused=f"line 2: {column} belongs to another member")
        self.assertEqual(self.rows(), before)

    def test_an_empty_cell_keeps_what_was_there(self):
        self.members("import", roster=TOP + "U0M02\tm02@example.com\tTwo\tssc02\towner\tDigital\t1\n")
        self.members("set", "U0M02", "--active", "no")
        self.assertEqual(self.members("import", roster="U0M02\tm02@example.com\tNew name\t\t\t\t2\n")[0],
                         "line 1: updated (generation, display_name): role=owner, account=ssc02, active=no")

    def test_the_last_superadmin_stays_unless_the_same_import_names_another(self):
        self.members("import", roster=TOP + "U0M02\tm02@example.com\tTwo\n")
        reason = "an active superadmin has to remain"
        self.members("set", "U0TOP01", "--active", "no", refused=reason)
        self.members("set", "U0TOP01", "--role", "admin", refused=reason)
        self.members("import", roster=TOP.replace("superadmin", "member"), refused=reason)
        self.members("import", roster=TOP.replace("superadmin", "member") + "U0M02\tm02@example.com\tTwo\t\tsuperadmin\n")
        self.assertEqual([role for _, _, _, role in self.rows()], ["superadmin", "member"])

    def test_set_ends_the_reservations_and_the_sessions_of_a_member_who_leaves(self):
        self.member(1, role="superadmin")
        for number, option in ((2, ("--active", "no")), (3, ("--account", "none"))):
            self.member(number)
            self.reserve(number, 0, 1)
            self.assertIn(": updated (", self.members("set", f"U0M{number:02}", *option)[0])
            self.assertEqual(self.one("select count(*) from ssc.reservations "
                                      "where state = 'booked' and ends_at > now()"), 0)
        self.assertEqual([m for m, in self.owner.execute("select member_id from ssc.sessions order by 1")], [1, 3])
        ends = self.one("select detail ->> 'new_ends_at' from ssc.reservation_events where actor = 'cli:tester' limit 1")
        self.assertRegex(ends, r"\+00:00\Z")

    def test_set_says_what_it_did(self):
        self.member(1, role="superadmin")
        self.member(2)
        self.assertEqual(self.members("set", "U0M02", "--role", "admin", "--account", "SSC07"),
                         ["U0M02: updated (role, linux_account): role=admin, account=ssc07, active=yes"])
        self.assertEqual(self.members("set", "U0M02", "--role", "admin"),
                         ["U0M02: unchanged: role=admin, account=ssc07, active=yes"])
        self.members("set", "U0M02", "--account", "ssc01", refused="U0M02: linux_account belongs to another member")
        self.members("set", "U0M02", "--account", "root", refused="invalid linux_account")
        self.members("set", "U0M02", refused="name at least one of --account, --role, --active and --unlink-google")
        self.members("set", "U0M77", "--active", "no", refused="U0M77 is not a member")

    def test_a_member_with_a_new_google_account_comes_in_again(self):
        self.member(1, role="superadmin")
        self.member(2)
        held = self.reserve(2, 1, 2)

        def login(google_sub: str) -> str:
            return self.call("web_login", p_email="m02@example.com", p_google_sub=google_sub,
                             p_token_hash=digest(google_sub), p_ttl="7 days")
        self.assertEqual((login("the-old-one"), login("the-new-one")), ("ok", "account_mismatch"))
        self.assertEqual(self.members("set", "U0M02", "--unlink-google"),
                         ["U0M02: updated (google_sub): role=member, account=ssc02, active=yes"])
        self.assertEqual(self.call("web_session", p_token_hash=digest("the-old-one")), [])
        self.assertEqual((login("the-new-one"), login("the-old-one")), ("ok", "account_mismatch"))
        self.assertEqual([r["id"] for r in self.mine(2)], [held])
        self.assertEqual(self.owner.execute("select actor, action, detail -> 'fields' from ssc.member_events order by id").fetchall(), [
            ("web:login", "google_linked", None), ("cli:tester", "updated", ["google_sub"]), ("web:login", "google_linked", None)])
        self.assertEqual(self.members("set", "U0M01", "--unlink-google"),
                         ["U0M01: unchanged: role=superadmin, account=ssc01, active=yes"])

    def test_list_shows_emails_and_slack_ids_only_with_full(self):
        self.members("import", roster=TOP + "U0M02\tm02@example.com\tTwo\t\t\tDigital\t1\n")
        self.assertEqual(self.members("list"), [
            "display_name\trole\tlinux_account\tdivision\tgeneration\tactive\tgoogle",
            "Two\tmember\t-\tDigital\t1\tyes\tno",
            "Top\tsuperadmin\tssc01\t-\t-\tyes\tno"])
        self.assertEqual(self.members("list", "--full")[1], "U0M02\tm02@example.com\tTwo\tmember\t-\tDigital\t1\tyes\tno")

    def test_a_database_from_before_the_tiers_names_its_first_superadmin(self):
        self.member(1, role="owner")
        self.member(2)
        self.members("set", "U0M02", "--account", "none", refused="an active superadmin has to remain")
        self.assertEqual(self.call("ax_register_member", p_slack_user_id="U0M03", p_email="m03@example.com",
                                   p_display_name="Three", p_actor="U0M01"), "created")
        self.members("set", "U0M01", "--role", "superadmin")
        self.members("set", "U0M02", "--account", "none")

    def test_an_error_of_the_database_is_not_quoted(self):
        self.member(1, role="superadmin")
        with mock.patch.dict(members_lib.COLUMNS, email=".*"):
            self.members("import", roster="U0M02\tnot-an-email\tTwo\n", refused="CheckViolation (sqlstate=23514)")


if __name__ == "__main__":
    unittest.main()
