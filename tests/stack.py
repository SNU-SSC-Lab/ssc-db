"""Helpers for tests that need the disposable stack dev/run.sh starts."""
import contextlib
import hashlib
import json
import math
import os
import re
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import psycopg
from psycopg import conninfo
from psycopg.types.json import Jsonb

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
    """Run every (sql, parameters) in a connection of its own at the same moment.

    Returns their first values, or '42501' for a call that was refused.
    """
    gate = threading.Barrier(len(calls))

    def run(call: tuple[str, tuple]):
        with psycopg.connect(url, autocommit=True) as conn:
            gate.wait(timeout=30)
            try:
                return conn.execute(*call).fetchone()[0]
            except psycopg.errors.InsufficientPrivilege as refused:
                return refused.sqlstate

    with ThreadPoolExecutor(len(calls)) as pool:
        return list(pool.map(run, calls))


class DatabaseTest(unittest.TestCase):
    """A test that starts with no member, no reservation and no sample."""

    @classmethod
    def setUpClass(cls):
        cls.stack = stack()
        # A class can take longer than the five minutes of a token when the computer is busy.
        cls.tokens = {role: token(role, cls.stack.jwt_secret, ttl=3600) for role in set(ROLES.values())}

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
        self.open_session(number, member_id)
        return member_id

    def open_session(self, number: int, member_id: int) -> None:
        self.owner.execute("insert into ssc.sessions (token_hash, member_id, expires_at) "
                           "values (%s, %s, now() + interval '7 days')", (digest(str(number)), member_id))


def p95_ms(samples: list[float]) -> float:
    """Nearest-rank 95th percentile (ms) over a non-empty list of timings."""
    ordered = sorted(samples)
    return ordered[math.ceil(len(ordered) * 0.95) - 1]


def database_log(conn: psycopg.Connection) -> str:
    """The log of PostgreSQL, up to an error that this makes at the end. Never show it: other databases are in it."""
    end = f"end_{uuid.uuid4().hex}"
    with contextlib.suppress(psycopg.errors.UndefinedFunction):
        conn.execute(f"select {end}()")
    until = time.monotonic() + 30
    while True:
        (content,) = conn.execute("select pg_read_binary_file(pg_current_logfile())").fetchone()
        log = content.decode(errors="replace")
        if end in log:
            return log
        assert time.monotonic() < until, "the log does not show the last error"
        time.sleep(0.1)


def overlap(url: str, calls: list[tuple[str, tuple]]) -> list:
    """Run every (sql, parameters) in a transaction that stays open until all have answered. Returns their first values.

    None sees what another wrote, whatever the timing. A call that waits for another's lock is an error.
    """
    with contextlib.ExitStack() as stack:
        connections = [stack.enter_context(psycopg.connect(url, options="-c lock_timeout=5s")) for _ in calls]
        return [conn.execute(*call).fetchone()[0] for conn, call in zip(connections, calls)]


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


ALL = {"swb": 1, "sdevice": 1, "sprocess": 1, "svisual": 1, "sparallel": 1, "sde": 1, "ram_gib": 16}
EDIT = {"sde": 1, "ram_gib": 8}
MOMENTS = {
    "reservations": ("starts_at", "ends_at", "last_used_at", "created_at"),
    "takeovers": ("requested_at", "closes_at", "ends_at"),
    "stop_requests": ("requested_at", "finished_at"),
    "machine_samples": ("sampled_at",),
}


def wait_for_lock(conn: psycopg.Connection) -> None:
    """Return when some connection waits for a lock."""
    until = time.monotonic() + 30
    while not conn.execute("select exists (select from pg_stat_activity where wait_event_type = 'Lock')").fetchone()[0]:
        assert time.monotonic() < until, "nobody waits"


class TcadTest(DatabaseTest):
    """A test of the PC. Members are known by their number, and times are hours from now."""

    def at(self, hours: float) -> datetime:
        return self.one("select now()") + timedelta(hours=hours)

    def pass_time(self, hours: float) -> None:
        """now() cannot be set, so every stored time moves back instead."""
        self.owner.execute("delete from ssc.machine_samples where sampled_at < "
                           "(select max(sampled_at) from ssc.machine_samples)")
        for table, columns in MOMENTS.items():
            moved = ", ".join(f"{column} = {column} - %(span)s" for column in columns)
            self.owner.execute(f"update ssc.{table} set {moved}", {"span": timedelta(hours=hours)})

    def try_to_reserve(self, member: int, starts: float, ends: float, amounts: dict = ALL, **changed) -> dict:
        return self.call("web_reserve", **{
            "p_token_hash": digest(str(member)), "p_id": uuid.uuid4(), "p_machine": "pc",
            "p_starts_at": self.at(starts), "p_ends_at": self.at(ends), "p_amounts": amounts, **changed})

    def reserve(self, member: int, starts: float, ends: float, amounts: dict = ALL) -> str:
        """Returns the ID of the new reservation."""
        reservation = str(uuid.uuid4())
        self.assertEqual(self.try_to_reserve(member, starts, ends, amounts, p_id=reservation), {"result": "booked"})
        return reservation

    def take_over(self, member: int, target: str, ends: float, amounts: dict = ALL, **changed) -> dict:
        return self.call("web_take_over", **{
            "p_token_hash": digest(str(member)), "p_target": target, "p_id": uuid.uuid4(),
            "p_ends_at": self.at(ends), "p_amounts": amounts, **changed})

    def change_end(self, member: int, reservation: str, ends) -> dict:
        return self.call("web_change_end", p_token_hash=digest(str(member)), p_id=reservation,
                         p_ends_at=self.at(ends) if isinstance(ends, (int, float)) else ends)

    def cancel(self, member: int, reservation: str) -> dict:
        return self.call("web_cancel", p_token_hash=digest(str(member)), p_id=reservation)

    def sync(self, *seats: tuple[str, int, float], ago: float = 0, **changed) -> dict:
        """Send what the PC measured. A seat is (resource, member, hours since its last use)."""
        return self.call("tcad_sync", p_machine="pc", p_sample={
            "taken_at": self.at(-ago), "cpu_percent": 5, "ram_used_gib": 9.5, "ram_total_gib": 60,
            "disk_free_gib": 300, "accounts": [],
            "seats": [{"resource": resource, "linux_account": f"ssc{member:02}", "last_used_at": self.at(-idle)}
                      for resource, member, idle in seats],
            **changed})

    def mine(self, member: int) -> list[dict]:
        """What the command on the PC lists for this account."""
        return self.call("tcad_machines", p_linux_account=f"ssc{member:02}", p_from=self.at(0),
                         p_to=self.at(1))["my_reservations"]

    def page(self, member: int, hours: float = 24) -> dict:
        """What the site shows a member of the PC."""
        return self.call("web_machines", p_token_hash=digest(str(member)), p_from=self.at(-1),
                         p_to=self.at(hours))["machines"][0]

    def events(self) -> list[tuple]:
        """(action, account) of every event."""
        events = self.call("ax_reservation_events", p_after=0, p_limit=500)["events"]
        return [(event["action"], event["linux_account"]) for event in events]

    def fill_calendar(self, count: int) -> None:
        """Put this many reservations of other members into the calendar, one after the other from tomorrow on."""
        for number in range(30, 60):
            self.member(number)
        self.owner.execute(
            "insert into ssc.reservations (id, machine_id, member_id, starts_at, ends_at, bundle, amounts) "
            "select gen_random_uuid(), 'pc', m.id, begins, begins + interval '2 hours', 'edit', %s "
            "  from generate_series(1, %s) n, lateral (select now() + interval '1 day' + n * interval '2 hours') t (begins), "
            "       ssc.members m where m.linux_account = 'ssc' || 30 + mod(n, 30)", (Jsonb(EDIT), count))
        self.owner.execute("analyze ssc.reservations")
