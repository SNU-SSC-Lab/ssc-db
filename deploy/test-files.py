"""Check the files of the records where deploy/install.sh ran: the services, the addresses that nginx takes, the backup
and a restoration. deploy/test.sh runs it as root in its container, which has sshd and the certificate of a backup by
then. It writes records and replaces the database, so it refuses a machine that is no container.
The numbers beside the checks are acceptance rows of SPEC-0004.

    /opt/ssc-db/.venv/bin/python /opt/ssc-db/deploy/test-files.py <key of the backup> <its certificate>
"""
import base64
import email.message
import grp
import hashlib
import http.client
import json
import os
import pwd
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

DEPLOY = Path(__file__).resolve().parent
sys.path[:0] = [str(DEPLOY.parent), str(DEPLOY), str(DEPLOY.parent / "tests")]
import jwt_lib  # noqa: E402
import verify  # noqa: E402
from records import pdf, record  # noqa: E402
from ssc_db.file_link import signed_path  # noqa: E402
from ssc_db.rest import token  # noqa: E402

DISK, EXPORT = Path("/srv/ssc/files"), Path("/var/backups/ssc-db/export")
DUMPS = Path("/var/backups/ssc-db/local")
KEY = verify.load_files_key()
SESSION = secrets.token_bytes(32)
PART = 8 * 1024 * 1024

SLIDES, PAGE, DRAWING = b"%PDF-1.4 slides", b"<script>alert(1)</script>", b"<svg onload='alert(1)'/>"
PHOTO, VIEW = b"a photo and where it was taken", b"RIFF a small view"
LATE, WAITING = b"it comes by itself", os.urandom(12 * 1024 * 1024)
KOREAN = "3주차 발표 (1) \"초안\"; it's.pdf"


def step(text: str) -> None:
    print(f"-- {text}", flush=True)


def check(what: str, got, wanted) -> None:
    if got != wanted:
        raise SystemExit(f"FAIL: {what}: got {got!r}, want {wanted!r}")


def sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


# ---------------------------------------------------------------- the machine

def shell(*command: str, expect: int = 0, **options) -> str:
    done = subprocess.run(command, capture_output=True, text=True, **options)
    if done.returncode != expect:
        raise SystemExit(f"FAIL: {' '.join(command)} ended with {done.returncode}\n{done.stdout}{done.stderr}")
    return done.stdout + done.stderr


def connect(database: str = "ssc") -> psycopg.Connection:
    """The database knows its owner by the system user who opens the socket."""
    os.seteuid(pwd.getpwnam("postgres").pw_uid)
    try:
        return psycopg.connect(f"postgresql:///{database}?host=/run/postgresql", autocommit=True)
    finally:
        os.seteuid(0)


def call(statement: str, *parameters):
    with connect() as conn:
        return conn.execute(statement, parameters).fetchone()[0]


def attach(name: str, content: bytes, media_type: str, view: bytes | None = None) -> dict:
    return pdf(name, name=name, sha256=sha(content), bytes=len(content), media_type=media_type,
               view=view and {"sha256": sha(view), "bytes": len(view)})


def send(source_id: str, contents: list[bytes], files: list[dict], *, parts_sent: int = 1000) -> int:
    """Saves a record and sends the files that it wants, as ax-server does. Returns its ID."""
    by_hash = {sha(content): content for content in contents}
    given = Jsonb(record(source_id, files=files))
    with connect() as conn:
        wanted = conn.execute("select ssc.ax_save_record('sessions', %s) -> 'wanted'", (given,)).fetchone()[0]
        for sha256 in wanted:
            content = by_hash[sha256]
            parts = range(0, len(content), PART)
            for number, start in enumerate(parts[:parts_sent], 1):
                sent = conn.execute("select ssc.ax_save_file_part(%s, %s, %s, %s) ->> 'result'",
                                    (sha256, number, len(parts), content[start:start + PART])).fetchone()[0]
                check("a part", sent, "ok")
        return conn.execute("select id from ssc.records where source_id = %s", (source_id,)).fetchone()[0]


def run_service(name: str, *, expect: int = 0) -> None:
    done = subprocess.run(["systemctl", "start", name], capture_output=True, text=True)
    if (done.returncode != 0) != (expect != 0):
        raise SystemExit(f"FAIL: {name} ended with {done.returncode}\n" + shell("journalctl", "-u", name, "-n", "30"))


def look_like(path: Path, wanted: str) -> None:
    found = path.stat()
    owner, group = pwd.getpwuid(found.st_uid).pw_name, grp.getgrgid(found.st_gid).gr_name
    check(str(path), f"{found.st_mode & 0o7777:o} {owner}:{group}", wanted)


# ---------------------------------------------------------------- a browser

def ask(path: str, method: str = "GET", *, conn: http.client.HTTPConnection | None = None, body: bytes | None = None,
        **headers: str) -> tuple[int, http.client.HTTPMessage, bytes]:
    conn = conn or http.client.HTTPConnection("127.0.0.1", 8080, timeout=10)
    conn.request(method, path, body=body, headers={name.replace("_", "-"): value for name, value in headers.items()})
    answer = conn.getresponse()
    return answer.status, answer.headers, answer.read()


def address(content: bytes, *, name: str = "a.pdf", media_type: str = "application/pdf", seconds: int = 3600,
            key: str = KEY) -> str:
    return signed_path(key, sha(content), name=name, media_type=media_type, expires=int(time.time()) + seconds)


def status(path: str, method: str = "GET", **options) -> int:
    return ask(path, method, **options)[0]


# ---------------------------------------------------------------- the checks

def check_the_way_to_the_disk() -> None:
    step("a file comes to the disk and into the backup, readable for nginx and ssc-backup only")
    send("page", [SLIDES, PAGE, DRAWING, PHOTO, VIEW], [
        attach(KOREAN, SLIDES, "application/pdf"), attach("page.html", PAGE, "text/html"),
        attach("drawing.svg", DRAWING, "application/xml"), attach("party.jpg", PHOTO, "image/jpeg", VIEW)])
    check("before the service ran", status(address(SLIDES)), 404)
    run_service("ssc-db-files.service")
    look_like(DISK, "2750 postgres:nginx")
    look_like(EXPORT / "files", "2750 postgres:ssc-backup")
    look_like(EXPORT / "files" / "removed", "640 postgres:ssc-backup")
    for content in (SLIDES, PAGE, DRAWING, PHOTO, VIEW):
        path = DISK / sha(content)[:2] / sha(content)
        look_like(path.parent, "2750 postgres:nginx")
        look_like(path, "600 postgres:nginx" if content == PHOTO else "640 postgres:nginx")
        for ending in ("cms", "cms.sha256"):
            look_like(EXPORT / "files" / f"{sha(content)}.{ending}", "640 postgres:ssc-backup")


def check_the_timer() -> None:
    step("the timer runs the service")
    timer = Path("/etc/systemd/system/ssc-db-files.timer.d/test.conf")
    before = timer.read_text()
    send("late", [LATE], [attach("late.txt", LATE, "text/plain")])
    timer.write_text("[Timer]\nOnCalendar=\nOnCalendar=*:*:0/2\n")
    shell("systemctl", "daemon-reload")
    try:
        deadline = time.monotonic() + 30
        while status(address(LATE)) != 200:
            check("the timer is late", time.monotonic() < deadline, True)
            time.sleep(0.2)
    finally:
        timer.write_text(before)
        shell("systemctl", "daemon-reload")


def check_the_addresses() -> None:                                                          # 42
    step("only a signed address opens a file, for its time, its name and its type")
    good = address(SLIDES, name=KOREAN)
    bare = good.split("?")[0]
    check("a signed address", (status(good), ask(good)[2]), (200, SLIDES))
    check("a HEAD", status(good, "HEAD"), 200)
    check("the type written with %2F", status(address(SLIDES, media_type="application%2Fpdf")), 200)
    for what, changed in {
            "no signature": bare, "an empty signature": f"{bare}?signature=&expires=",
            "another key": address(SLIDES, key="0" * 64), "another file": good.replace(sha(SLIDES), sha(PAGE)),
            "another name": good.replace("name=3", "name=4"),
            "another type": good.replace("application/pdf", "text/html"),
            "more time": good.replace("expires=", "expires=9"),
            "a name with a letter that must be %XX": signed_as_it_is(SLIDES, "it's.pdf")}.items():
        check(what, status(changed), 403)
    check("an old address", status(address(SLIDES, seconds=-1)), 410)
    check("a file that is not there", status(address(b"nothing")), 404)
    for other in ("/files/", "/files/x", f"/files/{sha(SLIDES)}/", f"/files/{sha(SLIDES)[:63]}", "/files/../files",
                  f"/files/{sha(SLIDES).upper()}", f"/srv/ssc/files/{sha(SLIDES)}"):
        check(other, status(other), 404)
    for method in ("PUT", "DELETE", "POST", "OPTIONS"):
        check(method, status(good, method), 405)
    check("the file after all this", ask(good)[2], SLIDES)


def check_a_lost_key() -> None:                                                             # 42
    step("without a key no address opens a file")
    key_map = verify.FILES_KEY_MAP
    before = key_map.read_text()
    key_map.write_text("# no key\n")
    shell("nginx", "-s", "reload")
    try:
        time.sleep(1)
        check("an address signed with nothing", status(address(SLIDES, key="")), 403)
        check("verify.py", "has no key" in shell(sys.executable, str(DEPLOY / "verify.py"), expect=1), True)
    finally:
        key_map.write_text(before)
        shell("nginx", "-s", "reload")
        time.sleep(1)
    check("with the key again", status(address(SLIDES)), 200)


def signed_as_it_is(content: bytes, name: str) -> str:
    """The right signature for a name that the site forgot to encode."""
    path, expires = f"/files/{sha(content)}", int(time.time()) + 3600
    digest = hashlib.md5(f"{KEY} {expires} {path} application/pdf {name} {KEY}".encode()).digest()
    signature = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return f"{path}?name={name}&type=application/pdf&expires={expires}&signature={signature}"


def check_what_a_browser_does() -> None:                                                    # 42
    step("a browser opens a PDF and a WebP, saves the rest, and keeps the Korean name")
    for name, content, media_type, shown_as in (
            (KOREAN, SLIDES, "application/pdf", ("inline", "application/pdf")),
            ("party.webp", VIEW, "image/webp", ("inline", "image/webp")),
            ("page.html", PAGE, "text/html", ("attachment", "application/octet-stream")),
            ("drawing.svg", DRAWING, "image/svg+xml", ("attachment", "application/octet-stream"))):
        _, headers, body = ask(address(content, name=name, media_type=media_type))
        parsed = email.message.Message()
        parsed["Content-Disposition"] = headers["Content-Disposition"]
        check(name, (parsed.get_content_disposition(), *headers.get_all("Content-Type")), shown_as)
        check("its name", (parsed.get_filename(), body), (name, content))
        check("its other headers", (headers["X-Content-Type-Options"], headers["Cache-Control"]),
              ("nosniff", "private, no-store"))
    code, headers, body = ask(address(SLIDES), Range="bytes=1-3")
    check("a part of a file", (code, body, headers.get_all("Content-Type")), (206, SLIDES[1:4], ["application/pdf"]))
    code, headers, body = ask(address(SLIDES), Range="bytes=0-1,3-4")
    check("two parts of a file", (code, body, headers.get_all("Content-Type")), (200, SLIDES, ["application/pdf"]))
    step("not even a signed address opens the original of a photo")
    check("the original", status(address(PHOTO, name="party.jpg", media_type="image/jpeg")), 403)


def ask_as_the_site(function: str, **arguments) -> tuple[int, http.client.HTTPMessage, bytes]:
    kid, secret = jwt_lib.primary_signing_key(jwt_lib.parse_jwks_text(verify.JWKS_FILE.read_text()))
    return ask(f"/rpc/{function}", "POST", body=json.dumps(arguments, ensure_ascii=False).encode(),
               Content_Type="application/json", Authorization=f"Bearer {token('ssc_web', secret, kid=kid)}",
               X_SSC_Site_Key=verify.load_site_key())


def check_a_long_line() -> None:
    step("an owner takes a line of 80,000 letters out of a record, and no file has it on the way")
    line = "가" * 80_000
    call("select ssc.ax_save_record('sessions', %s)", Jsonb(record("long", body=f"one\n{line}\ntwo")))
    given = {"p_token_hash": "\\x" + SESSION.hex(), "p_record": call("select id from ssc.records where source_id = 'long'"),
             "p_sha256": None, "p_reason": "asked for"}
    code, _, answer = ask_as_the_site("op_withdraw", p_line=line, **given)
    check("the answer", (code, json.loads(answer) if code == 200 else answer), (200, {"result": "withdrawn"}))
    check("what is left", call("select body from ssc.records where source_id = 'long'"), "one\ntwo")
    check("a file of nginx", "buffered to a temporary file" in Path("/var/log/nginx/error.log").read_text(), False)
    check("more than 256 KB", ask_as_the_site("op_withdraw", p_line="가" * 90_000, **given)[0], 413)
    check("more than 16 KB elsewhere", status("/healthz", body=b"x" * 17_000), 413)


def check_the_limits() -> None:                                                             # 43
    step("neither wrong nor right addresses use up the limit of the functions")
    ask_function = partial(ask_as_the_site, "web_session", p_token_hash="\\x" + "00" * 32)
    with ThreadPoolExecutor(28) as browser:
        photos = list(browser.map(lambda _: status(address(VIEW, media_type="image/webp")), range(112)))
    check("four pages with 28 photos at once", set(photos), {200})
    for what, path, wanted in (("wrong", address(SLIDES, key="0" * 64), {403}), ("right", address(SLIDES), {200, 429})):
        time.sleep(3)
        answers, stop = [], threading.Event()

        def flood():
            conn = http.client.HTTPConnection("127.0.0.1", 8080, timeout=10)
            while not stop.is_set():
                answers.append(status(path, conn=conn))

        threads = [threading.Thread(target=flood) for _ in range(4)]
        began = time.monotonic()
        for thread in threads:
            thread.start()
        functions = []
        for _ in range(40):
            functions.append(ask_function()[0])
            time.sleep(0.06)
        stop.set()
        for thread in threads:
            thread.join()
        rate = len(answers) / (time.monotonic() - began)
        check(f"{what} addresses", (set(answers), rate > 100), (wanted, True))
        check("the functions meanwhile", set(functions), {200})
        print(f"   {rate:.0f} {what} addresses a second, functions 40/40")
    logs = "".join(path.read_text() for path in Path("/var/log/nginx").glob("*.log"))
    check("the log has the files", f"/files/{sha(SLIDES)} 200" in logs, True)
    for private in ("signature=", "name=", KEY):
        check(f"{private} in the logs", [line for line in logs.splitlines() if private in line], [])


def check_the_backup(key: str, certificate: str, plain: Path) -> None:                      # 44
    step("ssc-backup takes the ciphertexts and changes nothing")
    with tempfile.TemporaryDirectory() as work:
        shell("ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", f"{work}/key")
        shell("install", "-m", "0644", f"{work}/key.pub", "/etc/ssh/authorized_keys/ssc-backup")

        def sftp(commands: str, expect: int = 0) -> str:
            return shell("sftp", "-i", f"{work}/key", "-o", "IdentitiesOnly=yes", "-o", "StrictHostKeyChecking=no",
                         "-o", "UserKnownHostsFile=/dev/null", "-b", "-", "ssc-backup@127.0.0.1",
                         input=commands, expect=expect)

        sftp(f"get -r /export/files {work}/got\n")
        for forbidden in (f"put {work}/key.pub /export/files/x\n", "rm /export/files/removed\n", "ls /srv/ssc/files\n"):
            sftp(forbidden, expect=1)
        got = Path(work, "got")
        ciphertexts = sorted(got.glob("*.cms"))
        shell("sha256sum", "-c", "--quiet", *(f"{path.name}.sha256" for path in ciphertexts), cwd=got)
        for path in ciphertexts:
            shell("openssl", "cms", "-decrypt", "-binary", "-inform", "DER", "-recip", certificate, "-inkey", key,
                  "-in", str(path), "-out", str(plain / path.stem))
            check(path.name, sha((plain / path.stem).read_bytes()), path.stem)
        check("the files of the backup", {sha(content) for content in (SLIDES, PAGE, DRAWING, PHOTO, VIEW)}
              <= {path.stem for path in ciphertexts}, True)


def dumps() -> set[Path]:
    return set(DUMPS.glob("ssc-db-*.dump"))


def check_a_backup_with_a_damaged_file() -> Path:                                           # 44
    step("a damaged file makes the backup fail, and the dump is there all the same")
    send("waiting", [WAITING], [attach("large.zip", WAITING, "application/zip")], parts_sent=1)
    path = DISK / sha(PAGE)[:2] / sha(PAGE)
    before = dumps()
    path.write_bytes(b"damaged")
    run_service("ssc-db-backup.service", expect=1)
    dump, = dumps() - before
    check("its ciphertext", (EXPORT / f"{dump.name}.cms").exists(), True)
    check("a dump without the 8 MB that wait for the rest of their file", dump.stat().st_size < 4_000_000, True)
    log = shell("journalctl", "-u", "ssc-db-backup.service", "-n", "30")
    check("the reason", f"{sha(PAGE)} is damaged" in log, True)
    check("verify.py", "the last run of ssc-db-backup.service failed" in shell(
        sys.executable, str(DEPLOY / "verify.py"), expect=1), True)
    path.write_bytes(PAGE)
    run_service("ssc-db-backup.service")
    seen = shell(sys.executable, str(DEPLOY / "verify.py"))
    for line in ("ok    nginx reads a file", "ok    nginx cannot read an original photo"):
        check(line, line in seen, True)
    return dump


def log_in() -> None:
    """A restoration ends every session."""
    call("select ssc.web_login('files@example.com', 'sub-files', %s, '7 days') is null", SESSION)


def withdraw(source_id: str, sha256: str | None = None) -> None:
    page = call("select id from ssc.records where source_id = %s", source_id)
    answer = call("select ssc.op_withdraw(%s, %s, %s, null, 'asked for') ->> 'result'", SESSION, page, sha256)
    check("a withdrawal", answer, "withdrawn")


def check_a_restoration(dump: Path, plain: Path) -> None:                                   # 45
    step("what was withdrawn after the dump stays away after a restoration")
    newer = b"it came after the dump"
    send("newer", [newer], [attach("newer.txt", newer, "text/plain")])
    withdraw("page", sha(VIEW))
    given = address(VIEW, media_type="image/webp")
    check("its address before the service ran", status(given), 200)
    run_service("ssc-db-files.service")
    check("the same address afterwards", status(given), 404)
    check("a file that is newer than the dump", status(address(newer)), 200)

    step("restore.sh stops when it cannot write down what was withdrawn last")
    restore_database = ("bash", str(DEPLOY / "restore.sh"), str(dump), "--replace")
    withdraw("late")
    removed = EXPORT / "files" / "removed"
    before = removed.read_text()
    removed.write_text("damaged\n")
    check("the reason", "--live-is-broken" in shell(*restore_database, expect=1), True)
    check("the live database", call("select count(*) from ssc.records where source_id = 'newer'"), 1)
    shell("systemctl", "is-active", "ssc-postgrest")
    check("the warning", "may come back" in shell(*restore_database, "--live-is-broken"), True)
    removed.write_text(before)

    step("a withdrawal a moment before restore.sh is not forgotten")
    log_in()
    withdraw("late")
    send("page", [], [])
    shell(*restore_database)
    check("the withdrawn record's file", status(address(LATE)), 404)
    check("a file that was dropped a moment before", status(address(PAGE)), 200)
    shutil.copy(removed, plain)
    (DISK / sha(SLIDES)[:2] / sha(SLIDES)).unlink()
    shell("chown", "-R", "postgres:", str(plain))
    said = shell("runuser", "-u", "postgres", "--", sys.executable, str(DEPLOY / "files.py"), "restore", str(plain),
                 env={**os.environ, "SSC_DB_FILES_KEEP_FREE_GB": "0"}, expect=1)
    check("the file that had not come when the dump was made", sha(WAITING) in said, True)
    check("the withdrawn files", [status(path) for path in (given, address(PHOTO), address(LATE))], [404] * 3)
    check("the missing file is back", ask(address(SLIDES))[2], SLIDES)
    check("a file that the dump does not know", status(address(newer)), 404)
    check("its ciphertext", (EXPORT / "files" / f"{sha(newer)}.cms").exists(), True)
    check("what nobody sends again", call("select ssc.ax_save_record('sessions', %s) ->> 'wanted'", Jsonb(record(
        "again", files=[attach("party.jpg", PHOTO, "image/jpeg", VIEW), attach("late.txt", LATE, "text/plain")]))), "[]")
    send("waiting", [WAITING], [attach("large.zip", WAITING, "application/zip")])
    run_service("ssc-db-backup.service")
    check("the file that was wanted again", status(address(WAITING)), 200)


def check_other_backups() -> None:                                                          # 47
    step("a backup of another database or into another folder leaves the files alone")
    old = call("select datname from pg_database where datname like 'ssc_old_%%' order by datname desc limit 1")
    with connect(old) as conn:
        conn.execute("delete from ssc.records")
    before = sorted(DISK.glob("??/*")), sorted((EXPORT / "files").iterdir())
    backup = ("runuser", "-u", "postgres", "--", "env", "SSC_DB_FILES_KEEP_FREE_GB=0")
    shell(*backup, f"SSC_DB_NAME={old}", "bash", str(DEPLOY / "backup.sh"))
    with tempfile.TemporaryDirectory() as other:
        shell("chown", "postgres:", other)
        shell(*backup, f"SSC_DB_BACKUP_EXPORT_DIR={other}", "bash", str(DEPLOY / "backup.sh"))
    check("the files", (sorted(DISK.glob("??/*")), sorted((EXPORT / "files").iterdir())), before)


def check_the_speed() -> None:                                                              # 46
    """The limits are 10 minutes for 3 GB of new files, and 3 minutes to compare 20 GB. A machine whose disk alone is too
    slow for the second one, as those of GitHub sometimes are, has to come close to its disk."""
    step("the files keep their time limits")
    size, count = 64 * 1024 * 1024, 4
    contents = [os.urandom(size) for _ in range(count)]
    send("large", contents, [attach(f"{n}.zip", content, "application/zip") for n, content in enumerate(contents)])
    began = time.monotonic()
    run_service("ssc-db-files.service")
    received = time.monotonic() - began
    stored = [DISK / sha(content)[:2] / sha(content) for content in contents]

    def forget() -> None:                           # the kernel must read them from the disk again
        for path in stored:
            with open(path, "rb") as file:
                os.posix_fadvise(file.fileno(), 0, 0, os.POSIX_FADV_DONTNEED)
    forget()
    began = time.monotonic()
    subprocess.run(["cat", *map(str, stored)], stdout=subprocess.DEVNULL, check=True)
    read = time.monotonic() - began
    forget()
    environment = {**os.environ, "SSC_DB_FILES_KEEP_FREE_GB": "0"}
    command = ("runuser", "-u", "postgres", "--", sys.executable, str(DEPLOY / "files.py"), "run")
    durations = []
    for arguments in ((), ("--compare",)):
        began = time.monotonic()
        shell(*command, *arguments, env=environment)
        durations.append(time.monotonic() - began)
    compared = durations[1] - durations[0]
    megabytes = size * count / 1e6
    print(f"   {megabytes:.0f} MB: received and encrypted in {received:.1f} s, compared in {compared:.1f} s, "
          f"only read in {read:.1f} s, a run with nothing to do {durations[0]:.2f} s")
    check("3 GB in 10 minutes", received / megabytes * 3000 < 600, True)
    check("20 GB in 3 minutes, or as fast as the disk", compared / megabytes * 20000 < 180 or compared < 1.5 * read, True)


def main() -> None:
    if subprocess.run(["systemd-detect-virt", "--container", "--quiet"]).returncode:
        raise SystemExit("this is no container")
    key, certificate = sys.argv[1:]
    for service in ("ssc-db-files", "ssc-db-backup"):       # the computer of a developer may have less than 20 GB free
        folder = Path(f"/etc/systemd/system/{service}.service.d")
        folder.mkdir(exist_ok=True)
        (folder / "test.conf").write_text("[Service]\nEnvironment=SSC_DB_FILES_KEEP_FREE_GB=0\n")
    shell("systemctl", "daemon-reload")
    call("select ssc._change_members(null, 'test', %s)::text", Jsonb([
        {"slack_user_id": "U0FILES01", "email": "files@example.com", "display_name": "Files", "role": "superadmin"}]))
    log_in()
    check("a source", call("select ssc.ax_open_source(%s) ->> 'result'", Jsonb(
        {"name": "sessions", "kind": "notion", "title": "Sessions"})), "ok")
    with tempfile.TemporaryDirectory() as folder:
        Path(folder).chmod(0o755)
        plain = Path(folder)
        check_the_way_to_the_disk()
        check_the_timer()
        check_the_addresses()
        check_a_lost_key()
        check_what_a_browser_does()
        check_a_long_line()
        check_the_limits()
        check_the_backup(key, certificate, plain)
        dump = check_a_backup_with_a_damaged_file()
        check_a_restoration(dump, plain)
        check_other_backups()
        check_the_speed()


if __name__ == "__main__":
    main()
