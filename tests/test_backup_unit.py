"""Unit tests for deploy/backup_lib.py (pure manifest, naming, and retention logic)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "deploy"))

import backup_lib  # noqa: E402


class BackupFilenameTest(unittest.TestCase):
    def test_accepts_valid_dump_filename(self):
        self.assertEqual(
            backup_lib.parse_backup_stem("ssc-db-20261227T030000Z.dump"),
            "ssc-db-20261227T030000Z",
        )

    def test_rejects_tmp_dotfiles_paths_and_malformed_timestamps(self):
        bad = [
            ".ssc-db-20261227T030000Z.dump.tmp",
            "ssc-db-20261227T030000Z.dump.tmp",
            "../ssc-db-20261227T030000Z.dump",
            "dir/ssc-db-20261227T030000Z.dump",
            "other-20261227T030000Z.dump",
            "ssc-db-20261227.dump",
            "ssc-db-20261227T030000Z.counts",
            "ssc-db-20261227T030000Z.sha256",
            "ssc-db-20261399T999999Z.dump",
            "",
        ]
        for name in bad:
            with self.subTest(name=name):
                self.assertIsNone(backup_lib.parse_backup_stem(name))


class ManifestCountsTest(unittest.TestCase):
    def test_round_trip_and_zero_diff(self):
        migrations = ["0001_members.sql", "0002_no_default_function_execute.sql"]
        counts = {
            "ssc.member_events": 250,
            "ssc.members": 200,
            "ssc.schema_migrations": 2,
            "ssc.sessions": 50,
        }
        text = backup_lib.format_manifest(migrations, counts, deployed_commit="a75292f")
        parsed_mig, parsed_counts = backup_lib.parse_manifest(text)
        self.assertEqual(parsed_mig, migrations)
        self.assertEqual(parsed_counts, counts)
        self.assertEqual(backup_lib.parse_deployed_commit(text), "a75292f")
        self.assertEqual(backup_lib.diff_counts(parsed_counts, counts), [])
        self.assertEqual(backup_lib.diff_migrations(parsed_mig, migrations), [])

    def test_detects_count_mismatch_missing_and_extra_tables(self):
        expected = {"ssc.members": 200, "ssc.sessions": 50}
        actual = {"ssc.members": 199, "ssc.extra": 1}
        diffs = backup_lib.diff_counts(expected, actual)
        joined = "\n".join(diffs)
        self.assertIn("ssc.members", joined)
        self.assertIn("200", joined)
        self.assertIn("199", joined)
        self.assertIn("ssc.sessions", joined)
        self.assertIn("ssc.extra", joined)

    def test_detects_migration_mismatch(self):
        diffs = backup_lib.diff_migrations(
            ["0001_members.sql", "0002_no_default_function_execute.sql"],
            ["0001_members.sql"],
        )
        self.assertEqual(len(diffs), 1)
        self.assertIn("0002_no_default_function_execute.sql", diffs[0])

    def test_rejects_malformed_manifest(self):
        for bad in [
            "",
            "table\tssc.members\t-1\n",
            "table\tssc.members\tnotanint\n",
            "table\tssc.members\t1\ntable\tssc.members\t2\n",
            "unknown\tfoo\n",
        ]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    backup_lib.parse_manifest(bad)


class RetentionPruningTest(unittest.TestCase):
    def test_select_expired_stems_keeps_newest_and_ignores_tmp(self):
        names = [f"ssc-db-202612{day:02d}T030000Z.dump" for day in range(1, 16)]
        names += [
            ".ssc-db-20261216T030000Z.dump.tmp",
            "ssc-db-20261201T030000Z.counts",
            "ssc-db-20261201T030000Z.sha256",
            "notes.txt",
        ]
        expired = backup_lib.select_expired_stems(names, keep=14)
        self.assertEqual(expired, ["ssc-db-20261201T030000Z"])
        self.assertEqual(backup_lib.select_expired_stems(names, keep=15), [])

    def test_prune_backup_dir_removes_only_expired_sets_and_keeps_recent_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for day in range(1, 16):
                stem = f"ssc-db-202612{day:02d}T030000Z"
                for ext in (".dump", ".counts", ".sha256"):
                    (root / f"{stem}{ext}").write_text("x", encoding="utf-8")
            fresh_tmp = root / ".ssc-db-20261216T030000Z.dump.tmp"
            fresh_tmp.write_text("in-flight", encoding="utf-8")
            stale_tmp = root / ".ssc-db-20261201T030000Z.dump.tmp"
            stale_tmp.write_text("stale", encoding="utf-8")
            os.utime(stale_tmp, (1_000_000, 1_000_000))
            fresh_stage = root / ".staging-ssc-db-20261216T030000Z.123"
            fresh_stage.mkdir()
            (fresh_stage / "in-flight.dump").write_text("x", encoding="utf-8")
            stale_stage = root / ".staging-ssc-db-20261201T030000Z.123"
            stale_stage.mkdir()
            (stale_stage / "old.dump").write_text("x", encoding="utf-8")
            os.utime(stale_stage, (1_000_000, 1_000_000))
            unrelated = root / "README.local"
            unrelated.write_text("keep", encoding="utf-8")

            removed = backup_lib.prune_backup_dir(root, keep=14, now=2_000_000)
            self.assertEqual(removed, ["ssc-db-20261201T030000Z"])
            self.assertFalse((root / "ssc-db-20261201T030000Z.dump").exists())
            self.assertFalse((root / "ssc-db-20261201T030000Z.counts").exists())
            self.assertFalse((root / "ssc-db-20261201T030000Z.sha256").exists())
            self.assertTrue((root / "ssc-db-20261202T030000Z.dump").exists())
            self.assertTrue((root / "ssc-db-20261215T030000Z.dump").exists())
            self.assertTrue(fresh_tmp.exists())
            self.assertFalse(stale_tmp.exists())
            self.assertTrue(fresh_stage.exists())
            self.assertFalse(stale_stage.exists())
            self.assertTrue(unrelated.exists())

    def test_prune_rejects_non_positive_keep(self):
        with self.assertRaises(ValueError):
            backup_lib.select_expired_stems([], keep=0)

    def test_prune_never_deletes_protected_stem_on_clock_skew(self):
        names = [f"ssc-db-202612{day:02d}T030000Z.dump" for day in range(2, 16)]
        # Newly written dump has an older clock-skewed timestamp.
        just_written = "ssc-db-20261201T030000Z"
        names.append(f"{just_written}.dump")
        expired = backup_lib.select_expired_stems(names, keep=14, protect=just_written)
        self.assertNotIn(just_written, expired)
        self.assertEqual(expired, ["ssc-db-20261202T030000Z"])


class BackupFreshnessTest(unittest.TestCase):
    def _write_triplet(self, root: Path, stem: str, mtime: float) -> Path:
        for ext in (".dump", ".counts", ".sha256"):
            p = root / f"{stem}{ext}"
            p.write_bytes(b"x")
            os.utime(p, (mtime, mtime))
        return root / f"{stem}.dump"

    def test_empty_dir_allowed_by_default_but_fails_when_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ok, msg = backup_lib.check_backup_freshness(root, require_backup=False)
            self.assertTrue(ok, msg)
            ok_req, msg_req = backup_lib.check_backup_freshness(root, require_backup=True)
            self.assertFalse(ok_req)
            self.assertIn("no backup", msg_req)

    def test_fresh_and_stale_48h_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = 2_000_000.0
            dump = self._write_triplet(root, "ssc-db-20261227T030000Z", now - 47 * 3600)
            ok, msg = backup_lib.check_backup_freshness(root, max_age_hours=48, now=now)
            self.assertTrue(ok, msg)
            os.utime(dump, (now - 49 * 3600, now - 49 * 3600))
            ok_stale, msg_stale = backup_lib.check_backup_freshness(root, max_age_hours=48, now=now)
            self.assertFalse(ok_stale)
            self.assertIn("48", msg_stale)

    def test_rejects_future_mtime_and_incomplete_or_empty_dumps(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = 2_000_000.0
            # 0-byte dump dated 300 days ahead with no sibling files must fail.
            bogus = root / "ssc-db-20271023T030000Z.dump"
            bogus.write_bytes(b"")
            os.utime(bogus, (now + 300 * 86400, now + 300 * 86400))
            ok_bogus, msg_bogus = backup_lib.check_backup_freshness(root, require_backup=True, now=now)
            self.assertFalse(ok_bogus, msg_bogus)
            ok_bogus_default, _ = backup_lib.check_backup_freshness(root, require_backup=False, now=now)
            self.assertFalse(ok_bogus_default)
            bogus.unlink()

            # Complete triplet dated 300 days ahead must fail future-mtime check.
            self._write_triplet(root, "ssc-db-20271023T030000Z", now + 300 * 86400)
            ok_future, msg_future = backup_lib.check_backup_freshness(root, require_backup=True, now=now)
            self.assertFalse(ok_future)
            self.assertIn("future", msg_future)

        # Small positive clock jitter (2 minutes) within tolerance still passes.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            now = 2_000_000.0
            self._write_triplet(root, "ssc-db-20261227T030000Z", now + 120)
            ok_jitter, msg_jitter = backup_lib.check_backup_freshness(root, require_backup=True, now=now)
            self.assertTrue(ok_jitter, msg_jitter)


class MigrationCompatibilityTest(unittest.TestCase):
    def test_equal_migrations_allowed_with_no_pending(self):
        avail = ["0001_members.sql", "0002_no_default_function_execute.sql"]
        pending, unknown = backup_lib.check_migration_compatibility(avail, avail)
        self.assertEqual(pending, [])
        self.assertEqual(unknown, [])

    def test_older_dump_allowed_returns_pending_migrations(self):
        applied = ["0001_members.sql"]
        avail = ["0001_members.sql", "0002_no_default_function_execute.sql", "0003_extra.sql"]
        pending, unknown = backup_lib.check_migration_compatibility(applied, avail)
        self.assertEqual(pending, ["0002_no_default_function_execute.sql", "0003_extra.sql"])
        self.assertEqual(unknown, [])

    def test_newer_dump_rejected_returns_unknown_migrations(self):
        applied = ["0001_members.sql", "0002_no_default_function_execute.sql", "0003_future.sql"]
        avail = ["0001_members.sql", "0002_no_default_function_execute.sql"]
        pending, unknown = backup_lib.check_migration_compatibility(applied, avail)
        self.assertEqual(pending, [])
        self.assertEqual(unknown, ["0003_future.sql"])

    def test_empty_applied_migrations_raises(self):
        with self.assertRaises(ValueError):
            backup_lib.check_migration_compatibility([], ["0001_members.sql"])

    def test_list_available_migrations_filters_numbered_sql_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ("0002_b.sql", "0001_a.sql", "README.md", "notes.sql", "123_short.sql"):
                (root / name).write_text("", encoding="utf-8")
            self.assertEqual(
                backup_lib.list_available_migrations(root),
                ["0001_a.sql", "0002_b.sql"],
            )


class RoleValidationTest(unittest.TestCase):
    def test_valid_roles_and_memberships_pass(self):
        errors = backup_lib.validate_role_state(
            {"ssc_web", "ssc_ax", "ssc_tcad", "ssc_control", "web_anon", "ssc_rest"},
            {"ssc_web", "web_anon"},
        )
        self.assertEqual(errors, [])

    def test_missing_roles_instruct_install_first(self):
        errors = backup_lib.validate_role_state(set(), set())
        self.assertEqual(len(errors), 1)
        self.assertIn("deploy/install.sh", errors[0])

    def test_missing_rest_membership_and_forbidden_memberships_rejected(self):
        errors = backup_lib.validate_role_state(
            {"ssc_web", "ssc_ax", "ssc_tcad", "ssc_control", "web_anon", "ssc_rest"},
            {"ssc_web", "ssc_ax", "ssc_tcad", "ssc_control"},
        )
        joined = "\n".join(errors)
        self.assertIn("web_anon", joined)
        self.assertIn("ssc_ax", joined)
        self.assertIn("ssc_tcad", joined)
        self.assertIn("ssc_control", joined)


class ExportRetentionTest(unittest.TestCase):
    def test_parse_export_stem_accepts_cms_and_rejects_plaintext_or_tmp(self):
        self.assertEqual(
            backup_lib.parse_export_stem("ssc-db-20261227T030000Z.dump.cms"),
            "ssc-db-20261227T030000Z",
        )
        bad = [
            "ssc-db-20261227T030000Z.dump",
            "ssc-db-20261227T030000Z.dump.cms.sha256",
            ".ssc-db-20261227T030000Z.dump.cms.123.tmp",
            "../ssc-db-20261227T030000Z.dump.cms",
            "ssc-db-20261399T999999Z.dump.cms",
            "",
        ]
        for name in bad:
            with self.subTest(name=name):
                self.assertIsNone(backup_lib.parse_export_stem(name))

    def test_prune_export_dir_keeps_14_protects_stem_and_cleans_stale_tmp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for day in range(2, 16):
                stem = f"ssc-db-202612{day:02d}T030000Z"
                for ext in (".dump.cms", ".dump.cms.sha256"):
                    (root / f"{stem}{ext}").write_bytes(b"enc")
            # Clock-skewed just-written export must be protected from pruning.
            just_written = "ssc-db-20261201T030000Z"
            for ext in (".dump.cms", ".dump.cms.sha256"):
                (root / f"{just_written}{ext}").write_bytes(b"enc-new")
            stale_tmp = root / ".ssc-db-20261201T030000Z.dump.cms.1.tmp"
            stale_tmp.write_bytes(b"old")
            os.utime(stale_tmp, (1_000_000, 1_000_000))
            fresh_tmp = root / ".ssc-db-20261216T030000Z.dump.cms.2.tmp"
            fresh_tmp.write_bytes(b"active")

            removed = backup_lib.prune_export_dir(root, keep=14, protect=just_written, now=2_000_000)
            self.assertEqual(removed, ["ssc-db-20261202T030000Z"])
            self.assertTrue((root / f"{just_written}.dump.cms").exists())
            self.assertTrue((root / f"{just_written}.dump.cms.sha256").exists())
            self.assertFalse((root / "ssc-db-20261202T030000Z.dump.cms").exists())
            self.assertFalse((root / "ssc-db-20261202T030000Z.dump.cms.sha256").exists())
            self.assertFalse(stale_tmp.exists())
            self.assertTrue(fresh_tmp.exists())


class SshdEffectiveConfigTest(unittest.TestCase):
    def test_parses_real_50_ssc_backup_conf_and_matches_sshd_t(self):
        conf = (ROOT / "deploy" / "50-ssc-backup.conf").read_text(encoding="utf-8")
        directives = backup_lib.parse_sshd_backup_directives(conf)
        self.assertIn("chrootdirectory /var/backups/ssc-db", directives)
        self.assertIn("forcecommand internal-sftp -R", directives)
        self.assertIn("disableforwarding yes", directives)
        self.assertIn("allowagentforwarding no", directives)
        self.assertIn("x11forwarding no", directives)
        self.assertEqual(backup_lib.check_sshd_backup_effective(conf, "\n".join(directives) + "\n"), [])

    def test_detects_missing_or_shadowed_directive(self):
        conf = (ROOT / "deploy" / "50-ssc-backup.conf").read_text(encoding="utf-8")
        # Simulate Include removed or AllowAgentForwarding overridden to yes.
        sshd_out = "\n".join([
            "authorizedkeysfile /etc/ssh/authorized_keys/%u",
            "chrootdirectory none",
            "forcecommand none",
            "disableforwarding no",
            "allowagentforwarding yes",
            "x11forwarding no",
            "permittty no",
            "passwordauthentication no",
        ])
        errors = backup_lib.check_sshd_backup_effective(conf, sshd_out)
        joined = "\n".join(errors)
        self.assertIn("chrootdirectory /var/backups/ssc-db", joined)
        self.assertIn("forcecommand internal-sftp -R", joined)
        self.assertIn("disableforwarding yes", joined)
        self.assertIn("allowagentforwarding no", joined)

    def test_rejects_empty_config_without_directives(self):
        with self.assertRaises(ValueError):
            backup_lib.check_sshd_backup_effective("# comment only\n", "disableforwarding yes\n")


if __name__ == "__main__":
    unittest.main()
