"""Pure unit tests for deploy/entrance_lib.py (IPv4, pg_hba, TLS conf, systemd drop-in, roles, bootstrap)."""
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "deploy"))

import entrance_lib  # noqa: E402


class IpValidationTest(unittest.TestCase):
    def test_accepts_concrete_unicast_ipv4(self):
        self.assertEqual(entrance_lib.validate_ipv4("192.0.2.10"), "192.0.2.10")
        self.assertEqual(entrance_lib.validate_ipv4("198.51.100.25"), "198.51.100.25")
        self.assertEqual(entrance_lib.validate_ipv4("100.64.0.10"), "100.64.0.10")

    def test_rejects_loopback_unspecified_link_local_cidr_broadcast_and_injection(self):
        for bad in (
            "127.0.0.1",
            "0.0.0.0",
            "169.254.1.1",
            "255.255.255.255",
            "224.0.0.1",
            "192.0.2.10/32",
            " 192.0.2.10",
            "192.0.2.10;rm -rf /",
            "not-an-ip",
            "::1",
            "",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    entrance_lib.validate_ipv4(bad)


class RoleAllowlistTest(unittest.TestCase):
    def test_allows_only_expected_login_group_pairs(self):
        self.assertEqual(entrance_lib.validate_login_role_pair("ssc_ax_app", "ssc_ax"), ("ssc_ax_app", "ssc_ax"))
        self.assertEqual(
            entrance_lib.validate_login_role_pair("ssc_tcad_app", "ssc_tcad"),
            ("ssc_tcad_app", "ssc_tcad"),
        )
        for pair in (
            ("ssc_ax_app", "ssc_tcad"),
            ("ssc_tcad_app", "ssc_ax"),
            ("ssc_web_app", "ssc_web"),
            ("postgres", "ssc_ax"),
            ("ssc_rest", "ssc_web"),
        ):
            with self.subTest(pair=pair):
                with self.assertRaises(ValueError):
                    entrance_lib.validate_login_role_pair(*pair)


class PgAccessRenderingTest(unittest.TestCase):
    def test_ax_only_hba_and_tls_conf_reject_all_other_tcp(self):
        conf = entrance_lib.render_pg_tls_conf(listen_ips=["192.0.2.10"])
        self.assertIn("listen_addresses = '127.0.0.1,192.0.2.10'", conf)
        self.assertIn("ssl = on", conf)
        self.assertIn("ssl_min_protocol_version = 'TLSv1.3'", conf)
        self.assertIn("password_encryption = 'scram-sha-256'", conf)

        hba = entrance_lib.render_pg_hba(ax_client_ip="192.0.2.20")
        self.assertIn("hostssl ssc             ssc_ax_app      192.0.2.20/32       scram-sha-256", hba)
        self.assertNotIn("ssc_tcad_app", hba)
        self.assertIn("host    all             all             0.0.0.0/0               reject", hba)
        self.assertIn("host    all             all             ::/0                    reject", hba)

    def test_ax_and_tcad_dual_listener_uses_ssc_tcad_app_and_deduplicates_ips(self):
        conf = entrance_lib.render_pg_tls_conf(listen_ips=["192.0.2.10", "198.51.100.10", "192.0.2.10"])
        self.assertIn("listen_addresses = '127.0.0.1,192.0.2.10,198.51.100.10'", conf)

        hba = entrance_lib.render_pg_hba(ax_client_ip="192.0.2.20", tcad_client_ip="198.51.100.1")
        self.assertIn("hostssl ssc             ssc_ax_app      192.0.2.20/32       scram-sha-256", hba)
        self.assertIn("hostssl ssc             ssc_tcad_app    198.51.100.1/32       scram-sha-256", hba)

    def test_rejects_bad_cert_or_key_path_characters(self):
        with self.assertRaises(ValueError):
            entrance_lib.render_pg_tls_conf(listen_ips=["192.0.2.10"], cert_file="/tmp/a'b.crt")

    def test_requires_at_least_one_client_rule(self):
        with self.assertRaises(ValueError):
            entrance_lib.render_pg_hba()

    def test_systemd_dropin_with_and_without_tailscale(self):
        plain = entrance_lib.render_systemd_wait_dropin(["192.0.2.10"], wait_tailscale=False)
        self.assertIn("After=network-online.target\n", plain)
        self.assertNotIn("tailscaled.service", plain)
        self.assertIn("ExecStartPre=/opt/ssc-db/.venv/bin/python /opt/ssc-db/deploy/entrance_lib.py wait-ips --timeout 30 192.0.2.10\n", plain)
        self.assertNotIn("$", plain)

        ts = entrance_lib.render_systemd_wait_dropin(["192.0.2.10", "198.51.100.10"], wait_tailscale=True)
        self.assertIn("After=network-online.target tailscaled.service\n", ts)
        self.assertIn("Wants=network-online.target tailscaled.service\n", ts)
        self.assertIn("wait-ips --timeout 30 192.0.2.10 198.51.100.10\n", ts)

    def test_wait_ips_fails_immediately_for_unassigned_test_net_ip(self):
        rc = entrance_lib.main(["wait-ips", "--timeout", "0", "192.0.2.254"])
        self.assertEqual(rc, 1)

    def test_cli_render_requires_paired_listen_and_client_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rc = entrance_lib.main([
                "render-pg-access",
                "--ax-listen-ip", "192.0.2.10",
                "--conf-out", str(root / "c.conf"),
                "--hba-out", str(root / "h.conf"),
                "--dropin-out", str(root / "d.conf"),
            ])
            self.assertEqual(rc, 1)


class BootstrapValidationTest(unittest.TestCase):
    def test_normalizes_valid_arguments(self):
        self.assertEqual(
            entrance_lib.validate_bootstrap_args("U0OP01", "  Op@Example.COM ", " Admin User ", "SSC01"),
            ("U0OP01", "op@example.com", "Admin User", "ssc01"),
        )
        self.assertEqual(
            entrance_lib.validate_bootstrap_args("U0OP01", "op@example.com", "Admin", None),
            ("U0OP01", "op@example.com", "Admin", None),
        )

    def test_rejects_bad_slack_id_email_name_or_linux_account(self):
        bad_cases = [
            ("bad-id", "op@example.com", "Admin", None),
            ("U0OP01", "not-an-email", "Admin", None),
            ("U0OP01", "op@example.com", "   ", None),
            ("U0OP01", "op@example.com", "Admin", "root"),
            ("U0OP01", "op@example.com", "Admin", "ssc1"),
        ]
        for args in bad_cases:
            with self.subTest(args=args):
                with self.assertRaises(ValueError):
                    entrance_lib.validate_bootstrap_args(*args)


if __name__ == "__main__":
    unittest.main()
