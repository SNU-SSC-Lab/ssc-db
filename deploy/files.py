"""The files of the records (SPEC-0004), of the papers and the pages of the site (SPEC-0007) on the disk of the DB
machine. /srv/ssc/files has each file under the hash of its content, and /var/backups/ssc-db/export/files has its
ciphertext for the backup.

    files.py run              every minute (ssc-db-files.timer)
    files.py run --compare    before the daily dump (backup.sh)
    files.py run --only-withdrawn    before another database takes the place of the live one (restore.sh)
    files.py restore FOLDER   after restore.sh, with the decrypted files of a backup

Run it as postgres. It finds out from the database and the disk what is left to do, so after a run that was killed the
next one does the rest. It ends with 1 if it named a problem, and with another code if it did not come to its end.
"""
import argparse
import fcntl
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import traceback
from collections.abc import Iterable, Iterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

import psycopg

DATABASE_URL = os.environ.get("DATABASE_URL", "postgresql:///ssc?host=/run/postgresql")
FILES = Path(os.environ.get("SSC_DB_FILES_DIR", "/srv/ssc/files"))
EXPORT = Path(os.environ.get("SSC_DB_BACKUP_EXPORT_DIR", "/var/backups/ssc-db/export")) / "files"
CERTIFICATE = Path(os.environ.get("SSC_DB_BACKUP_RECIPIENT_CERT", "/etc/ssc-db/backup-recipient.crt"))
KEEP_FREE_GB = float(os.environ.get("SSC_DB_FILES_KEEP_FREE_GB", "20"))
KEEP_UNKNOWN = timedelta(days=30)                   # as long as the backups keep what left
CHUNK = 1024 * 1024

# The files of the records and their views, and those of the papers and the pictures of the site.
USED = """
    select sha256 from ssc.record_files where sha256 is not null
    union
    select f.view_sha256 from ssc.record_files join ssc.files f using (sha256) where f.view_sha256 is not null
    union
    select ssc._paper_files_used()
    union -- an image that a record brought keeps its view, also when only a paper still uses it: ssc.files refers to it
    select f.view_sha256 from ssc.files f where f.view_sha256 is not null and f.sha256 in (select ssc._paper_files_used())
"""
# Whether the site may open a file f, as ssc._files_json says it. A file with a view is shown as its view, and an image
# without one is not shown. What a paper or a page of the site uses is shown as it is: ssc._content_problem looked at it.
MAY_OPEN = """
    (f.view_sha256 is null and not starts_with(f.media_type, 'image/')
     or f.sha256 in (select ssc._paper_files_used())
     or exists (select from ssc.files whole where whole.view_sha256 = f.sha256))
"""


def path_of(sha256: str) -> Path:
    return FILES / sha256[:2] / sha256


def ciphertext_of(sha256: str) -> Path:
    return EXPORT / f"{sha256}.cms"


def checksum_of(sha256: str) -> Path:
    return EXPORT / f"{sha256}.cms.sha256"


def has_ciphertext(sha256: str) -> bool:
    return ciphertext_of(sha256).exists() and checksum_of(sha256).exists()


def on_disk() -> set[str]:
    return {path.name for path in FILES.glob("??/*") if re.fullmatch("[0-9a-f]{64}", path.name)}


def complain(problem: str) -> int:
    """Says a problem and counts it. Every step returns how many it found."""
    print(f"files: {problem}", file=sys.stderr, flush=True)
    return 1


def has_room_for(size: int) -> bool:
    """The database is on the same disk, and it stops when the disk is full."""
    return shutil.disk_usage(FILES).free - size >= KEEP_FREE_GB * 1000**3


# ---------------------------------------------------------------- one file

class WrongContent(Exception):
    pass


def write(path: Path, chunks: Iterable[bytes], *, mode: int = 0o640, sha256: str | None = None) -> str:
    """Writes a file and returns its hash. Under its name it is there as a whole or not at all, also after a power
    failure, and not with another hash than the given one."""
    temporary = path.with_name(f".{path.name}.tmp")
    written = hashlib.sha256()
    try:
        with open(temporary, "xb", opener=lambda name, flags: os.open(name, flags, mode)) as out:
            for chunk in chunks:
                out.write(chunk)
                written.update(chunk)
            out.flush()
            os.fsync(out.fileno())
        if sha256 not in (None, written.hexdigest()):
            raise WrongContent
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    sync(path.parent)
    return written.hexdigest()


def sync(folder: Path) -> None:
    """Makes the names in a folder outlast a power failure."""
    descriptor = os.open(folder, os.O_RDONLY)
    os.fsync(descriptor)
    os.close(descriptor)


def put_on_disk(sha256: str, chunks: Iterable[bytes], *, may_open: bool) -> None:
    path = path_of(sha256)
    if not path.parent.exists():
        path.parent.mkdir()
        sync(FILES)
    write(path, chunks, mode=mode_of(may_open), sha256=sha256)


def mode_of(may_open: bool) -> int:
    """The group of the folder is nginx. The original of a photo may tell where it was taken, so nginx cannot read it,
    whatever address somebody signs."""
    return 0o640 if may_open else 0o600


def chunks_of(path: Path) -> Iterator[bytes]:
    with open(path, "rb") as file:
        while chunk := file.read(CHUNK):
            yield chunk


def is_whole(sha256: str) -> bool:
    """Whether the file on the disk is what its name says. It reads all of it."""
    with open(path_of(sha256), "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest() == sha256


def delete(paths: Iterable[Path]) -> None:
    """Deletes the files that are there, for good before it returns."""
    for path in paths:
        if path.exists():
            path.unlink()
            sync(path.parent)


def today() -> date:
    return datetime.now(timezone.utc).date()


# ---------------------------------------------------------------- the list of what left

class Leave(NamedTuple):
    date: str                                       # in UTC
    why: str


class Removed(dict[str, Leave]):
    """export/files/removed: the hash of each file that left, the day and why. The machine that keeps the backups
    deletes a file 30 days after its line appeared. The list also tells a database from an older dump what happened
    since."""

    PATH = EXPORT / "removed"
    # 'unknown': the database that was restored did not have it, so its ciphertext stays for a while. 'unused': no
    # record has it any more. 'withdrawn': it never comes back. A later word counts more than an earlier one.
    REASONS = ("unknown", "unused", "withdrawn")
    LINE = re.compile(rf"([0-9a-f]{{64}}) (\d{{4}}-\d\d-\d\d) ({'|'.join(REASONS)})")

    @classmethod
    def read(cls, path: Path = PATH) -> "Removed":
        lines = [cls.LINE.fullmatch(line) for line in path.read_text(encoding="ascii", errors="replace").splitlines()]
        if None in lines:
            raise ValueError(f"{path} has a line that is no removed file")
        return cls({line[1]: Leave(line[2], line[3]) for line in lines})

    def save(self) -> None:
        write(self.PATH, [f"{sha256} {leave.date} {leave.why}\n".encode() for sha256, leave in sorted(self.items())])

    def add(self, given: dict[str, Leave]) -> None:
        weight = self.REASONS.index
        new = {sha256: leave for sha256, leave in given.items()
               if sha256 not in self or weight(leave.why) > weight(self[sha256].why)}
        if new:
            self.update(new)
            self.save()

    def forget(self, used: set[str]) -> None:
        if used := used & self.keys():
            for sha256 in used:
                del self[sha256]
            self.save()

    def having(self, reason: str) -> list[str]:
        return [sha256 for sha256, leave in self.items() if leave.why == reason]


# ---------------------------------------------------------------- the steps

def tidy() -> None:
    """What a killed run was writing is of no use. Only the run that holds the lock writes."""
    delete([*FILES.glob("??/.*.tmp"), *EXPORT.glob(".*.tmp")])
    if not Removed.PATH.exists():
        Removed().save()


def withdraw_again(conn: psycopg.Connection) -> None:
    """A database that was restored from an older dump does not know what was withdrawn since."""
    forgotten = [sha256 for sha256, in conn.execute(
        "select given from unnest(%s::text[]) given "
        " where not exists (select from ssc.files where sha256 = given and withdrawn_at is not null)",
        (Removed.read().having("withdrawn"),))]
    if forgotten:
        with conn.transaction():
            conn.execute("select ssc._lock_records()")
            conn.execute("select ssc._withdraw_files(%s)", (forgotten,))


def receive(conn: psycopg.Connection) -> int:
    """Puts on the disk what has arrived in parts."""
    arrived = conn.execute(f"""
        select f.sha256, f.bytes, {MAY_OPEN} from ssc.files f
         where f.stored_at is null and f.withdrawn_at is null and f.sha256 in ({USED})
           and f.bytes <= (select coalesce(sum(octet_length(content)), 0) from ssc.file_parts where sha256 = f.sha256)
         order by f.sha256""").fetchall()
    problems = without_ciphertext = 0
    for number, (sha256, size, may_open) in enumerate(arrived):
        if not has_room_for(without_ciphertext + 2 * size):
            waiting = len(arrived) - number
            return problems + complain(f"{waiting} file(s) wait in the database: {KEEP_FREE_GB:g} GB stay free")
        try:
            put_on_disk(sha256, parts_of(conn, sha256), may_open=may_open)
        except WrongContent:
            conn.execute("delete from ssc.file_parts where sha256 = %s", (sha256,))
            problems += complain(f"{sha256} came with another content and is wanted again")
            continue
        keep_as_stored(conn, sha256)
        without_ciphertext += size
    return problems


def parts_of(conn: psycopg.Connection, sha256: str) -> Iterator[bytes]:
    """One part after the other, because a file may be larger than the memory."""
    with conn.transaction(), conn.cursor(name="parts", binary=True) as cursor:
        cursor.itersize = 1
        for content, in cursor.execute("select content from ssc.file_parts where sha256 = %s order by part", (sha256,)):
            yield content


def keep_as_stored(conn: psycopg.Connection, sha256: str) -> None:
    """If an owner withdrew the file meanwhile, remove() takes it away again."""
    with conn.transaction():
        conn.execute("update ssc.files set stored_at = coalesce(stored_at, now()) where sha256 = %s", (sha256,))
        conn.execute("delete from ssc.file_parts where sha256 = %s", (sha256,))


def remove(conn: psycopg.Connection, *, unused_too: bool = True) -> None:
    """Takes away what was withdrawn and what no record uses. First the database says that a file is not on the disk, so
    a record that begins to use it meanwhile wants it again. The row of an unused file goes last, so that a killed run
    is not forgotten, and the row of a withdrawn one stays for good."""
    with conn.transaction():
        conn.execute("select ssc._lock_records()")
        leaving = dict(conn.execute(f"""
            with leaving as (
              select sha256, case when withdrawn_at is not null then 'withdrawn' else 'unused' end as why
                from ssc.files where withdrawn_at is not null or %s and sha256 not in ({USED})
            ), told as (
              update ssc.files f set stored_at = null from leaving l where l.sha256 = f.sha256 and stored_at is not null
            )
            select sha256, why from leaving""", (unused_too,)))
    take_away(leaving)
    if unused := [sha256 for sha256, why in leaving.items() if why == "unused"]:
        with conn.transaction():
            conn.execute("select ssc._lock_records()")
            conn.execute(f"delete from ssc.files where sha256 = any(%s) and sha256 not in ({USED})", (unused,))


def take_away(why_by_hash: dict[str, str]) -> None:
    Removed.read().add({sha256: Leave(str(today()), why) for sha256, why in why_by_hash.items()})
    for sha256, why in why_by_hash.items():
        delete([path_of(sha256)] if why == "unknown" else [path_of(sha256), checksum_of(sha256), ciphertext_of(sha256)])


def settle_what_left(conn: psycopg.Connection) -> None:
    """The backups must keep what a record uses, also while the disk does not have it. What the database still does not
    know after 30 days goes for good."""
    left = Removed.read()
    left.forget({sha256 for sha256, in conn.execute(
        f"select sha256 from ssc.files where withdrawn_at is null and sha256 in ({USED})")})
    for sha256 in left.having("unknown"):
        if date.fromisoformat(left[sha256].date) < today() - KEEP_UNKNOWN:
            delete([checksum_of(sha256), ciphertext_of(sha256)])


def set_rights(conn: psycopg.Connection) -> None:
    """A record may call a file an image after it came, and its view may come later."""
    may_open = dict(conn.execute(f"select f.sha256, {MAY_OPEN} from ssc.files f where f.stored_at is not null"))
    for sha256 in may_open.keys() & on_disk():
        mode = mode_of(may_open[sha256])
        if stat.S_IMODE(path_of(sha256).stat().st_mode) != mode:
            path_of(sha256).chmod(mode)


def encrypt(conn: psycopg.Connection) -> int:
    """Makes the ciphertext of each file that has none. Its checksum comes last and says that it is whole."""
    known = {sha256 for sha256, in conn.execute("select sha256 from ssc.files where stored_at is not null")}
    waiting = [sha256 for sha256 in sorted(known & on_disk()) if not has_ciphertext(sha256)]
    if waiting and not CERTIFICATE.exists():
        print(f"files: no certificate at {CERTIFICATE}, so {len(waiting)} file(s) are not in the backup")
        return 0
    problems = 0
    for sha256 in waiting:
        if not has_room_for(path_of(sha256).stat().st_size):
            return problems + complain(f"not every file is in the backup: {KEEP_FREE_GB:g} GB stay free")
        if not is_whole(sha256):
            problems += complain(f"{sha256} is damaged and does not go into the backup")
            continue
        try:
            digest = write(ciphertext_of(sha256), ciphertext_chunks(path_of(sha256)))
        except subprocess.CalledProcessError:
            return problems + complain(f"openssl cannot encrypt {sha256} with the certificate {CERTIFICATE}")
        write(checksum_of(sha256), [f"{digest}  {sha256}.cms\n".encode()])
    return problems


def ciphertext_chunks(path: Path) -> Iterator[bytes]:
    """Encrypts as backup.sh does. Without -stream openssl holds twice the file in memory, and with it an empty file
    fails."""
    stream = ["-stream"] if path.stat().st_size else []
    command = ["openssl", "cms", "-encrypt", "-binary", *stream, "-aes-256-gcm", "-outform", "DER",
               "-in", str(path), str(CERTIFICATE)]
    with subprocess.Popen(command, stdout=subprocess.PIPE) as openssl:
        while chunk := openssl.stdout.read(CHUNK):
            yield chunk
    if openssl.returncode:
        raise subprocess.CalledProcessError(openssl.returncode, command)


def compare(conn: psycopg.Connection) -> int:
    """Reads every file again. It changes nothing: a person decides whether the disk or the database is wrong."""
    stored = dict(conn.execute("select sha256, stored_at is not null from ssc.files"))
    found = on_disk()
    problems = 0
    for sha256 in sorted(sha256 for sha256, is_stored in stored.items() if is_stored and sha256 not in found):
        problems += complain(f"{sha256} is not on the disk")
    for sha256 in sorted(found - stored.keys()):
        problems += complain(f"{sha256} is on the disk, but the database does not know it")
    for sha256 in sorted(found & stored.keys()):
        if not is_whole(sha256):
            problems += complain(f"{sha256} is damaged")
    return problems


# ---------------------------------------------------------------- after a restoration

def put_back(conn: psycopg.Connection, folder: Path) -> int:
    """Takes from the folder what the database uses and the disk has not, or has damaged. What nobody has is wanted
    again, so ax-server sends it if its page still has it."""
    problems = 0
    for sha256, size, may_open in conn.execute(f"""
            select f.sha256, f.bytes, {MAY_OPEN} from ssc.files f
             where f.withdrawn_at is null and f.sha256 in ({USED}) order by f.sha256""").fetchall():
        given, problem = folder / sha256, None
        if not (path_of(sha256).exists() and is_whole(sha256)):
            if not given.is_file():
                problem = f"is neither on the disk nor in {folder}"
            elif not has_room_for(2 * size):
                problem = f"finds no room: {KEEP_FREE_GB:g} GB stay free"
            else:
                try:
                    put_on_disk(sha256, chunks_of(given), may_open=may_open)
                except WrongContent:
                    problem = f"has another content in {folder}"
        if problem:
            conn.execute("update ssc.files set stored_at = null where sha256 = %s", (sha256,))
            hint = f", and its ciphertext is in {EXPORT}" if has_ciphertext(sha256) else ""
            problems += complain(f"{sha256} {problem}. It is wanted again{hint}")
        else:
            keep_as_stored(conn, sha256)
    return problems


def take_away_strangers(conn: psycopg.Connection) -> None:
    """Files that came after the dump. ax-server sends them again with their pages. If the wrong dump was restored, they
    come back out of their ciphertexts, so a file without one stays."""
    known = {sha256 for sha256, in conn.execute("select sha256 from ssc.files")}
    exported = {path.name.removesuffix(".cms") for path in EXPORT.glob("*.cms")}
    strangers = {sha256 for sha256 in (on_disk() | exported) - known if has_ciphertext(sha256)}
    if leaving := len(strangers & on_disk()):
        print(f"files: {leaving} file(s) that the database does not know leave the disk. "
              f"Their ciphertexts stay in {EXPORT} for {KEEP_UNKNOWN.days} days")
    # A line from before a file came back does not count, so that its 30 days begin now.
    removed = Removed.read()
    removed.forget({sha256 for sha256 in strangers & on_disk() if sha256 in removed and removed[sha256].why != "withdrawn"})
    take_away(dict.fromkeys(strangers, "unknown"))


# ---------------------------------------------------------------- the commands

def run(conn: psycopg.Connection, *, with_comparison: bool = False, only_withdrawn: bool = False) -> int:
    tidy()
    withdraw_again(conn)
    # Receiving may take minutes or fail, and nothing that leaves waits for it. Before another database takes the place
    # of the live one, unused files stay, because that one may use them.
    remove(conn, unused_too=not only_withdrawn)
    if only_withdrawn:
        return 0
    problems = receive(conn)
    remove(conn)
    settle_what_left(conn)
    set_rights(conn)
    problems += encrypt(conn)
    if with_comparison:
        problems += compare(conn)
    return problems


def restore(conn: psycopg.Connection, folder: Path) -> int:
    if not (folder / "removed").is_file():
        return complain(f"{folder} has no file 'removed'. Without it withdrawn files would come back. "
                        "It lies beside the ciphertexts of the backup")
    since = Removed.read(folder / "removed")
    tidy()
    Removed.read().add(since)
    withdraw_again(conn)
    take_away_strangers(conn)
    problems = put_back(conn, folder)
    return problems + run(conn, with_comparison=True)


def main() -> int:
    parser = argparse.ArgumentParser(prog="files.py")
    commands = parser.add_subparsers(dest="command", required=True)
    how = commands.add_parser("run").add_mutually_exclusive_group()
    how.add_argument("--compare", action="store_true", help="read every file again")
    how.add_argument("--only-withdrawn", action="store_true", help="do nothing but take away what was withdrawn")
    commands.add_parser("restore").add_argument("folder", type=Path)
    arguments = parser.parse_args()
    if os.geteuid() == 0:
        parser.error("run it as postgres, or postgres cannot read what it writes")
    # The folders pass on their group. The files under them are for this group too, whatever the umask of the service.
    os.umask(0o027)
    try:
        # One run at a time. The next one waits here, and the lock ends with the process.
        lock = os.open(FILES, os.O_RDONLY)
        fcntl.flock(lock, fcntl.LOCK_EX)
        with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
            problems = (restore(conn, arguments.folder) if arguments.command == "restore"
                        else run(conn, with_comparison=arguments.compare, only_withdrawn=arguments.only_withdrawn))
    except Exception:
        traceback.print_exc()
        return 2
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
