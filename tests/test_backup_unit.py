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
            dump = root / "ssc-db-20261227T030000Z.dump"
            dump.write_bytes(b"x")
            now = 2_000_000.0
            os.utime(dump, (now - 47 * 3600, now - 47 * 3600))
            ok, msg = backup_lib.check_backup_freshness(root, max_age_hours=48, now=now)
            self.assertTrue(ok, msg)
            os.utime(dump, (now - 49 * 3600, now - 49 * 3600))
            ok_stale, msg_stale = backup_lib.check_backup_freshness(root, max_age_hours=48, now=now)
            self.assertFalse(ok_stale)
            self.assertIn("48", msg_stale)


if __name__ == "__main__":
    unittest.main()
