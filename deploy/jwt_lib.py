"""Symmetric HS256 JWKS and nginx site-key map helpers for PostgREST zero-downtime key rotation.

Pure functions handle JWKS validation, plaintext secret migration, key addition/pruning, and
site-key map parsing without requiring Docker or systemd.
"""
import argparse
import base64
import binascii
import json
import os
import re
import secrets
import sys
import tempfile
from pathlib import Path

KID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
AUTO_KID_RE = re.compile(r"^k(\d+)$")
SITE_KEY_LINE_RE = re.compile(r'^\s*"([A-Za-z0-9_-]{32,128})"\s+1;\s*$')
MIN_KEY_BYTES = 32


def decode_b64url(text: str) -> bytes:
    """Decode an unpadded or padded base64url string strictly, raising ValueError on invalid input."""
    if not isinstance(text, str) or not text or not re.fullmatch(r"[A-Za-z0-9_-]+={0,2}", text):
        raise ValueError("k must be a valid base64url string")
    pad = "=" * ((4 - len(text) % 4) % 4)
    try:
        return base64.urlsafe_b64decode(text + pad)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("invalid base64url encoding in k") from exc


def encode_b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def make_jwk(secret_bytes: bytes, kid: str) -> dict[str, str]:
    """Build one symmetric HS256 JWK after validating kid and minimum key length."""
    if not isinstance(kid, str) or not KID_RE.match(kid):
        raise ValueError(f"invalid kid {kid!r}: must match {KID_RE.pattern}")
    if not isinstance(secret_bytes, (bytes, bytearray)) or len(secret_bytes) < MIN_KEY_BYTES:
        raise ValueError(f"secret must be at least {MIN_KEY_BYTES} bytes")
    return {
        "kty": "oct",
        "alg": "HS256",
        "kid": kid,
        "k": encode_b64url(bytes(secret_bytes)),
    }


def validate_jwks(data: object) -> list[dict[str, str]]:
    """Validate a symmetric HS256 JWKS object and return its normalized keys list."""
    if not isinstance(data, dict):
        raise ValueError("JWKS root must be a JSON object")
    keys = data.get("keys")
    if not isinstance(keys, list) or not keys:
        raise ValueError("JWKS 'keys' must be a non-empty list")
    seen_kids: set[str] = set()
    validated: list[dict[str, str]] = []
    for idx, entry in enumerate(keys):
        if not isinstance(entry, dict):
            raise ValueError(f"keys[{idx}] must be a JSON object")
        if entry.get("kty") != "oct":
            raise ValueError(f"keys[{idx}]: kty must be 'oct'")
        if entry.get("alg") != "HS256":
            raise ValueError(f"keys[{idx}]: alg must be 'HS256'")
        kid = entry.get("kid")
        if not isinstance(kid, str) or not KID_RE.match(kid):
            raise ValueError(f"keys[{idx}]: invalid kid {kid!r}")
        if kid in seen_kids:
            raise ValueError(f"duplicate kid {kid!r}")
        seen_kids.add(kid)
        raw = decode_b64url(entry.get("k"))
        if len(raw) < MIN_KEY_BYTES:
            raise ValueError(f"keys[{idx}] ({kid}): key length {len(raw)} < {MIN_KEY_BYTES} bytes")
        validated.append({"kty": "oct", "alg": "HS256", "kid": kid, "k": entry["k"]})
    return validated


def parse_jwks_text(text: str) -> dict[str, list[dict[str, str]]]:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid JSON: {exc}") from exc
    return {"keys": validate_jwks(parsed)}


def migrate_plaintext_secret(raw_secret: str, *, kid: str = "k1") -> dict[str, list[dict[str, str]]]:
    """Wrap an existing plaintext PGRST_JWT_SECRET string's UTF-8 bytes into a 1-key JWKS."""
    if not isinstance(raw_secret, str) or raw_secret.startswith("@"):
        raise ValueError("expected a plaintext secret string, not a file reference")
    raw_bytes = raw_secret.encode("utf-8")
    return {"keys": [make_jwk(raw_bytes, kid)]}


def next_kid(jwks: dict[str, list[dict[str, str]]]) -> str:
    keys = validate_jwks(jwks)
    highest = 0
    for entry in keys:
        match = AUTO_KID_RE.match(entry["kid"])
        if match:
            highest = max(highest, int(match.group(1)))
    return f"k{highest + 1}"


def add_key(
    jwks: dict[str, list[dict[str, str]]],
    *,
    kid: str | None = None,
    secret_bytes: bytes | None = None,
) -> tuple[dict[str, list[dict[str, str]]], str, bytes]:
    """Return (updated_jwks, kid, secret_bytes) with a new unique HS256 key appended."""
    keys = validate_jwks(jwks)
    chosen_kid = next_kid(jwks) if kid is None else kid
    if any(entry["kid"] == chosen_kid for entry in keys):
        raise ValueError(f"kid {chosen_kid!r} already exists in JWKS")
    raw = secrets.token_bytes(32) if secret_bytes is None else bytes(secret_bytes)
    updated = {"keys": [*keys, make_jwk(raw, chosen_kid)]}
    validate_jwks(updated)
    return updated, chosen_kid, raw


def prune_keys(jwks: dict[str, list[dict[str, str]]], *, keep_kid: str) -> dict[str, list[dict[str, str]]]:
    """Keep only `keep_kid` in the JWKS; refuse if `keep_kid` is absent."""
    keys = validate_jwks(jwks)
    kept = [entry for entry in keys if entry["kid"] == keep_kid]
    if not kept:
        raise ValueError(f"kid {keep_kid!r} not found in JWKS; refusing to leave zero keys")
    return {"keys": kept}


def primary_signing_key(jwks: dict[str, list[dict[str, str]]]) -> tuple[str, bytes]:
    """Return (kid, secret_bytes) for the newest (last) key in a validated JWKS."""
    keys = validate_jwks(jwks)
    last = keys[-1]
    return last["kid"], decode_b64url(last["k"])


def parse_site_keys(text: str) -> list[str]:
    """Extract active site keys from /etc/ssc-db/nginx-site-key.map."""
    keys: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = SITE_KEY_LINE_RE.match(line)
        if not match:
            raise ValueError(f"malformed site-key map line: {raw_line!r}")
        keys.append(match.group(1))
    if not keys:
        raise ValueError("site-key map contains no active keys")
    return keys


def format_site_key_map(keys: list[str]) -> str:
    if not keys:
        raise ValueError("at least one site key is required")
    for key in keys:
        if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", key):
            raise ValueError("invalid site key format")
    lines = [
        "# Site boundary key(s) checked by nginx before limit_req.",
        "# To rotate without downtime, add a second line, reload nginx, update the site, then remove the old line.",
    ]
    for key in keys:
        lines.append(f'"{key}" 1;')
    return "\n".join(lines) + "\n"


def write_jwks_atomic(path: Path, jwks: dict[str, list[dict[str, str]]], *, group: str | None = None) -> None:
    """Validate, write to a same-directory temp file (0640), fsync, re-validate, and os.replace."""
    validate_jwks(jwks)
    payload = json.dumps(jwks, indent=2) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o640)
        if group is not None and hasattr(os, "geteuid") and os.geteuid() == 0:
            import grp

            gid = grp.getgrnam(group).gr_gid
            os.chown(tmp_path, 0, gid)
        # Re-read from disk before replacing live file.
        parse_jwks_text(tmp_path.read_text(encoding="utf-8"))
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jwt_lib.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init-or-migrate")
    p_init.add_argument("--jwks", required=True, type=Path)
    p_init.add_argument("--env-file", required=True, type=Path)
    p_init.add_argument("--group", default="ssc_rest")

    p_val = sub.add_parser("validate")
    p_val.add_argument("path", type=Path)

    p_kids = sub.add_parser("show-kids")
    p_kids.add_argument("--jwks", required=True, type=Path)

    p_add = sub.add_parser("add")
    p_add.add_argument("--jwks", required=True, type=Path)
    p_add.add_argument("--kid", default=None)
    p_add.add_argument("--secret-file", type=Path, default=None)
    p_add.add_argument("--out-key-file", type=Path, default=None)
    p_add.add_argument("--group", default="ssc_rest")

    p_prune = sub.add_parser("prune")
    p_prune.add_argument("--jwks", required=True, type=Path)
    p_prune.add_argument("--keep", required=True)
    p_prune.add_argument("--group", default="ssc_rest")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "validate":
            keys = validate_jwks(json.loads(args.path.read_text(encoding="utf-8")))
            print(f"valid: {len(keys)} key(s) ({', '.join(k['kid'] for k in keys)})")
            return 0
        if args.cmd == "show-kids":
            jwks = parse_jwks_text(args.jwks.read_text(encoding="utf-8"))
            for entry in jwks["keys"]:
                print(entry["kid"])
            return 0
        if args.cmd == "init-or-migrate":
            if args.jwks.is_file():
                parse_jwks_text(args.jwks.read_text(encoding="utf-8"))
                print("unchanged")
                return 0
            existing_secret: str | None = None
            if args.env_file.is_file():
                for line in args.env_file.read_text(encoding="utf-8").splitlines():
                    name, sep, value = line.partition("=")
                    if sep and name.strip() == "PGRST_JWT_SECRET" and value.strip() and not value.strip().startswith("@"):
                        existing_secret = value.strip()
                        break
            if existing_secret is not None:
                jwks = migrate_plaintext_secret(existing_secret, kid="k1")
                write_jwks_atomic(args.jwks, jwks, group=args.group)
                print("migrated")
            else:
                jwks = {"keys": [make_jwk(secrets.token_bytes(32), "k1")]}
                write_jwks_atomic(args.jwks, jwks, group=args.group)
                print("created")
            return 0
        if args.cmd == "add":
            jwks = parse_jwks_text(args.jwks.read_text(encoding="utf-8"))
            secret_bytes: bytes | None = None
            if args.secret_file is not None:
                raw_text = args.secret_file.read_text(encoding="utf-8").strip()
                secret_bytes = raw_text.encode("utf-8")
            updated, kid, raw = add_key(jwks, kid=args.kid, secret_bytes=secret_bytes)
            if args.out_key_file is not None:
                args.out_key_file.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(args.out_key_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(encode_b64url(raw) + "\n")
            write_jwks_atomic(args.jwks, updated, group=args.group)
            print(kid)
            return 0
        if args.cmd == "prune":
            jwks = parse_jwks_text(args.jwks.read_text(encoding="utf-8"))
            updated = prune_keys(jwks, keep_kid=args.keep)
            write_jwks_atomic(args.jwks, updated, group=args.group)
            print(args.keep)
            return 0
    except (ValueError, OSError) as exc:
        print(f"jwt_lib: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
