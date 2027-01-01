"""The files of the records on the disk of the DB machine: deploy/files.py (SPEC-0004).

The numbers beside the tests are acceptance rows of SPEC-0004. Each run is a process of its own, as on the machine, with
the umask of the backup service. The content of a made-up file is its seed, so sha(seed) is its hash.
"""
import hashlib
import os
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from papers import VISITOR, PapersTest, hash_of, pdf as pdf_of, webp
from records import MEMBER, OWNER, RecordsTest, pdf, photo, record, sha
from stack import digest, wait_for_lock

try:
    import fcntl
except ImportError:
    raise unittest.SkipTest("the DB machine runs Linux, and so does deploy/files.py") from None

SCRIPT = Path(__file__).resolve().parent.parent / "deploy" / "files.py"
TABLES = ("sources", "records", "files", "record_files", "file_parts")


def kill_before(step: int) -> None:
    """Kills this process before its step number so and so: a change on the disk, a program that it starts, or a
    statement in the database."""
    left = [step]

    def count():
        left[0] -= 1
        if left[0] < 0:
            os.kill(os.getpid(), signal.SIGKILL)

    def watch(event, arguments):
        if event in ("os.rename", "os.remove", "os.mkdir", "os.chmod", "subprocess.Popen") or (
                event == "open" and arguments[2] & (os.O_WRONLY | os.O_RDWR)):
            count()

    def counted(method):
        def call(*arguments, **named):
            count()
            return method(*arguments, **named)
        return call

    psycopg.Connection.execute = counted(psycopg.Connection.execute)
    psycopg.Transaction.__exit__ = counted(psycopg.Transaction.__exit__)
    sys.addaudithook(watch)


def file(seed: str, **changed) -> dict:
    return pdf(seed, **{"bytes": len(seed.encode()), **changed})


def picture(seed: str, view: str = "small", **changed) -> dict:
    return photo(seed, view, **{"bytes": len(seed.encode()), **changed})


class FilesTest(RecordsTest):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        keys = cls.enterClassContext(tempfile.TemporaryDirectory())
        cls.certificate, cls.key = f"{keys}/backup.crt", f"{keys}/backup.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=test", "-keyout",
                        cls.key, "-out", cls.certificate], check=True, capture_output=True)

    def setUp(self):
        super().setUp()
        self.machine = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.files, self.export = self.machine / "files", self.machine / "export" / "files"
        self.empty_disk()
        self.began = self.today()
        self.environment = {
            **os.environ, "DATABASE_URL": self.stack.owner_url, "SSC_DB_FILES_DIR": str(self.files),
            "SSC_DB_BACKUP_EXPORT_DIR": str(self.export.parent), "SSC_DB_BACKUP_RECIPIENT_CERT": self.certificate,
            "SSC_DB_FILES_KEEP_FREE_GB": "0"}
        self.open()

    def empty_disk(self) -> None:
        """The two folders as install.sh makes them."""
        for folder in (self.files, self.export):
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir(parents=True)
            folder.chmod(0o2750)

    # ---------------------------------------------------------------- what runs

    def start(self, *arguments: str, **environment: str) -> subprocess.Popen:
        return subprocess.Popen([sys.executable, str(SCRIPT), *arguments], env={**self.environment, **environment},
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, umask=0o077)

    def run_copy(self, *arguments: str, killed_before: int | None = None) -> int:
        """Runs files.py in a copy of this process, which starts faster than a new one. Returns its exit code, or the
        negative number of the signal that killed it."""
        child = os.fork()
        if child == 0:
            code = 99
            try:
                os.environ.update(self.environment)
                os.umask(0o077)
                os.dup2(os.open(os.devnull, os.O_WRONLY), 2)
                sys.argv = [str(SCRIPT), *arguments]
                if killed_before is not None:
                    kill_before(killed_before)
                runpy.run_path(str(SCRIPT), run_name="__main__")
            except SystemExit as end:
                code = end.code
            finally:
                os._exit(code)
        return os.waitstatus_to_exitcode(os.waitpid(child, 0)[1])

    def run_files(self, *arguments: str, expect: int = 0, **environment: str) -> str:
        """Returns what files.py said about its problems."""
        process = self.start(*(arguments or ("run",)), **environment)
        _, said = process.communicate(timeout=120)
        self.assertEqual(process.returncode, expect, said)
        return said

    def send(self, given: dict, *, parts: int = 1, wrong: str | None = None, source: str = "sessions") -> int:
        """Saves a record and sends the files that it wants, as ax-server does. Part 2 of the file wrong is changed."""
        contents = {sha(seed): seed.encode() for seed in self.seeds(given)}
        for sha256 in self.save(source, given)["wanted"]:
            content = contents[sha256]
            size = -(-len(content) // parts)
            for number in range(1, parts + 1):
                part = content[size * (number - 1):size * number]
                if number == 2 and sha256 == sha(wrong or ""):
                    part = b"?" * len(part)
                self.assertEqual(self.call("ax_save_file_part", p_sha256=sha256, p_part=number, p_parts=parts,
                                           p_content="\\x" + part.hex())["result"], "ok")
        return self.id_of(given["source_id"])

    @staticmethod
    def seeds(given: dict) -> list[str]:
        names = [attached["name"].rsplit(".", 1)[0] for attached in given["files"] if attached["sha256"]]
        return [*names, "small", "tiny"]

    # ---------------------------------------------------------------- what is there

    def on_disk(self) -> dict[str, str]:
        """The rights of each file of the disk, by its content."""
        found = {}
        for path in sorted(self.files.rglob("*")):
            if path.is_file():
                content = path.read_text()
                self.assertEqual(path.relative_to(self.files).as_posix(), f"{sha(content)[:2]}/{sha(content)}")
                found[content] = f"{path.stat().st_mode & 0o7777:o}"
            else:
                self.assertEqual(f"{path.stat().st_mode & 0o7777:o}", "2750")
        return found

    def exported(self) -> set[str]:
        """The content of each ciphertext, as whoever holds the private key reads it."""
        found = set()
        names = {path.name for path in self.export.iterdir()} - {"removed"}
        for name in {name.removesuffix(".sha256") for name in names}:
            ciphertext = self.export / name
            self.assertEqual((self.export / f"{name}.sha256").read_text(),
                             f"{hashlib.sha256(ciphertext.read_bytes()).hexdigest()}  {name}\n")
            content = subprocess.run(
                ["openssl", "cms", "-decrypt", "-binary", "-inform", "DER", "-recip", self.certificate, "-inkey",
                 self.key, "-in", str(ciphertext)], check=True, capture_output=True).stdout.decode()
            self.assertEqual(name, f"{sha(content)}.cms")
            self.assertNotIn(content or "nothing", ciphertext.read_bytes().decode("latin-1"))
            found.add(content)
        for path in self.export.iterdir():
            self.assertEqual(f"{path.stat().st_mode & 0o7777:o}", "640", path.name)
        return found

    def removed(self) -> dict[str, str]:
        """Why each file left, by its hash. All of them left since the test began."""
        lines = [line.split(" ") for line in (self.export / "removed").read_text().splitlines()]
        self.assertLessEqual({date for _, date, _ in lines}, {self.began, self.today()})
        return {sha256: why for sha256, _, why in lines}

    def today(self) -> str:
        return str(self.one("select (now() at time zone 'UTC')::date"))

    def known(self) -> dict[str, tuple[bool, bool]]:
        """Of each file that the database knows, whether it is on the disk and whether it was withdrawn."""
        return {sha256: (stored, withdrawn) for sha256, stored, withdrawn in self.owner.execute(
            "select sha256, stored_at is not null, withdrawn_at is not null from ssc.files")}

    def path(self, seed: str) -> Path:
        return self.files / sha(seed)[:2] / sha(seed)

    def parts(self) -> int:
        return self.one("select count(*) from ssc.file_parts")

    def as_restored(self, *given: dict) -> None:
        """Makes the database what an older dump had: these records, whose files are all on the disk."""
        self.owner.execute("truncate ssc.records, ssc.files, ssc.withdrawals restart identity cascade")
        for one in given:
            self.save("sessions", one)
        self.owner.execute("update ssc.files set stored_at = '2026-11-22'")

    # ---------------------------------------------------------------- a run that is killed

    def assert_the_same_wherever_it_is_killed(self, *arguments: str, expect: int) -> None:
        """Runs from the present state once to its end, and once for each step before which it can be killed. A second
        run always ends where the first one would have."""
        before = Path(self.enterContext(tempfile.TemporaryDirectory())) / "machine"
        shutil.copytree(self.machine, before)
        for table in TABLES:
            self.owner.execute(f"create temporary table old_{table} as table ssc.{table}")
        lost = self.lost()
        self.assertEqual(self.run_copy(*arguments), expect)
        ended = self.everything()
        for step in range(1000):
            shutil.rmtree(self.files), shutil.rmtree(self.export)
            shutil.copytree(before, self.machine, dirs_exist_ok=True)
            self.owner.execute("truncate ssc.sources, ssc.files cascade")
            for table in TABLES:
                self.owner.execute(f"insert into ssc.{table} ({self.columns(table)}) overriding system value "
                                   f"select {self.columns(table)} from old_{table}")
            with self.subTest(killed_before_step=step):
                killed = self.run_copy(*arguments, killed_before=step)
                if killed == expect:
                    break
                self.assertEqual(killed, -signal.SIGKILL)
                self.assert_no_file_is_half_done()
                self.assertLessEqual(self.lost(), lost)
                self.assertIn(self.run_copy(*arguments), (0, expect))
                self.assertEqual(self.everything(), ended)
        self.assertGreater(step, 30, "the steps are not counted")

    def columns(self, table: str) -> str:
        return self.one("select string_agg(attname, ', ') from pg_attribute "
                        "where attrelid = %s::regclass and attnum > 0 and attgenerated = ''", f"ssc.{table}")

    def everything(self) -> tuple:
        return self.on_disk(), self.exported(), self.removed(), self.known(), self.parts()

    def lost(self) -> set[str]:
        """What the database takes for stored although the disk does not have it."""
        return {sha256 for sha256, (stored, _) in self.known().items()
                if stored and not (self.files / sha256[:2] / sha256).exists()}

    def assert_no_file_is_half_done(self) -> None:
        for path in self.files.glob("??/" + "?" * 64):
            self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), path.name)
        for path in self.export.glob("*.cms.sha256"):
            ciphertext = self.export / path.name.removesuffix(".sha256")
            if ciphertext.exists():
                self.assertEqual(path.read_text().split()[0], hashlib.sha256(ciphertext.read_bytes()).hexdigest())


class RunTest(FilesTest):
    def test_a_file_comes_to_the_disk_and_into_the_backup(self):                               # 28
        long = "0123456789a"
        page = self.send(record("s", files=[file(long)]), parts=11)
        self.send(record("t", files=[file("notes")]))
        self.save("sessions", record("u", files=[file("half of it")]))
        self.call("ax_save_file_part", p_sha256=sha("half of it"), p_part=1, p_parts=2, p_content="\\x00")
        self.assertFalse(self.look(MEMBER, page)["files"][0]["can_open"])
        self.run_files()
        self.assertEqual(self.on_disk(), {long: "640", "notes": "640"})
        self.assertEqual(self.exported(), {long, "notes"})
        self.assertEqual(self.removed(), {})
        self.assertTrue(self.look(MEMBER, page)["files"][0]["can_open"])
        self.assertEqual(self.parts(), 1, "only the unfinished file waits")
        before = {path: path.stat().st_mtime_ns for path in self.machine.rglob("*")}
        self.run_files("run", "--compare")
        self.assertEqual(before, {path: path.stat().st_mtime_ns for path in self.machine.rglob("*")})

    def test_an_empty_file_comes_without_a_part(self):                                         # 28
        self.save("sessions", record("s", files=[file("", name="empty.txt")]))
        self.run_files()
        self.assertEqual((self.on_disk(), self.exported()), ({"": "640"}, {""}))

    def test_a_changed_part_never_reaches_the_disk(self):                                      # 29
        given = record("s", files=[file("slides"), file("notes")])
        self.send(given, parts=2, wrong="slides")
        self.assertIn(sha("slides"), self.run_files(expect=1))
        self.assertEqual((self.on_disk(), self.exported(), self.parts()), ({"notes": "640"}, {"notes"}, 0))
        self.assertEqual(self.save("sessions", given)["wanted"], [sha("slides")])
        self.send(given, parts=2)
        self.run_files()
        self.assertEqual(self.on_disk(), {"notes": "640", "slides": "640"})

    def test_the_original_of_a_photo_is_closed_to_nginx(self):                                 # 30
        page = self.send(record("s", files=[
            picture("party"), file("alone", media_type="image/jpeg"), file("page", media_type="text/html"),
            file("clip", media_type="video/mp4", view={"sha256": sha("tiny"), "bytes": 4}), file("later")]))
        self.run_files()
        rights = {"party": "600", "small": "640", "alone": "600", "clip": "600", "tiny": "640", "page": "640"}
        self.assertEqual(self.on_disk(), {**rights, "later": "640"})
        self.assertEqual(self.exported(), {*rights, "later"})
        # A record may call a file an image later, and a view may come later.
        self.send(record("t", files=[file("later", media_type="image/heic"), picture("alone")]))
        self.run_files()
        self.assertEqual(self.on_disk(), {**rights, "later": "600"})
        for name in (shown for shown in self.look(MEMBER, page)["files"] if shown["can_open"]):
            path = self.files / name["sha256"][:2] / name["sha256"]
            self.assertEqual(f"{path.stat().st_mode & 0o777:o}", "640", name)

    def test_what_an_owner_withdrew_leaves(self):                                              # 31
        given = record("s", files=[picture("party"), file("slides")])
        page = self.send(given)
        self.run_files()
        self.assertEqual(self.withdraw(page, sha256=sha("small"))["result"], "withdrawn")
        self.run_files()
        self.assertEqual((self.on_disk(), self.exported()), ({"slides": "640"}, {"slides"}))
        self.assertEqual(self.removed(), {sha("party"): "withdrawn", sha("small"): "withdrawn"})
        self.assertEqual(self.known(), {
            sha("slides"): (True, False), sha("party"): (False, True), sha("small"): (False, True)})
        self.assertEqual(self.save("sessions", given)["wanted"], [])

    def test_a_withdrawn_record_takes_its_files_along(self):                                   # 31
        page = self.send(record("s", files=[picture("party"), file("slides")]))
        self.send(record("t", files=[file("slides")]))
        self.run_files()
        self.withdraw(page)
        self.run_files()
        self.assertEqual((set(self.on_disk()), self.exported()), ({"slides"}, {"slides"}))
        self.assertEqual(self.removed(), {sha("party"): "withdrawn", sha("small"): "withdrawn"})
        self.send(record("u", files=[picture("party")]))
        self.run_files()
        self.assertEqual(set(self.on_disk()), {"slides"}, "a copy of the page has the same photo")

    def test_before_a_restoration_only_withdrawn_files_leave(self):                            # 45
        """The dump that is about to come back may use what the live database does not."""
        page = self.send(record("s", files=[file("asked for"), file("dropped")]))
        self.run_files()
        self.send(record("t", files=[file("new")]))
        self.withdraw(page, sha256=sha("asked for"))
        self.save("sessions", record("s"))
        self.run_files("run", "--only-withdrawn")
        self.assertEqual((set(self.on_disk()), self.exported(), self.parts()), ({"dropped"}, {"dropped"}, 1))
        self.assertEqual(self.removed(), {sha("asked for"): "withdrawn"})

    def test_a_withdrawal_does_not_wait_for_new_files(self):                                   # 31
        page = self.send(record("s", files=[file("asked for"), file("slides")]))
        self.run_files()
        self.send(record("t", files=[file("large")]))
        self.withdraw(page, sha256=sha("asked for"))
        with psycopg.connect(self.stack.owner_url) as conn:
            conn.execute("select from ssc.files where sha256 = %s for update", (sha("large"),))
            process = self.start("run")
            wait_for_lock(self.owner)
            self.assertEqual(set(self.on_disk()), {"slides", "large"})
        self.assertEqual((process.communicate(timeout=60), process.returncode), (("", ""), 0))

    def test_an_error_while_receiving_keeps_nothing_withdrawn(self):                           # 33
        page = self.send(record("s", files=[file("asked for")]))
        self.run_files()
        self.send(record("t", files=[file("slides")]))
        self.withdraw(page, sha256=sha("asked for"))
        closed = self.files / sha("slides")[:2]
        closed.mkdir(mode=0o500)
        self.assertIn("PermissionError", self.run_files(expect=2))
        closed.chmod(0o2750)
        self.assertEqual((self.on_disk(), self.removed()), ({}, {sha("asked for"): "withdrawn"}))
        self.run_files()
        self.assertEqual(self.on_disk(), {"slides": "640"})

    def test_what_no_record_uses_leaves_and_may_come_back(self):                               # 32
        both = [picture("party"), picture("feast"), file("slides")]
        self.send(record("s", files=both))
        self.send(record("t", files=[file("slides")]))
        self.run_files()
        self.save("sessions", record("s", files=both[1:2]))
        self.run_files()
        self.assertEqual(set(self.on_disk()), {"feast", "small", "slides"}, "another record or image uses the rest")
        self.save("sessions", record("s"))
        self.run_files()
        self.assertEqual((self.on_disk(), self.exported()), ({"slides": "640"}, {"slides"}))
        self.assertEqual(self.removed(), {sha(seed): "unused" for seed in ("party", "feast", "small")})
        self.assertEqual(set(self.known()), {sha("slides")})
        only_the_hash = record("u", files=[file("feast", bytes=None, media_type=None)])
        self.assertEqual(self.save("sessions", only_the_hash)["result"], "bad_request", "ax-server must open again")
        self.send(record("s", files=both[:1]))
        self.run_files()
        self.assertEqual((set(self.on_disk()), self.exported()), ({"party", "small", "slides"},) * 2)
        self.assertEqual(self.removed(), {sha("feast"): "unused"}, "the backup must not delete what came back")

    def test_a_full_disk_takes_nothing_and_still_removes(self):                                # 33
        self.send(record("s", files=[file("slides")]))
        self.run_files()
        self.save("sessions", record("s"))
        self.send(record("t", files=[file("notes")]))
        self.assertIn("1 file", self.run_files(expect=1, SSC_DB_FILES_KEEP_FREE_GB="1e9"))
        self.assertEqual((self.on_disk(), self.exported(), self.parts()), ({}, set(), 1))
        self.run_files()
        self.assertEqual(self.on_disk(), {"notes": "640"})

    def test_nothing_is_exported_without_a_certificate(self):                                  # 34
        self.send(record("s", files=[file("slides")]))
        self.run_files(SSC_DB_BACKUP_RECIPIENT_CERT=f"{self.machine}/none.crt")
        self.assertEqual((self.on_disk(), self.exported()), ({"slides": "640"}, set()))
        broken = self.machine / "broken.crt"
        broken.write_text("no certificate")
        self.assertIn("certificate", self.run_files(expect=1, SSC_DB_BACKUP_RECIPIENT_CERT=str(broken)))
        self.assertEqual(self.exported(), set())
        self.run_files()
        self.assertEqual(self.exported(), {"slides"})

    def test_no_ciphertext_is_made_of_a_damaged_file(self):                                    # 34
        self.send(record("s", files=[file("slides"), file("notes")]))
        self.run_files()
        self.path("slides").write_text("noise")
        for ciphertext in self.export.glob("*.cms*"):
            ciphertext.unlink()
        self.assertRegex(self.run_files(expect=1), f"{sha('slides')}.* damaged")
        self.assertEqual(self.exported(), {"notes"})

    def test_comparing_names_what_is_not_as_it_was(self):                                      # 35
        self.send(record("s", files=[file("slides"), file("notes"), file("plans")]))
        self.run_files("run", "--compare")
        path = {seed: self.path(seed) for seed in ("slides", "notes", "stranger")}
        path["slides"].unlink()
        path["notes"].write_text("noise")
        path["stranger"].parent.mkdir(exist_ok=True)
        path["stranger"].write_text("stranger")
        self.run_files()
        said = self.run_files("run", "--compare", expect=1)
        for seed, reason in (("slides", "is not on the disk"), ("notes", "is damaged"), ("stranger", "does not know")):
            self.assertRegex(said, f"{sha(seed)}.* {reason}")
        self.assertNotIn(sha("plans"), said)
        self.assertTrue(path["stranger"].exists(), "it may belong to a database that somebody puts back")

    def test_a_run_ends_what_a_killed_one_began(self):                                         # 36
        keep, leave = [picture("party"), file("slides")], [file("asked for"), file("dropped")]
        page = self.send(record("s", files=[*keep, *leave, file("comes back")]))
        self.run_files()
        self.save("sessions", record("s", files=[*keep, *leave]))
        self.run_files()
        self.withdraw(page, sha256=sha("asked for"))
        self.save("sessions", record("s", files=keep))
        self.send(record("t", files=[file("comes back"), file("new"), file("wrong one")]), parts=3, wrong="wrong one")
        self.assert_the_same_wherever_it_is_killed("run", "--compare", expect=1)
        self.assertEqual(set(self.on_disk()), {"party", "small", "slides", "comes back", "new"})
        self.assertEqual(self.exported(), set(self.on_disk()))
        self.assertEqual(self.removed(), {sha("asked for"): "withdrawn", sha("dropped"): "unused"})

class RestoreTest(FilesTest):
    def setUp(self):
        super().setUp()
        self.backup = self.machine / "backup"
        self.backup.mkdir()

    def back_up(self, *seeds: str) -> None:
        """The decrypted files of a backup, and the list of what has left since."""
        for seed in seeds:
            (self.backup / sha(seed)).write_text(seed)
        shutil.copy(self.export / "removed", self.backup)

    def test_a_new_machine_gets_all_that_nobody_withdrew_since_the_dump(self):                 # 37
        dumped = record("s", files=[picture("party"), file("slides"), file("asked for"), file("dropped")])
        event = record("event", files=[picture("feast", "tiny")])
        page = self.send(dumped)
        self.send(event)
        self.run_files()
        self.send(record("t", files=[file("newer")]))
        self.run_files()
        self.withdraw(page, sha256=sha("asked for"))
        self.withdraw(self.id_of("t"), sha256=sha("newer"))
        self.withdraw(self.id_of("event"))
        self.save("sessions", {**dumped, "files": dumped["files"][:3]})
        self.run_files()
        self.back_up("party", "small", "slides", "asked for", "dropped", "newer", "feast", "tiny")
        self.empty_disk()
        self.as_restored(dumped, event)

        self.run_files("restore", str(self.backup))
        there = {"party": "600", "small": "640", "slides": "640", "dropped": "640"}
        self.assertEqual((self.on_disk(), self.exported()), (there, set(there)))
        self.assertEqual(self.removed(), {sha(seed): "withdrawn" for seed in ("asked for", "newer", "feast", "tiny")})
        self.assertEqual(self.save("sessions", record("t", files=[file("newer")]))["wanted"], [],
                         "the dump did not know what was withdrawn after it")
        self.assertEqual(self.save("sessions", event)["wanted"], [])
        self.run_files("run", "--compare")

    def test_a_restored_database_brings_back_nothing_withdrawn_before_the_files_are(self):     # 37
        given = record("s", files=[picture("party"), file("slides")])
        self.withdraw(self.send(given), sha256=sha("small"))
        self.run_files()
        self.as_restored(given)
        self.run_files()
        self.assertEqual(self.known(), {
            sha("slides"): (True, False), sha("party"): (False, True), sha("small"): (False, True)})
        self.assertEqual([shown["name"] for shown in self.look(MEMBER, self.id_of("s"))["files"]], ["slides.pdf"])

    def test_the_same_machine_goes_back_to_an_older_dump(self):                                # 38
        dumped = record("s", files=[file("slides"), file("plans"), file("lost")])
        self.send(dumped)
        self.run_files()
        self.send(record("t", files=[file("newer")]))
        self.run_files()
        self.back_up("slides", "plans")
        self.path("slides").write_text("noise")
        self.path("lost").unlink()
        self.as_restored(dumped)
        said = self.run_files("restore", str(self.backup), expect=1)
        self.assertRegex(said, f"{sha('lost')}.* its ciphertext is in {self.export}")
        self.assertEqual(self.on_disk(), {"slides": "640", "plans": "640"})
        self.assertEqual((self.exported(), self.removed()),
                         ({"slides", "plans", "lost", "newer"}, {sha("newer"): "unknown"}))
        self.assertEqual(self.save("sessions", dumped)["wanted"], [sha("lost")])

    def test_a_damaged_file_that_the_backup_lacks_is_wanted_again(self):                       # 38
        self.send(given := record("s", files=[file("slides"), file("notes")]))
        self.run_files()
        self.back_up()
        self.path("slides").write_text("noise")
        self.assertIn(sha("slides"), self.run_files("restore", str(self.backup), expect=1))
        self.assertEqual(self.save("sessions", given)["wanted"], [sha("slides")])
        self.send(given)
        self.run_files("run", "--compare")
        self.assertEqual(self.on_disk(), {"slides": "640", "notes": "640"})

    def test_a_file_that_nobody_has_is_named(self):                                            # 38
        """The backup lacks what came and was dropped between two of its nights, and what still waited for the disk."""
        dumped = record("s", files=[file("dropped"), file("waits")])
        self.send(dumped)
        self.run_files()
        self.save("sessions", record("s"))
        self.run_files()
        self.back_up()
        self.as_restored(dumped)
        self.owner.execute("update ssc.files set stored_at = null where sha256 = %s", (sha("waits"),))
        said = self.run_files("restore", str(self.backup), expect=1)
        for seed in ("dropped", "waits"):
            self.assertIn(sha(seed), said)
        self.assertEqual(self.removed(), {}, "the machine with the backups must keep what a record uses")

    def test_the_wrong_dump_takes_no_file_for_good(self):                                      # 38
        right, wrong = record("s", files=[file("slides"), picture("party")]), record("s")
        self.send(right)
        self.run_files()
        self.as_restored(wrong)
        own = str(self.export)
        process = self.start("restore", own)
        said, _ = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 0)
        self.assertIn("3 file(s)", said)
        everything = {"slides", "party", "small"}
        self.assertEqual((self.on_disk(), self.exported()), ({}, everything))
        self.assertEqual(self.removed(), {sha(seed): "unknown" for seed in everything})
        self.as_restored(right)
        said = self.run_files("restore", own, expect=1)
        for seed in everything:
            self.assertIn(sha(seed), said)
        self.back_up(*everything)
        self.run_files("restore", str(self.backup))
        self.assertEqual((set(self.on_disk()), self.exported(), self.removed()), (everything, everything, {}))

    def test_the_ciphertext_of_an_unknown_file_stays_for_30_days(self):                        # 38
        self.send(record("s", files=[file("slides"), file("notes")]))
        self.run_files()
        self.as_restored(record("s"))
        self.run_files("restore", str(self.export))
        for days, there in ((30, {"slides", "notes"}), (31, {"slides"})):
            day = str(self.one("select (now() at time zone 'UTC')::date - %s", days))
            (self.export / "removed").write_text(
                f"{sha('notes')} {day} unknown\n{sha('slides')} {self.today()} unknown\n")
            self.run_files()
            self.assertEqual({path.stem for path in self.export.glob("*.cms")}, set(map(sha, there)), days)

    def test_an_unknown_file_that_had_come_back_gets_30_days_again(self):                      # 38
        self.send(record("s", files=[file("slides")]))
        self.run_files()
        self.back_up("slides")
        old = str(self.one("select (now() at time zone 'UTC')::date - 40"))
        (self.backup / "removed").write_text(f"{sha('slides')} {old} unknown\n")
        self.as_restored(record("s"))
        self.run_files("restore", str(self.backup))
        self.assertEqual((self.exported(), self.removed()), ({"slides"}, {sha("slides"): "unknown"}))  # and today

    def test_an_unknown_file_without_a_ciphertext_stays_on_the_disk(self):                     # 38
        self.send(record("s", files=[file("slides")]))
        self.run_files(SSC_DB_BACKUP_RECIPIENT_CERT=f"{self.machine}/none.crt")
        self.as_restored(record("s"))
        self.assertIn(sha("slides"), self.run_files("restore", str(self.export), expect=1))
        self.assertEqual(self.on_disk(), {"slides": "640"})

    def test_a_file_that_is_not_what_its_name_says_is_not_restored(self):                      # 38
        self.send(given := record("s", files=[file("slides")]))
        self.run_files()
        self.back_up("slides")
        (self.backup / sha("slides")).write_text("changed")
        self.path("slides").unlink()
        self.assertIn(sha("slides"), self.run_files("restore", str(self.backup), expect=1))
        self.assertEqual((self.on_disk(), self.save("sessions", given)["wanted"]), ({}, [sha("slides")]))

    def test_a_backup_without_its_list_of_removed_files_is_refused(self):                      # 37
        self.send(record("s", files=[file("slides")]))
        self.run_files()
        self.assertIn("removed", self.run_files("restore", str(self.backup), expect=1))
        (self.backup / "removed").write_text("no hash\n")
        self.assertIn("removed", self.run_files("restore", str(self.backup), expect=2))
        self.assertEqual(self.on_disk(), {"slides": "640"})

    def test_a_restoration_ends_what_a_killed_one_began(self):                                 # 36
        dumped = record("s", files=[file("slides"), file("dropped"), file("asked for")])
        page = self.send(dumped)
        self.run_files()
        self.withdraw(page, sha256=sha("asked for"))
        self.save("sessions", {**dumped, "files": dumped["files"][:1]})
        self.send(record("t", files=[file("newer")]))
        self.run_files()
        self.back_up("slides", "dropped", "asked for")
        self.path("slides").unlink()
        self.as_restored(dumped)
        self.assert_the_same_wherever_it_is_killed("restore", str(self.backup), expect=0)
        self.assertEqual(set(self.on_disk()), {"slides", "dropped"})
        self.assertEqual(self.exported(), {"slides", "dropped", "newer"})
        self.assertEqual(self.removed(), {sha("asked for"): "withdrawn", sha("newer"): "unknown"})


class RaceTest(FilesTest):
    def meanwhile(self, call: str, *parameters) -> None:
        """Runs files.py while a call in a transaction that is still open holds its locks."""
        with psycopg.connect(self.stack.owner_url) as conn:
            conn.execute(call, parameters)
            process = self.start("run")
            wait_for_lock(self.owner)
            self.assertIsNone(process.poll())
            conn.commit()
        _, said = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 0, said)

    def test_a_file_withdrawn_while_it_comes_does_not_stay(self):                              # 39
        page = self.send(record("s", files=[file("slides")]))
        self.meanwhile("select ssc.op_withdraw(%s, %s, %s, null, 'asked for')", digest(str(OWNER)), page, sha("slides"))
        self.assertEqual((self.on_disk(), self.exported(), self.parts()), ({}, set(), 0))
        self.assertEqual(self.removed(), {sha("slides"): "withdrawn"})

    def test_a_file_that_a_record_takes_up_while_it_leaves_stays(self):                        # 39
        self.send(record("s", files=[file("slides")]))
        self.run_files()
        self.save("sessions", record("s"))
        self.meanwhile("select ssc.ax_save_record('sessions', %s)", Jsonb(record("t", files=[file("slides")])))
        self.assertEqual((self.on_disk(), self.known()), ({"slides": "640"}, {sha("slides"): (True, False)}))

    def test_a_second_run_waits_for_the_first(self):                                           # 40
        self.send(record("s", files=[file("slides")]))
        tools = self.machine / "tools"
        tools.mkdir()
        os.mkfifo(tools / "pipe")
        (tools / "openssl").write_text(f'#!/bin/sh\necho "$$" > "{tools}/pid"\ncat "{tools}/pipe"\nexit 1\n')
        (tools / "openssl").chmod(0o755)
        first = self.start("run", PATH=f"{tools}:{os.environ['PATH']}")
        self.addCleanup(first.kill)
        self.until(lambda: (tools / "pid").exists())
        second = self.start("run")
        self.addCleanup(second.kill)
        self.until(lambda: f" {second.pid} " in "".join(
            line for line in Path("/proc/locks").read_text().splitlines(True) if "-> FLOCK" in line))
        self.assertEqual(self.exported_names(), [f".{sha('slides')}.cms.tmp", "removed"], "the first still writes")
        (tools / "pipe").write_text("cut short")
        first.communicate(timeout=60), second.communicate(timeout=60)
        self.assertEqual((first.returncode, second.returncode, self.exported()), (1, 0, {"slides"}))

    def exported_names(self) -> list[str]:
        return sorted(path.name for path in self.export.iterdir())

    def until(self, happened) -> None:
        deadline = time.monotonic() + 30
        while not happened():
            self.assertLess(time.monotonic(), deadline, "it did not happen")
            time.sleep(0.01)


class PaperFilesTest(PapersTest, FilesTest):
    """The files of the papers and the pictures of the site in the same store (SPEC-0007). The numbers are of its rows."""

    def disk(self) -> set[str]:
        """The hash of each file on the disk. All of them are for nginx, and their ciphertexts are in the backup."""
        paths = [path for path in self.files.glob("??/*")]
        self.assertLessEqual({path.stat().st_mode & 0o7777 for path in paths}, {0o640})
        names = {path.name for path in paths}
        self.assertEqual({path.name.split(".")[0] for path in self.export.glob("*.cms")}, names)
        return names

    def picture(self, content: bytes) -> None:
        self.one("select ssc._set_site_picture(jsonb_populate_record(null::ssc.site_pictures, %s), %s)", Jsonb({
            "name": "program-study", "alt_ko": "글", "alt_en": "text", "width": 640, "height": 480,
            "sha256": hash_of(content), "updated_by": "cli:test"}), content)

    def attached(self, content: bytes, media_type: str) -> dict:
        return file("x", sha256=hash_of(content), bytes=len(content), media_type=media_type)

    def test_the_files_of_a_paper_come_change_and_go(self):                                    # 20 of SPEC-0007
        paper, first, second = self.create(), pdf_of("first"), pdf_of("second")
        self.upload(paper, "pdf", first)
        self.upload(paper, "page", webp("page"))
        self.run_files()
        self.assertEqual(self.disk(), {hash_of(first), hash_of(webp("page"))})
        self.assertEqual(self.result("web_paper_set_state", p_paper=paper, p_state="public"), "updated")
        self.upload(paper, "pdf", second)
        self.assertEqual(self.result("web_file", VISITOR, p_sha256=hash_of(first)), "ok")
        self.run_files("run", "--only-withdrawn")
        self.assertIn(hash_of(first), self.disk())
        self.run_files()
        self.assertEqual(self.disk(), {hash_of(second), hash_of(webp("page"))})
        self.assertEqual(self.result("web_file", VISITOR, p_sha256=hash_of(second)), "ok")
        self.assertEqual(self.removed(), {hash_of(first): "unused"})
        for state in ("draft", None):
            if state:
                self.ask("web_paper_set_state", p_paper=paper, p_state=state)
            else:
                self.ask("web_paper_delete", p_paper=paper)
        self.run_files("run", "--compare")
        self.assertEqual((self.disk(), self.known()), (set(), {}))

    def test_a_file_stays_until_nothing_uses_it(self):                                         # 21 of SPEC-0007
        content = webp("shared")
        papers = [self.create(), self.create()]
        for paper in papers:
            self.upload(paper, "page", content)
        self.picture(content)
        # The records keep an image without a view closed. The paper that shows it opens it.
        given = record("s", files=[self.attached(content, "image/webp")])
        page = self.assert_saved("sessions", given)
        self.run_files()
        self.assertEqual(self.disk(), {hash_of(content)})
        self.withdraw(page)
        for step in (lambda: None, lambda: self.ask("web_paper_delete", p_paper=papers[0]),
                     lambda: self.ask("web_paper_delete", p_paper=papers[1])):
            step()
            self.run_files()
            self.assertEqual(self.disk(), {hash_of(content)})
        self.picture(webp("another"))
        self.run_files()
        self.assertEqual(self.disk(), {hash_of(webp("another"))})
        self.assertEqual(self.removed(), {hash_of(content): "unused"})

    def test_an_image_of_a_record_keeps_its_view_while_a_paper_uses_it(self):                  # 21 of SPEC-0007
        whole, view, papers = webp("whole"), webp("view"), [self.create(), self.create()]
        for paper, content in zip(papers, (whole, view)):
            self.upload(paper, "page", content)
        self.owner.execute("update ssc.files set view_sha256 = %s where sha256 = %s", (hash_of(view), hash_of(whole)))
        self.ask("web_paper_delete", p_paper=papers[1])
        self.run_files()
        self.assertEqual(self.disk(), {hash_of(whole), hash_of(view)})
        self.ask("web_paper_delete", p_paper=papers[0])
        self.run_files()
        self.assertEqual((self.disk(), self.known()), (set(), {}))

    def test_what_an_owner_withdrew_leaves_the_papers_too(self):                               # 22 of SPEC-0007
        paper, content = self.create(), pdf_of("bad")
        self.upload(paper, "pdf", content)
        page = self.assert_saved("sessions", record("s", files=[self.attached(content, "application/pdf")]))
        self.run_files()
        self.assertEqual(self.withdraw(page, sha256=hash_of(content))["result"], "withdrawn")
        self.assertEqual(self.result("web_file", p_sha256=hash_of(content)), "not_found")
        self.assertIsNone(self.paper(paper)["files"]["pdf"])
        self.run_files()
        self.assertEqual(self.disk(), set())
        self.assertEqual(self.begin(paper, "pdf", content), {"result": "withdrawn"})
        self.upload(paper, "pdf", pdf_of("good"))
        self.run_files()
        self.assertEqual(self.disk(), {hash_of(pdf_of("good"))})


if __name__ == "__main__":
    unittest.main()
