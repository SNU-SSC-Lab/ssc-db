"""Helpers for tests that need the disposable stack dev/run.sh starts."""
import os
import unittest
from dataclasses import dataclass

import psycopg
from psycopg import conninfo

from ssc_db.rest import Rest

SCRATCH = "ssc_test_scratch"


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
