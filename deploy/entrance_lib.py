"""Pure helpers for DE-P1b PostgreSQL TLS 1.3 access control.

Pure functions handle IPv4 validation, postgresql.conf/pg_hba.conf/sysctl rendering,
and login-role allowlist validation without requiring Docker, systemd, or PostgreSQL.
"""
import argparse
import ipaddress
import shutil
import subprocess
import sys
from pathlib import Path

ALLOWED_LOGIN_ROLES: dict[str, str] = {
    "ssc_ax_app": "ssc_ax",
    "ssc_tcad_app": "ssc_tcad",
    "ssc_control_pc": "ssc_control",
    "ssc_control_laptop": "ssc_control",
    "ssc_control_worker": "ssc_control",
}

# How long a caller may keep the others waiting. A machine that freezes keeps its connection, and with it every lock.
# The bot commits after the answer of a function has reached it: that pause is limited. The site gets one limit for each
# function, below the 10 seconds after which nginx gives a call up and the function would go on alone. It counts from the
# start of the function, and before that a call may wait 5 seconds for a connection. PostgREST gives every call of the
# site the settings of ssc_web. deploy/README.md has what the longest call took.
TIME_LIMITS = {
    "ssc_ax_app": ("idle_in_transaction_session_timeout", "30s"),
    "ssc_web": ("statement_timeout", "8s"),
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
    control_pc_ip: str | None = None,
    control_laptop_ip: str | None = None,
    control_worker_ip: str | None = None,
) -> str:
    """Render role-scoped hostssl /32 pg_hba.conf rejecting all other TCP connections."""
    control_ips = {"pc": control_pc_ip, "laptop": control_laptop_ip, "worker": control_worker_ip}
    given = [ip for ip in control_ips.values() if ip]
    if not (ax_client_ip or tcad_client_ip or given):
        raise ValueError("at least one client is required")
    if len(set(given)) != len(given):
        raise ValueError("control machines require distinct client addresses")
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
    for machine, address in control_ips.items():
        if address is not None:
            try:
                ip = validate_ipv4(address)
            except ValueError:
                raise ValueError(f"invalid control {machine} address") from None
            lines.append(f"hostssl ssc             ssc_control_{machine} {ip}/32       scram-sha-256")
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


def missing_time_limits(conn) -> list[tuple[str, str, str]]:
    """The role, the setting and the value of each of TIME_LIMITS that does not hold. The bot has no login at first."""
    settings = dict(conn.execute("select rolname::text, coalesce(rolconfig, '{}') from pg_roles where rolname = any(%s)",
                                 (list(TIME_LIMITS),)))
    return [(role, name, value) for role, (name, value) in TIME_LIMITS.items()
            if role in settings and f"{name}={value}" not in settings[role]]


def set_time_limits(conn) -> None:
    from psycopg import sql

    for role, name, value in missing_time_limits(conn):
        conn.execute(sql.SQL("alter role {} set {} = {}").format(
            sql.Identifier(role), sql.Identifier(name), sql.Literal(value)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="entrance_lib.py")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_render = sub.add_parser("render-pg-access")
    p_render.add_argument("--ax-listen-ip", default=None)
    p_render.add_argument("--ax-client-ip", default=None)
    p_render.add_argument("--tcad-listen-ip", default=None)
    p_render.add_argument("--tcad-client-ip", default=None)
    p_render.add_argument("--control-listen-ip", action="append", default=[])
    p_render.add_argument("--control-pc-ip")
    p_render.add_argument("--control-laptop-ip")
    p_render.add_argument("--control-worker-ip")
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

    p_limits = sub.add_parser("time-limits")
    p_limits.add_argument("--check", action="store_true", help="say which one is missing, and set none")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "render-pg-access":
            if bool(args.ax_listen_ip) != bool(args.ax_client_ip):
                raise ValueError("--ax-listen-ip and --ax-client-ip must be provided together")
            if bool(args.tcad_listen_ip) != bool(args.tcad_client_ip):
                raise ValueError("--tcad-listen-ip and --tcad-client-ip must be provided together")
            if bool(args.control_listen_ip) != bool(
                    args.control_pc_ip or args.control_laptop_ip or args.control_worker_ip):
                raise ValueError("control access requires a listener and at least one machine")
            listen_ips = unique_listen_ips(args.ax_listen_ip, args.tcad_listen_ip, *args.control_listen_ip)
            args.conf_out.write_text(render_pg_tls_conf(listen_ips=listen_ips), encoding="utf-8")
            args.hba_out.write_text(
                render_pg_hba(ax_client_ip=args.ax_client_ip, tcad_client_ip=args.tcad_client_ip,
                              control_pc_ip=args.control_pc_ip, control_laptop_ip=args.control_laptop_ip,
                              control_worker_ip=args.control_worker_ip),
                encoding="utf-8",
            )
            args.sysctl_out.write_text(render_nonlocal_bind_sysctl(), encoding="utf-8")
            return 0

        if args.cmd == "check-local-ips":
            check_local_ips(args.ips)
            return 0

        if args.cmd == "time-limits":
            import psycopg

            with psycopg.connect("postgresql:///postgres?host=/run/postgresql") as conn:
                if not args.check:
                    set_time_limits(conn)
                missing = missing_time_limits(conn)
            for role, name, value in missing:
                print(f"entrance_lib: {role} has no {name} of {value}", file=sys.stderr)
            return 1 if missing else 0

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
                    set_time_limits(conn)
                    conn.commit()
            except psycopg.Error as exc:
                raise ValueError(f"database error: {exc}") from exc
            return 0
    except (ValueError, OSError) as exc:
        print(f"entrance_lib: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
