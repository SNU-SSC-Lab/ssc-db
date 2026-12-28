"""Pure unit tests for deploy/jwt_lib.py (JWKS validation, migration, rotation, site-key map)."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "deploy"))

import jwt_lib  # noqa: E402


class JwksValidationTest(unittest.TestCase):
    def test_migrate_plaintext_preserves_exact_utf8_bytes(self):
        raw_hex = "a1b2c3d4" * 8  # 64 ASCII chars, exact shape of old postgrest.env
        jwks = jwt_lib.migrate_plaintext_secret(raw_hex, kid="k1")
        kid, secret_bytes = jwt_lib.primary_signing_key(jwks)
        self.assertEqual(kid, "k1")
        self.assertEqual(secret_bytes, raw_hex.encode("utf-8"))

    def test_migrate_rejects_file_reference_or_short_secret(self):
        with self.assertRaises(ValueError):
            jwt_lib.migrate_plaintext_secret("@/etc/ssc-db/jwt.jwks")
        with self.assertRaises(ValueError):
            jwt_lib.migrate_plaintext_secret("short-secret")

    def test_add_and_prune_rotation_lifecycle(self):
        jwks = {"keys": [jwt_lib.make_jwk(b"A" * 32, "k1")]}
        jwks2, kid2, secret2 = jwt_lib.add_key(jwks)
        self.assertEqual(kid2, "k2")
        self.assertEqual(len(secret2), 32)
        self.assertEqual([k["kid"] for k in jwks2["keys"]], ["k1", "k2"])
        self.assertEqual(jwt_lib.primary_signing_key(jwks2), ("k2", secret2))

        # Adding duplicate kid is rejected.
        with self.assertRaises(ValueError):
            jwt_lib.add_key(jwks2, kid="k2")

        # Pruning to a missing kid is rejected (never leaves 0 keys).
        with self.assertRaises(ValueError):
            jwt_lib.prune_keys(jwks2, keep_kid="k99")

        # Pruning to k2 removes k1 and keeps k2.
        jwks3 = jwt_lib.prune_keys(jwks2, keep_kid="k2")
        self.assertEqual([k["kid"] for k in jwks3["keys"]], ["k2"])
        self.assertEqual(jwt_lib.primary_signing_key(jwks3), ("k2", secret2))

        # Next auto-generated kid increments past k2 -> k3.
        jwks4, kid3, _ = jwt_lib.add_key(jwks3)
        self.assertEqual(kid3, "k3")
        self.assertEqual([k["kid"] for k in jwks4["keys"]], ["k2", "k3"])

    def test_validate_rejects_malformed_jwks_variants(self):
        good = jwt_lib.make_jwk(b"Z" * 32, "k1")
        bad_cases = [
            "not-a-dict",
            {},
            {"keys": []},
            {"keys": ["not-a-dict"]},
            {"keys": [{**good, "kty": "RSA"}]},
            {"keys": [{**good, "alg": "HS512"}]},
            {"keys": [{**good, "kid": ""}]},
            {"keys": [{**good, "kid": "../bad"}]},
            {"keys": [good, good]},  # duplicate kid
            {"keys": [{**good, "k": jwt_lib.encode_b64url(b"short")}]},
            {"keys": [{**good, "k": "not valid base64url!!"}]},
        ]
        for case in bad_cases:
            with self.subTest(case=case):
                with self.assertRaises(ValueError):
                    jwt_lib.validate_jwks(case)

    def test_write_jwks_atomic_and_cli_init_or_migrate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            jwks_path = root / "jwt.jwks"
            env_path = root / "postgrest.env"

            # Plaintext upgrade path.
            old_secret = "f0" * 32
            env_path.write_text(f"PGRST_JWT_SECRET={old_secret}\n", encoding="utf-8")
            rc = jwt_lib.main(["init-or-migrate", "--jwks", str(jwks_path), "--env-file", str(env_path)])
            self.assertEqual(rc, 0)
            jwks = jwt_lib.parse_jwks_text(jwks_path.read_text(encoding="utf-8"))
            self.assertEqual(jwt_lib.primary_signing_key(jwks), ("k1", old_secret.encode("utf-8")))

            # Second run is idempotent and leaves the file intact.
            before = jwks_path.read_text(encoding="utf-8")
            self.assertEqual(
                jwt_lib.main(["init-or-migrate", "--jwks", str(jwks_path), "--env-file", str(env_path)]), 0
            )
            self.assertEqual(jwks_path.read_text(encoding="utf-8"), before)

            # Validate CLI rejects broken JSON file.
            broken = root / "broken.jwks"
            broken.write_text("{not json", encoding="utf-8")
            self.assertEqual(jwt_lib.main(["validate", str(broken)]), 1)

            # Add + out-key-file + prune via CLI.
            out_key = root / "k2.key"
            self.assertEqual(
                jwt_lib.main(["add", "--jwks", str(jwks_path), "--out-key-file", str(out_key)]), 0
            )
            k2_b64 = out_key.read_text(encoding="utf-8").strip()
            self.assertEqual(len(jwt_lib.decode_b64url(k2_b64)), 32)
            self.assertEqual(jwt_lib.main(["prune", "--jwks", str(jwks_path), "--keep", "k2"]), 0)
            final = json.loads(jwks_path.read_text(encoding="utf-8"))
            self.assertEqual([k["kid"] for k in final["keys"]], ["k2"])


class SiteKeyMapTest(unittest.TestCase):
    def test_format_and_parse_round_trip_with_multiple_keys(self):
        k1 = "a" * 64
        k2 = "b" * 64
        text = jwt_lib.format_site_key_map([k1, k2])
        self.assertEqual(jwt_lib.parse_site_keys(text), [k1, k2])

    def test_rejects_empty_or_malformed_map(self):
        for bad in ("", "# comment only\n", '  "short" 1;\n', "unquoted 1;\n"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    jwt_lib.parse_site_keys(bad)


if __name__ == "__main__":
    unittest.main()
