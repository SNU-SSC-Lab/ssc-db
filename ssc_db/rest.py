"""Call a PostgREST that serves this schema. deploy/verify.py and the tests share it."""
import base64
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass


@dataclass(frozen=True)
class Rest:
    rest_url: str
    jwt_secret: str | bytes


def token(
    role: str,
    secret: str | bytes,
    *,
    ttl: int = 300,
    kid: str | None = None,
) -> str:
    """An HS256 JWT with claims role and exp. A negative ttl gives an expired token."""
    def b64(raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()

    header: dict[str, str] = {"alg": "HS256", "typ": "JWT"}
    if kid is not None:
        header["kid"] = kid
    head = b64(json.dumps(header, separators=(",", ":")).encode())
    body = b64(json.dumps({"role": role, "exp": int(time.time()) + ttl}, separators=(",", ":")).encode())
    key_bytes = secret.encode() if isinstance(secret, str) else secret
    signature = hmac.new(key_bytes, f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{b64(signature)}"


def _decode_body(raw: bytes) -> object:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace")


def _send(
    request: urllib.request.Request,
    bearer: str | None,
    data: bytes | None,
    headers: dict[str, str] | None = None,
) -> tuple[int, object]:
    if bearer:
        request.add_header("Authorization", f"Bearer {bearer}")
    if headers:
        for name, value in headers.items():
            request.add_header(name, value)
    try:
        with urllib.request.urlopen(request, data, timeout=10) as response:
            return response.status, _decode_body(response.read())
    except urllib.error.HTTPError as error:
        return error.code, _decode_body(error.read())


def rpc(
    rest: Rest,
    function: str,
    bearer: str | None,
    args: dict,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, object]:
    request = urllib.request.Request(f"{rest.rest_url}/rpc/{function}", method="POST")
    request.add_header("Content-Type", "application/json")
    return _send(request, bearer, json.dumps(args).encode(), headers=headers)


def get(
    rest: Rest,
    path: str,
    bearer: str | None,
    *,
    headers: dict[str, str] | None = None,
) -> tuple[int, object]:
    return _send(urllib.request.Request(f"{rest.rest_url}{path}", method="GET"), bearer, None, headers=headers)
