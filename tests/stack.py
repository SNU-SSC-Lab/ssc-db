"""Helpers for tests that need the disposable stack dev/run.sh starts."""
import base64
import hashlib
import hmac
import json
import os
import time
import unittest
import urllib.error
import urllib.request
from dataclasses import dataclass

import psycopg
from psycopg import conninfo

SCRATCH = "ssc_test_scratch"


@dataclass(frozen=True)
class Stack:
    owner_url: str
    rest_url: str
    jwt_secret: str


def stack() -> Stack:
    values = [os.environ.get(name) for name in ("SSC_DB_TEST_URL", "SSC_DB_TEST_REST", "SSC_DB_TEST_JWT_SECRET")]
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


def token(role: str, secret: str, *, ttl: int = 300) -> str:
    """An HS256 JWT with claims role and exp. A negative ttl gives an expired token."""
    def b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = b64(json.dumps({"role": role, "exp": int(time.time()) + ttl}).encode())
    signature = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{b64(signature)}"


def _send(request: urllib.request.Request, bearer: str | None, data: bytes | None) -> tuple[int, object]:
    if bearer:
        request.add_header("Authorization", f"Bearer {bearer}")
    try:
        with urllib.request.urlopen(request, data, timeout=10) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        return error.code, json.loads(error.read() or b"null")


def rpc(stack: Stack, function: str, bearer: str | None, args: dict) -> tuple[int, object]:
    request = urllib.request.Request(f"{stack.rest_url}/rpc/{function}", method="POST")
    request.add_header("Content-Type", "application/json")
    return _send(request, bearer, json.dumps(args).encode())


def get(stack: Stack, path: str, bearer: str | None) -> tuple[int, object]:
    return _send(urllib.request.Request(f"{stack.rest_url}{path}", method="GET"), bearer, None)
