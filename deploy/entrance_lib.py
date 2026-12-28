"""Pure helpers for DE-P1b PostgreSQL TLS 1.3 access control and initial operator bootstrap.

Pure functions handle IPv4 validation, postgresql.conf/pg_hba.conf/sysctl rendering,
login-role allowlist validation, and bootstrap argument validation without requiring Docker,
systemd, or PostgreSQL.
"""
import argparse
import ipaddress
import re
import shutil
import subprocess
import sys
from pathlib import Path

SLACK_USER_ID_RE = re.compile(r"^[UW][A-Z0-9]{2,}$")
LINUX_ACCOUNT_RE = re.compile(r"^ssc[0-9]{2}$")
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
ALLOWED_LOGIN_ROLES: dict[str, str] = {
    "ssc_ax_app": "ssc_ax",
    "ssc_tcad_app": "ssc_tcad",
}


def validate_ipv4(value: str, label: str = "ip") -> str:
    """Validate a concrete unicast non-loopback IPv4 host address (no CIDR or whitespace)."""
    if not isinstance(value, str) or value != value.strip() or "/" in value:
        raise ValueError(f"{label} must be a plain IPv4 address without CIDR or whitespace: {value!r}")
    try:
        addr = ipaddress.IPv4Address(value)
    except ValueError as exc:
        raise ValueError(f"invalid IPv4 address for {label}: {value!r}") from exc
    if (
        addr.is_unspecified
        or addr.is_loopback
        or addr.is_multicast
        or addr.is_link_local
        or addr == ipaddress.IPv4Address("255.255.255.255")
    ):
        raise ValueError(f"{label} cannot be unspecified, loopback, link-local, multicast, or broadcast: {value!r}")
    return str(addr)


def unique_listen_ips(*ips: str | None) -> list[str]:
    """Validate and deduplicate non-None IPv4 listen addresses while preserving order."""
    result: list[str] = []
    for raw in ips:
        if raw is None:
            continue
        ip = validate_ipv4(raw, "listen_ip")
        if ip not in result:
            result.append(ip)
    if not result:
        raise ValueError("at least one listen IP is required")
    return result


def validate_login_role_pair(login_role: str, group_role: str) -> tuple[str, str]:
    """Ensure only the approved login-role -> group-role pairs can be provisioned."""
    expected_group = ALLOWED_LOGIN_ROLES.get(login_role)
    if expected_group is None or group_role != expected_group:
        raise ValueError(f"disallowed login/group role pair: {login_role!r} -> {group_role!r}")
    return login_role, group_role


def parse_local_ipv4_from_fib_trie(text: str) -> set[str]:
    """Extract /32 host LOCAL IPv4 addresses from Linux /proc/net/fib_trie text."""
    local_ips: set[str] = set()
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if "/32 host LOCAL" in line and i > 0:
            prev = lines[i - 1].strip()
            parts = prev.split()
            if parts:
                cand = parts[-1]
                try:
                    local_ips.add(str(ipaddress.IPv4Address(cand)))
                except ValueError:
                    pass
    return local_ips


def ip_is_assigned_locally(ip: str) -> bool:
    """Return True iff concrete IPv4 address ip is currently assigned to a local interface.

    Never relies on socket.bind(), because net.ipv4.ip_nonlocal_bind = 1 makes bind()
    succeed for arbitrary non-local addresses.
    """
    ip_bin = shutil.which("ip") or ("/usr/sbin/ip" if Path("/usr/sbin/ip").exists() else None)
    if ip_bin:
        res = subprocess.run([ip_bin, "-4", "-o", "addr", "show"], capture_output=True, text=True, check=False)
        if res.returncode == 0:
            return f"inet {ip}/" in res.stdout
    fib = Path("/proc/net/fib_trie")
    if fib.exists():
        return ip in parse_local_ipv4_from_fib_trie(fib.read_text(encoding="utf-8", errors="ignore"))
    raise ValueError("cannot inspect local interface addresses (neither iproute nor /proc/net/fib_trie available)")


def check_local_ips(ips: list[str]) -> None:
    """Verify every concrete IPv4 listen address is assigned to this host to catch typos."""
    for ip in unique_listen_ips(*ips):
        if not ip_is_assigned_locally(ip):
            raise ValueError(f"listen IP {ip} is not assigned to any interface on this host")


def render_pg_tls_conf(
    *,
    listen_ips: list[str],
    cert_file: str = "/etc/ssc-db/pg-tls/server.crt",
    key_file: str = "/etc/ssc-db/pg-tls/server.key",
) -> str:
    """Render conf.d/ssc-pg-access.conf enabling TLS 1.3 on 127.0.0.1 and explicit listen_ips."""
    for label, path in (("cert_file", cert_file), ("key_file", key_file)):
        if not path or any(c in path for c in ("'", "\n", "\r")):
            raise ValueError(f"invalid {label}: {path!r}")
    validated = unique_listen_ips(*listen_ips)
    addresses = ",".join(["127.0.0.1", *validated])
    return (
        "# Managed by deploy/set-pg-access.sh. Do not edit by hand.\n"
        f"listen_addresses = '{addresses}'\n"
        "ssl = on\n"
        f"ssl_cert_file = '{cert_file}'\n"
        f"ssl_key_file = '{key_file}'\n"
        "ssl_min_protocol_version = 'TLSv1.3'\n"
        "password_encryption = 'scram-sha-256'\n"
    )


def render_pg_hba(
    *,
    ax_client_ip: str | None = None,
    tcad_client_ip: str | None = None,
) -> str:
    """Render role-scoped hostssl /32 pg_hba.conf rejecting all other TCP connections."""
    if ax_client_ip is None and tcad_client_ip is None:
        raise ValueError("at least one of ax_client_ip or tcad_client_ip is required")
    lines = [
        "# Managed by deploy/set-pg-access.sh. Do not edit by hand.",
        "# Local Unix socket connections use peer authentication only.",
        "local   all             postgres                                peer",
        "local   ssc             ssc_rest                                peer",
        "local   all             all                                     peer",
        "",
        "# Role-scoped TLS 1.3 TCP access (strict /32 allowlist per caller).",
    ]
    if ax_client_ip is not None:
        ip = validate_ipv4(ax_client_ip, "ax_client_ip")
        lines.append(f"hostssl ssc             ssc_ax_app      {ip}/32       scram-sha-256")
    if tcad_client_ip is not None:
        ip = validate_ipv4(tcad_client_ip, "tcad_client_ip")
        lines.append(f"hostssl ssc             ssc_tcad_app    {ip}/32       scram-sha-256")
    lines.extend([
        "",
        "# Reject every other TCP connection (non-TLS, postgres, other roles, other IPs).",
        "host    all             all             0.0.0.0/0               reject",
        "host    all             all             ::/0                    reject",
    ])
    return "\n".join(lines) + "\n"


def render_nonlocal_bind_sysctl() -> str:
    """Allow PostgreSQL to start even if a secondary/VPN listen IP is not yet assigned at boot."""
    return (
        "# Managed by deploy/set-pg-access.sh. Do not edit by hand.\n"
        "net.ipv4.ip_nonlocal_bind = 1\n"
    )


def validate_bootstrap_args(
    slack_user_id: str,
    email: str,
    display_name: str,
    linux_account: str | None = None,
) -> tuple[str, str, str, str | None]:
    """Validate and normalize bootstrap-operator arguments against schema 0001 constraints."""
    sid = (slack_user_id or "").strip()
    if not SLACK_USER_ID_RE.match(sid):
        raise ValueError(f"invalid slack_user_id {slack_user_id!r}: must match {SLACK_USER_ID_RE.pattern}")
    norm_email = (email or "").strip().lower()
    if not EMAIL_RE.match(norm_email) or len(norm_email) > 254:
        raise ValueError(f"invalid email {email!r}")
    norm_name = (display_name or "").strip()
    if not norm_name or len(norm_name) > 200:
        raise ValueError("display_name must be 1..200 characters")
    norm_acct: str | None = None
    if linux_account is not None and linux_account.strip():
        norm_acct = linux_account.strip().lower()
        if not LINUX_ACCOUNT_RE.match(norm_acct):
            raise ValueError(f"invalid linux_account {linux_account!r}: must match {LINUX_ACCOUNT_RE.pattern}")
    return sid, norm_email, norm_name, norm_acct


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="entrance_lib.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_render = sub.add_parser("render-pg-access")
    p_render.add_argument("--ax-listen-ip", default=None)
    p_render.add_argument("--ax-client-ip", default=None)
    p_render.add_argument("--tcad-listen-ip", default=None)
    p_render.add_argument("--tcad-client-ip", default=None)
    p_render.add_argument("--conf-out", required=True, type=Path)
    p_render.add_argument("--hba-out", required=True, type=Path)
    p_render.add_argument("--sysctl-out", required=True, type=Path)

    p_check = sub.add_parser("check-local-ips")
    p_check.add_argument("ips", nargs="+")

    p_role = sub.add_parser("ensure-login-role")
    p_role.add_argument("--socket", default="/run/postgresql")
    p_role.add_argument("--database", default="ssc")
    p_role.add_argument("--login-role", required=True)
    p_role.add_argument("--group-role", required=True)
    p_role.add_argument("--set-password-stdin", action="store_true")

    p_boot = sub.add_parser("bootstrap-operator")
    p_boot.add_argument("--socket", default="/run/postgresql")
    p_boot.add_argument("--database", default="ssc")
    p_boot.add_argument("--slack-user-id", required=True)
    p_boot.add_argument("--email", required=True)
    p_boot.add_argument("--display-name", required=True)
    p_boot.add_argument("--linux-account", default=None)

    args = parser.parse_args(argv)
    try:
        if args.cmd == "render-pg-access":
            if bool(args.ax_listen_ip) != bool(args.ax_client_ip):
                raise ValueError("--ax-listen-ip and --ax-client-ip must be provided together")
            if bool(args.tcad_listen_ip) != bool(args.tcad_client_ip):
                raise ValueError("--tcad-listen-ip and --tcad-client-ip must be provided together")
            listen_ips = unique_listen_ips(args.ax_listen_ip, args.tcad_listen_ip)
            args.conf_out.write_text(render_pg_tls_conf(listen_ips=listen_ips), encoding="utf-8")
            args.hba_out.write_text(
                render_pg_hba(ax_client_ip=args.ax_client_ip, tcad_client_ip=args.tcad_client_ip),
                encoding="utf-8",
            )
            args.sysctl_out.write_text(render_nonlocal_bind_sysctl(), encoding="utf-8")
            return 0

        if args.cmd == "check-local-ips":
            check_local_ips(args.ips)
            return 0

        if args.cmd == "ensure-login-role":
            import psycopg
            from psycopg import sql

            login_role, group_role = validate_login_role_pair(args.login_role, args.group_role)
            pw = sys.stdin.read().strip() if args.set_password_stdin else None
            if args.set_password_stdin and len(pw) < 32:
                raise ValueError("password from stdin must be at least 32 characters")
            conninfo = f"postgresql:///{args.database}?host={args.socket}"
            try:
                with psycopg.connect(conninfo, autocommit=False) as conn:
                    has_group = conn.execute(
                        "select 1 from pg_roles where rolname = %s", (group_role,)
                    ).fetchone()
                    if not has_group:
                        raise ValueError(f"group role {group_role!r} does not exist; run migrations first")
                    conn.execute("set local password_encryption = 'scram-sha-256'")
                    exists = conn.execute(
                        "select 1 from pg_roles where rolname = %s", (login_role,)
                    ).fetchone()
                    if not exists:
                        if pw is None:
                            raise ValueError(f"login role {login_role!r} does not exist and no password was given")
                        conn.execute(sql.SQL("create role {} login inherit").format(sql.Identifier(login_role)))
                    if pw is not None:
                        conn.execute(
                            sql.SQL("alter role {} with login inherit password {}").format(
                                sql.Identifier(login_role), sql.Literal(pw)
                            )
                        )
                    else:
                        conn.execute(sql.SQL("alter role {} with login inherit").format(sql.Identifier(login_role)))
                    conn.execute(
                        sql.SQL("grant {} to {}").format(sql.Identifier(group_role), sql.Identifier(login_role))
                    )
                    conn.commit()
            except psycopg.Error as exc:
                raise ValueError(f"database error: {exc}") from exc
            return 0

        if args.cmd == "bootstrap-operator":
            import psycopg

            sid, mail, name, acct = validate_bootstrap_args(
                args.slack_user_id, args.email, args.display_name, args.linux_account
            )
            conninfo = f"postgresql:///{args.database}?host={args.socket}"
            try:
                with psycopg.connect(conninfo, autocommit=False) as conn:
                    reg = conn.execute(
                        "select ssc.ax_register_member(%s, %s, %s, 'bootstrap')",
                        (sid, mail, name),
                    ).fetchone()[0]
                    if reg == "email_taken":
                        conn.rollback()
                        raise ValueError(f"email {mail!r} already belongs to another member")
                    row = conn.execute(
                        "select id, role::text, linux_account, active from ssc.members "
                        "where slack_user_id = %s for update",
                        (sid,),
                    ).fetchone()
                    if row is None:
                        conn.rollback()
                        raise ValueError(f"registered member {sid} not found")
                    mid, cur_role, cur_acct, cur_active = row
                    if acct is not None and conn.execute(
                        "select 1 from ssc.members where linux_account = %s and id <> %s",
                        (acct, mid),
                    ).fetchone():
                        conn.rollback()
                        raise ValueError(f"linux_account {acct!r} is already assigned to another member")
                    new_acct = acct if acct is not None else cur_acct
                    if cur_role == "operator" and cur_active and cur_acct == new_acct:
                        conn.commit()
                        print(f"unchanged ({reg}, member_id={mid})")
                        return 0
                    conn.execute(
                        "update ssc.members set role = 'operator', active = true, linux_account = %s, "
                        "updated_at = now(), updated_by = 'bootstrap' where id = %s",
                        (new_acct, mid),
                    )
                    conn.execute(
                        "insert into ssc.member_events (member_id, actor, action, detail) "
                        "values (%s, 'bootstrap', 'promoted_operator', "
                        "jsonb_build_object('role', 'operator', 'linux_account', %s::text))",
                        (mid, new_acct),
                    )
                    conn.commit()
                    print(f"bootstrapped ({reg}, member_id={mid}, role=operator)")
                    return 0
            except psycopg.Error as exc:
                raise ValueError(f"database error: {exc}") from exc
    except (ValueError, OSError) as exc:
        print(f"entrance_lib: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
