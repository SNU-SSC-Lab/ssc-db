"""Pure unit tests for deploy/entrance_lib.py (IPv4, pg_hba, TLS conf, systemd drop-in, roles, bootstrap)."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "deploy"))

import entrance_lib  # noqa: E402
import verify  # noqa: E402


class VerifyTest(unittest.TestCase):
    def test_a_machine_without_the_update_settings_is_not_an_error(self):
        with mock.patch.object(verify, "UPDATE_SETTINGS", ROOT / "no such file"):
            self.assertIs(verify.updates_install_themselves(), False)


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
    def test_control_clients_are_individually_scoped(self):
        ips = {"pc": "192.0.2.7", "laptop": "192.0.2.8", "worker": "192.0.2.9"}
        hba = entrance_lib.render_pg_hba(**{f"control_{name}_ip": ip for name, ip in ips.items()})
        rules = [line.split() for line in hba.splitlines() if line.startswith("hostssl")]
        self.assertEqual(rules, [
            ["hostssl", "ssc", "ssc_control_" + name, ip + "/32", "scram-sha-256"]
            for name, ip in ips.items()
        ])
        for name in ips:
            role = "ssc_control_" + name
            self.assertEqual(entrance_lib.validate_login_role_pair(role, "ssc_control"), (role, "ssc_control"))
            with self.assertRaises(ValueError):
                entrance_lib.validate_login_role_pair(role, "ssc_ax")
        with self.assertRaises(ValueError):
            entrance_lib.validate_login_role_pair("ssc_control_db", "ssc_control")
        with self.assertRaises(ValueError):
            entrance_lib.render_pg_hba(control_pc_ip="192.0.2.7/24")
        with self.assertRaises(ValueError):
            entrance_lib.render_pg_hba(control_pc_ip=ips["pc"], control_laptop_ip=ips["pc"])
        with self.assertRaises(ValueError):
            entrance_lib.render_pg_hba(control_pc_ip=ips["pc"], control_worker_ip=ips["pc"])
        self.assertNotIn("ssc_control", entrance_lib.render_pg_hba(ax_client_ip=ips["pc"]))

    def test_control_cli_requires_listener_and_at_least_one_client(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            args = ["render-pg-access", "--conf-out", str(root / "c"), "--hba-out", str(root / "h"),
                    "--sysctl-out", str(root / "s")]
            listen = ["--control-listen-ip", "192.0.2.10"]
            self.assertEqual(entrance_lib.main(args + listen), 1)
            for name in ("pc", "worker"):
                client = [f"--control-{name}-ip", "192.0.2.11"]
                self.assertEqual(entrance_lib.main(args + client), 1)
                self.assertEqual(entrance_lib.main(args + listen + client), 0)
                self.assertIn(f"ssc_control_{name}", (root / "h").read_text())
                self.assertNotIn("ssc_control_laptop", (root / "h").read_text())

    def test_control_machines_can_arrive_on_two_addresses(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(entrance_lib.main([
                "render-pg-access", "--conf-out", str(root / "c"), "--hba-out", str(root / "h"),
                "--sysctl-out", str(root / "s"),
                "--control-listen-ip", "192.0.2.10", "--control-pc-ip", "192.0.2.11",
                "--control-listen-ip", "198.51.100.10", "--control-laptop-ip", "198.51.100.11",
                "--control-listen-ip", "192.0.2.10",
            ]), 0)
            self.assertIn("listen_addresses = '127.0.0.1,192.0.2.10,198.51.100.10'", (root / "c").read_text())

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

    def test_renders_nonlocal_bind_sysctl_and_parses_fib_trie_local_ips(self):
        sysctl = entrance_lib.render_nonlocal_bind_sysctl()
        self.assertIn("net.ipv4.ip_nonlocal_bind = 1\n", sysctl)

        sample_trie = (
            "Local:\n"
            "  |-- 127.0.0.1\n"
            "     /32 host LOCAL\n"
            "  |-- 192.0.2.10\n"
            "     /32 host LOCAL\n"
            "  |-- 192.0.2.255\n"
            "     /32 link BROADCAST\n"
        )
        local_ips = entrance_lib.parse_local_ipv4_from_fib_trie(sample_trie)
        self.assertEqual(local_ips, {"127.0.0.1", "192.0.2.10"})

    def test_cli_render_requires_paired_listen_and_client_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rc = entrance_lib.main([
                "render-pg-access",
                "--ax-listen-ip", "192.0.2.10",
                "--conf-out", str(root / "c.conf"),
                "--hba-out", str(root / "h.conf"),
                "--sysctl-out", str(root / "s.conf"),
            ])
            self.assertEqual(rc, 1)


if __name__ == "__main__":
    unittest.main()
