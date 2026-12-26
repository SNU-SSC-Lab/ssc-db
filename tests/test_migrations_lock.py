import hashlib
import unittest
from pathlib import Path

from ssc_db.migrate import MIGRATIONS, pending

ROOT = Path(__file__).resolve().parent.parent


def locked() -> dict[str, str]:
    lines = (ROOT / "migrations.lock").read_text(encoding="ascii").splitlines()
    return {name: digest for digest, name in (line.split("  ", 1) for line in lines if line)}


def files() -> list[Path]:
    return sorted(MIGRATIONS.glob("*.sql"))


class MigrationsLockTest(unittest.TestCase):
    def test_the_runner_applies_every_sql_file(self):
        self.assertEqual(files(), pending(set(), MIGRATIONS))

    def test_every_migration_is_locked(self):
        self.assertEqual({p.name for p in files()}, set(locked()))

    def test_locked_files_are_unchanged(self):
        for path in files():
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), locked()[path.name], path.name)

    def test_numbers_run_from_one_without_gaps(self):
        self.assertEqual([int(p.name[:4]) for p in files()], list(range(1, len(files()) + 1)))

    def test_first_migration_is_the_website_file(self):
        self.assertEqual(locked()["0001_members.sql"],
                         "693ef2a098c273ef48712f5dfbb312840c035f2907ddf63c0f4bea56ca851513")
