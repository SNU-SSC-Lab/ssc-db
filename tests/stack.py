"""Helpers for tests that need the disposable stack dev/run.sh starts."""
import hashlib
import json
import math
import os
import re
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import psycopg
from psycopg import conninfo

from ssc_db.rest import Rest, rpc, token

SCRATCH = "ssc_test_scratch"
ROLES = {"web": "ssc_web", "op": "ssc_web", "ax": "ssc_ax", "tcad": "ssc_tcad"}


@dataclass(frozen=True)
class Stack(Rest):
    owner_url: str


def stack() -> Stack:
    values = [os.environ.get(name) for name in ("SSC_DB_TEST_REST", "SSC_DB_TEST_JWT_SECRET", "SSC_DB_TEST_URL")]
    if all(values):
        return Stack(*values)
    message = "the development stack is not running (start it with dev/run.sh)"
    if os.environ.get("SSC_DB_TEST_STRICT") == "1":
        raise RuntimeError(message)
    raise unittest.SkipTest(message)


def assert_test_database(name: str) -> None:
    if not name.startswith("ssc_test"):
        raise RuntimeError(f"refusing to run against database {name}")


def scratch_database(stack: Stack) -> str:
    with psycopg.connect(stack.owner_url, autocommit=True) as conn:
        assert_test_database(conn.execute("select current_database()").fetchone()[0])
        conn.execute(f"drop database if exists {SCRATCH} with (force)")
        conn.execute(f"create database {SCRATCH}")
    return conninfo.make_conninfo(stack.owner_url, dbname=SCRATCH)


def digest(seed: str) -> str:
    """A session token's hash, as PostgREST and psycopg both take a bytea."""
    return "\\x" + hashlib.sha256(seed.encode()).hexdigest()


def utc(text: str) -> datetime:
    return datetime.fromisoformat(text).astimezone(timezone.utc)


def race(url: str, calls: list[tuple[str, tuple]]) -> list:
    """Run every (sql, parameters) in a connection of its own at the same moment. Returns their first values."""
    gate = threading.Barrier(len(calls))

    def run(call: tuple[str, tuple]):
        with psycopg.connect(url, autocommit=True) as conn:
            gate.wait(timeout=30)
            return conn.execute(*call).fetchone()[0]

    with ThreadPoolExecutor(len(calls)) as pool:
        return list(pool.map(run, calls))


class DatabaseTest(unittest.TestCase):
    """A test that starts with no member, no reservation and no sample."""

    @classmethod
    def setUpClass(cls):
        cls.stack = stack()
        cls.tokens = {role: token(role, cls.stack.jwt_secret) for role in set(ROLES.values())}

    def setUp(self):
        self.owner = psycopg.connect(self.stack.owner_url, autocommit=True)
        self.addCleanup(self.owner.close)
        assert_test_database(self.one("select current_database()"))
        self.owner.execute("truncate ssc.members, ssc.machine_samples restart identity cascade")

    def one(self, sql: str, *parameters):
        """The first value that the owner of the database reads."""
        return self.owner.execute(sql, parameters).fetchone()[0]

    def call(self, function: str, *, expect: int = 200, **arguments):
        """Call a function over PostgREST in the role that its prefix names. Returns the body."""
        role = ROLES[function.split("_")[0]]
        status, body = rpc(self.stack, function, self.tokens[role], json.loads(json.dumps(arguments, default=str)))
        self.assertEqual(status, expect, f"{function}: {body}")
        return body

    def member(self, number: int, *, role: str = "member", account: bool = True, active: bool = True) -> int:
        """Member 7 has the account ssc07, the Slack ID U0M07 and an open session of the token digest("7")."""
        member_id = self.one(
            "insert into ssc.members (slack_user_id, email, display_name, role, linux_account, active, updated_by) "
            "values (%s, %s, %s, %s, %s, %s, 'test') returning id",
            f"U0M{number:02}", f"m{number:02}@example.com", f"Member {number}", role,
            f"ssc{number:02}" if account else None, active)
        self.owner.execute("insert into ssc.sessions (token_hash, member_id, expires_at) "
                           "values (%s, %s, now() + interval '7 days')", (digest(str(number)), member_id))
        return member_id


def p95_ms(samples: list[float]) -> float:
    """Nearest-rank 95th percentile (ms) over a non-empty list of timings."""
    ordered = sorted(samples)
    return ordered[math.ceil(len(ordered) * 0.95) - 1]


def without_locks(conn: psycopg.Connection, function: str) -> None:
    """Replace a function by a copy that locks no row, to show that a race test finds the race."""
    source = conn.execute("select pg_get_functiondef(%s::regproc)", (function,)).fetchone()[0]
    unlocked = re.sub(r" for update( skip locked)?", "", source)
    if unlocked == source:
        raise ValueError(f"{function} locks nothing")
    conn.execute(unlocked)


def measure_db_call_ms(conn: psycopg.Connection, call: str, parameters: tuple, *, expected_result: str) -> float:
    """The time (ms) one function took inside PostgreSQL, without the way to it and back.

    A result other than expected_result divides by zero, so that a refused call cannot pass as a fast one.
    """
    sql = (f"explain (analyze, format json) "
           f"select 1 / case when (({call}) ->> 'result') = %s then 1 else 0 end")
    with psycopg.ClientCursor(conn) as cursor:
        plan = cursor.execute(sql, (*parameters, expected_result)).fetchone()[0]
    return float(plan[0]["Execution Time"])
