"""Pure unit tests for deploy/members_lib.py (TSV import, PII-safe errors, list formatting, set args)."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "deploy"))

import members_lib  # noqa: E402


class ImportTsvParsingTest(unittest.TestCase):
    def test_parses_tsv_with_header_bom_crlf_comments_and_blank_optional_columns(self):
        tsv = (
            "\ufeff# comment line\r\n"
            "slack_user_id\temail\tdisplay_name\tlinux_account\trole\r\n"
            "\r\n"
            "U0OP01\t Op.One@Example.COM \t Op One \t SSC01 \t operator \r\n"
            "U0MEM01\tmem.one@example.com\tMember One\t\t\r\n"
            "U0MEM02\tmem.two@example.com\tMember Two\r\n"
            "U0MEM03\tmem.three@example.com\tMember Three\tssc03\r\n"
        )
        rows = members_lib.parse_import_tsv(tsv)
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[0].line_no, 4)
        self.assertEqual(rows[0].email, "op.one@example.com")
        self.assertEqual(rows[0].display_name, "Op One")
        self.assertEqual(rows[0].linux_account, "ssc01")
        self.assertEqual(rows[0].role, "operator")

        self.assertIsNone(rows[1].linux_account)
        self.assertIsNone(rows[1].role)
        self.assertIsNone(rows[2].linux_account)
        self.assertIsNone(rows[2].role)
        self.assertEqual(rows[3].linux_account, "ssc03")
        self.assertIsNone(rows[3].role)

    def test_rejects_bad_rows_with_line_number_and_zero_pii_leakage(self):
        sentinel_email = "secret.person@example.com"
        sentinel_name = "Secret Person Name"
        sentinel_sid = "U0SECRET99"

        cases = [
            (f"U0OK01\tok@example.com\tOk\tssc01\toperator\nBADID\t{sentinel_email}\t{sentinel_name}\n", "line 2"),
            (f"U0OK01\tok@example.com\tOk\tssc01\toperator\n{sentinel_sid}\tnot-an-email\t{sentinel_name}\n", "line 2"),
            (f"U0OK01\tok@example.com\tOk\tssc01\toperator\n{sentinel_sid}\t{sentinel_email}\t   \n", "line 2"),
            (f"U0OK01\tok@example.com\tOk\tssc01\toperator\n{sentinel_sid}\t{sentinel_email}\t{sentinel_name}\troot\n", "line 2"),
            (f"U0OK01\tok@example.com\tOk\tssc01\toperator\n{sentinel_sid}\t{sentinel_email}\t{sentinel_name}\tssc02\tadmin\n", "line 2"),
            (f"{sentinel_sid}\t{sentinel_email}\n", "line 1"),
            (f"{sentinel_sid}\t{sentinel_email}\t{sentinel_name}\tssc02\tmember\textra\n", "line 1"),
        ]
        for tsv, expected_line in cases:
            with self.subTest(expected_line=expected_line, tsv=tsv):
                with self.assertRaises(ValueError) as ctx:
                    members_lib.parse_import_tsv(tsv)
                msg = str(ctx.exception)
                self.assertIn(expected_line, msg)
                self.assertNotIn(sentinel_email, msg)
                self.assertNotIn(sentinel_name, msg)
                self.assertNotIn(sentinel_sid, msg)

    def test_rejects_within_file_duplicates_without_echoing_values(self):
        dup_sid = (
            "U0DUP01\ta@example.com\tA\tssc01\toperator\n"
            "U0DUP01\tb@example.com\tB\tssc02\tmember\n"
        )
        with self.assertRaises(ValueError) as ctx:
            members_lib.parse_import_tsv(dup_sid)
        self.assertIn("line 2", str(ctx.exception))
        self.assertIn("line 1", str(ctx.exception))
        self.assertNotIn("U0DUP01", str(ctx.exception))

        dup_email = (
            "U0ONE01\tsame@example.com\tA\tssc01\toperator\n"
            "U0TWO02\tSAME@example.com\tB\tssc02\tmember\n"
        )
        with self.assertRaises(ValueError) as ctx:
            members_lib.parse_import_tsv(dup_email)
        self.assertIn("line 2", str(ctx.exception))
        self.assertNotIn("same@example.com", str(ctx.exception).lower())

        dup_acct = (
            "U0ONE01\ta@example.com\tA\tssc01\toperator\n"
            "U0TWO02\tb@example.com\tB\tSSC01\tmember\n"
        )
        with self.assertRaises(ValueError) as ctx:
            members_lib.parse_import_tsv(dup_acct)
        self.assertIn("line 2", str(ctx.exception))
        self.assertNotIn("ssc01", str(ctx.exception).lower())

    def test_rejects_empty_input(self):
        for empty in ("", "  \n# only comment\n", "slack_user_id\temail\tdisplay_name\n"):
            with self.subTest(empty=empty):
                with self.assertRaises(ValueError):
                    members_lib.parse_import_tsv(empty)


class ListFormattingAndArgValidationTest(unittest.TestCase):
    def test_list_hides_email_and_slack_id_unless_full(self):
        sample = [
            ("U0OP01", "op@example.com", "Op User", "operator", "ssc01", True, True),
            ("U0MEM01", "mem@example.com", "Mem User", "member", None, False, False),
        ]
        brief = members_lib.format_member_list(sample, full=False)
        self.assertNotIn("U0OP01", brief)
        self.assertNotIn("op@example.com", brief)
        self.assertIn("Op User\toperator\tssc01\tyes\tyes", brief)
        self.assertIn("Mem User\tmember\t-\tno\tno", brief)

        full = members_lib.format_member_list(sample, full=True)
        self.assertIn("U0OP01\top@example.com\tOp User\toperator\tssc01\tyes\tyes", full)
        self.assertIn("U0MEM01\tmem@example.com\tMem User\tmember\t-\tno\tno", full)

    def test_set_argument_parsers_and_actor_validation(self):
        self.assertEqual(members_lib.parse_account_arg(None), (False, None))
        self.assertEqual(members_lib.parse_account_arg("none"), (True, None))
        self.assertEqual(members_lib.parse_account_arg("SSC09"), (True, "ssc09"))
        with self.assertRaises(ValueError):
            members_lib.parse_account_arg("root")

        self.assertEqual(members_lib.parse_role_arg("operator"), "operator")
        with self.assertRaises(ValueError):
            members_lib.parse_role_arg("admin")

        self.assertIs(members_lib.parse_active_arg("yes"), True)
        self.assertIs(members_lib.parse_active_arg("no"), False)
        with self.assertRaises(ValueError):
            members_lib.parse_active_arg("true")

        self.assertEqual(members_lib.validate_actor("cli:ssc-admin"), "cli:ssc-admin")
        with self.assertRaises(ValueError):
            members_lib.validate_actor("web:1")

    def test_format_import_action_tags_inactive_members_only(self):
        self.assertEqual(
            members_lib.format_import_action(2, "create", [], {"role": "operator", "linux_account": "ssc01", "active": True}),
            "line 2: create (role=operator, account=ssc01)",
        )
        self.assertEqual(
            members_lib.format_import_action(3, "create", [], {"role": "member", "linux_account": None, "active": True}),
            "line 3: create (role=member, account=-)",
        )
        self.assertEqual(
            members_lib.format_import_action(4, "update", ["display_name"], {"active": True}),
            "line 4: update (display_name)",
        )
        self.assertEqual(
            members_lib.format_import_action(5, "unchanged", [], {"active": True}),
            "line 5: unchanged",
        )
        self.assertEqual(
            members_lib.format_import_action(6, "update", ["display_name", "role"], {"active": False}),
            "line 6: update (display_name, role) (inactive)",
        )
        self.assertEqual(
            members_lib.format_import_action(7, "unchanged", [], {"active": False}),
            "line 7: unchanged (inactive)",
        )


if __name__ == "__main__":
    unittest.main()
