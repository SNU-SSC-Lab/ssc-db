"""The commands of deploy/papers.sh (SPEC-0007): add and picture. The numbers are its acceptance rows."""
import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

from papers import AUTHOR, FIELDS, VISITOR, PapersTest, hash_of, pdf, webp
from ssc_db.migrate import ROOT

sys.path.insert(0, str(ROOT / "deploy"))
import papers_lib  # noqa: E402

TABLES = ("papers", "paper_files", "site_pictures", "paper_events", "files", "file_parts")


class WebpSizeTest(unittest.TestCase):
    def test_each_kind_of_webp_says_its_size(self):                                            # 24
        head = b"RIFF\0\0\0\0WEBP"
        lossy = head + b"VP8 " + bytes(4) + b"\x30\x01\x00\x9d\x01\x2a" + (640).to_bytes(2, "little") + (0x4000 | 480).to_bytes(2, "little")
        lossless = head + b"VP8L" + bytes(4) + b"\x2f" + (639 | 479 << 14).to_bytes(4, "little") + bytes(9)
        for content in (lossy, lossless, webp(width=640, height=480)):
            with self.subTest(content=content[12:16]):
                self.assertEqual(papers_lib.webp_size(content), (640, 480))
        for content in (b"", head, pdf(), head + b"VP8L" + bytes(20)):
            with self.subTest(content=content), self.assertRaises(ValueError):
                papers_lib.webp_size(content)


class PapersCommandTest(PapersTest):
    def setUp(self):
        super().setUp()
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for name, content in (("a.pdf", pdf()), ("a.webp", webp()), ("small.webp", webp("small")),
                              ("study.webp", webp("study", width=800, height=600)), ("photo.webp", webp(metadata=8))):
            (self.folder / name).write_bytes(content)
        self.write_fields()

    def write_fields(self, **changed) -> None:
        (self.folder / "paper.json").write_text(json.dumps({**FIELDS, **changed}), encoding="utf-8")

    def run_command(self, *arguments: str, expect: int = 0) -> list[str]:
        """Returns the lines that the command said. A name of a file stands for the one in the folder."""
        there = [str(self.folder / one) if "." in one else one for one in arguments]
        said, wrong = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(wrong):
            code = papers_lib.main(["--url", self.stack.owner_url, "--user", "tester", *there])
        self.assertEqual(code, expect, wrong.getvalue())
        return (said if expect == 0 else wrong).getvalue().splitlines()

    def add(self, *more: str, owner: int = AUTHOR, **named) -> list[str]:
        return self.run_command("add", "first-poster", "--owner", f"U0M{owner:02}", "--fields", "paper.json",
                                "--pdf", "a.pdf", "--page", "a.webp", "--thumbnail", "small.webp", *more, **named)

    def rows(self) -> list:
        return [self.one(f"select jsonb_agg(to_jsonb(t) order by to_jsonb(t)::text) from ssc.{table} t") for table in TABLES]

    def test_a_paper_is_planned_and_added_once(self):                                          # 23
        before, new = self.rows(), ["fields: created", "pdf: saved", "page: saved", "thumbnail: saved", "state: updated"]
        self.assertEqual(self.add("--state", "public", "--plan"), [*new, "plan: nothing was changed"])
        self.assertEqual(self.rows(), before)
        *said, paper = self.add("--state", "public")
        self.assertEqual(said, new)
        paper = int(paper.removeprefix("paper "))
        self.store()
        shown = self.paper(paper, VISITOR)
        self.assertEqual({field: shown[field] for field in FIELDS}, FIELDS)
        self.assertEqual({slot: file["sha256"] for slot, file in shown["files"].items()},
                         {"pdf": hash_of(pdf()), "page": hash_of(webp()), "thumbnail": hash_of(webp("small"))})
        self.assertTrue(self.paper(paper)["mine"])
        after = self.rows()
        self.assertEqual({line.split(": ")[1] for line in self.add("--state", "public")[:-1]}, {"unchanged"})
        self.assertEqual(self.rows(), after)
        self.write_fields(title="Corrected")
        self.assertEqual(self.add()[0], "fields: updated")
        self.assertEqual(self.paper(paper, VISITOR)["title"], "Corrected")
        self.assertEqual([one["actor"] for one in self.ask("op_history", 8)["papers"]], ["cli:tester"] * 2)

    def test_a_wrong_command_changes_nothing(self):                                            # 23
        self.add()
        before = self.rows()
        for said, arguments, named in (
                ("papers: U0M99 is not an active member", (), {"owner": 99}),
                ("papers: first-poster is a paper of another member", (), {"owner": 1}),
                ("papers: page: has_metadata", ("--page", "photo.webp"), {}),
                ("papers: thumbnail: wrong_type", ("--thumbnail", "a.pdf"), {})):
            with self.subTest(said=said):
                self.write_fields(title="Another")
                self.assertEqual(self.add(*arguments, expect=1, **named), [said])
                self.assertEqual(self.rows(), before)
        self.write_fields(title="", facts=None)
        self.assertEqual(self.add("--state", "members", expect=1), ["papers: state: incomplete (title)"])
        self.write_fields(kind="thesis")
        self.assertEqual(self.add(expect=1), ["papers: fields: bad_request (kind)"])
        self.assertIn("no JSON", self.add("--fields", "a.webp", expect=1)[0])
        self.assertEqual(self.rows(), before)

    def test_a_picture_is_planned_and_set_once(self):                                          # 24
        def picture(file: str = "study.webp", *more: str, alt: str = "text", **named) -> list[str]:
            return self.run_command("picture", "program-study", file, "--alt-ko", "글", "--alt-en", alt, *more, **named)
        before = self.rows()
        self.assertEqual(picture("study.webp", "--plan"),
                         ["program-study (800 x 600): created", "plan: nothing was changed"])
        self.assertEqual(self.rows(), before)
        self.assertEqual([picture()[0].split(": ")[1] for _ in range(2)], ["created", "unchanged"])
        self.assertEqual(picture(alt="other")[0].split(": ")[1], "updated")
        self.store()
        (shown,) = self.ask("web_site_pictures", VISITOR)["pictures"]
        self.assertEqual((shown["name"], shown["alt_en"], shown["width"], shown["height"], shown["sha256"]),
                         ("program-study", "other", 800, 600, hash_of(webp("study", width=800, height=600))))
        after = self.rows()
        self.assertEqual(picture("photo.webp", expect=1), ["papers: program-study (640 x 480): has_metadata"])
        self.assertEqual(picture("a.pdf", expect=1), ["papers: the picture is no WebP"])
        self.assertEqual(self.rows(), after)


if __name__ == "__main__":
    unittest.main()
