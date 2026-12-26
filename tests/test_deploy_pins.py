"""The installer must put on the DB machine the versions the contract tests ran against."""
import re
import unittest
from pathlib import Path

import psycopg

from stack import stack

ROOT = Path(__file__).resolve().parent.parent
DEV_STACK = (ROOT / "dev" / "run.sh").read_text(encoding="utf-8")
INSTALLER = (ROOT / "deploy" / "install.sh").read_text(encoding="utf-8")


def one(pattern: str, text: str) -> str:
    found = re.findall(pattern, text, re.M)
    if len(found) != 1:
        raise AssertionError(f"expected one match for {pattern!r}, found {found}")
    return found[0]


class DeployPinsTest(unittest.TestCase):
    def test_postgrest_is_the_version_the_dev_stack_runs(self):
        self.assertEqual(one(r"^POSTGREST_VERSION=(\S+)$", INSTALLER),
                         one(r"^POSTGREST_IMAGE=postgrest/postgrest@sha256:\S+ # (\S+)$", DEV_STACK))

    def test_postgresql_is_the_major_version_the_tests_run_on(self):
        with psycopg.connect(stack().owner_url) as conn:
            running = conn.info.server_version // 10000
        self.assertEqual(int(one(r"^POSTGRES_MAJOR=(\d+)$", INSTALLER)), running)


if __name__ == "__main__":
    unittest.main()
