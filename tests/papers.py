"""Helpers for the tests of the papers (SPEC-0007)."""
import base64
import hashlib
import uuid

from records import MEMBER, OWNER, RecordsTest
from stack import digest

AUTHOR, VISITOR = 3, 0
PART = 2 * 1024 * 1024
FIELDS = {"kind": "poster", "title": "A made-up chip", "title_en": None, "authors": "Member 3 · Somebody",
          "venues": ["A contest", "A conference"], "venues_en": [], "happened_on": "2026-11-27", "background": "one\ntwo",
          "facts": [{"label": "공정", "value": "0.5 μm"}], "project": "made-up-chip"}


def pdf(seed: str = "a", size: int = 40) -> bytes:
    return b"%PDF-1.4 " + seed.encode().ljust(size - 9, b".")


def webp(seed: str = "a", *, width: int = 640, height: int = 480, metadata: int = 0, size: int = 60) -> bytes:
    """The header of a WebP and made-up bytes. metadata is 8 for EXIF and 4 for XMP."""
    header = (b"RIFF" + (size - 8).to_bytes(4, "little") + b"WEBPVP8X" + (10).to_bytes(4, "little")
              + bytes([metadata, 0, 0, 0]) + (width - 1).to_bytes(3, "little") + (height - 1).to_bytes(3, "little"))
    return header + seed.encode().ljust(size - len(header), b".")


def hash_of(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


class PapersTest(RecordsTest):
    """A test with the four members of RecordsTest and AUTHOR, who puts papers up. VISITOR has no session."""

    def setUp(self):
        super().setUp()
        self.owner.execute("truncate ssc.papers, ssc.paper_events, ssc.site_pictures restart identity cascade")
        self.member(AUTHOR)

    def ask(self, function: str, who: int = AUTHOR, *, expect: int = 200, **arguments) -> dict:
        token = {} if who == VISITOR else {"p_token_hash": digest(str(who))}
        return self.call(function, expect=expect, **token, **arguments)

    def result(self, function: str, who: int = AUTHOR, **arguments) -> str:
        return self.ask(function, who, **arguments)["result"]

    def create(self, who: int = AUTHOR, **changed) -> int:
        answer = self.ask("web_paper_create", who, p_request=uuid.uuid4(), p_fields={**FIELDS, **changed})
        self.assertEqual(answer["result"], "created")
        return answer["id"]

    def begin(self, paper: int, slot: str, content: bytes, who: int = AUTHOR, **changed) -> dict:
        return self.ask("web_paper_upload", who, **{
            "p_paper": paper, "p_slot": slot, "p_name": f"{slot}.{'pdf' if slot == 'pdf' else 'webp'}",
            "p_sha256": hash_of(content), "p_bytes": len(content), **changed})

    def send_part(self, paper: int, slot: str, content: bytes, part: int, who: int = AUTHOR, **changed) -> dict:
        piece = content[PART * (part - 1):PART * part]
        return self.ask("web_paper_upload_part", who, **{
            "p_paper": paper, "p_slot": slot, "p_sha256": hash_of(content), "p_part": part,
            "p_content": base64.b64encode(piece).decode(), **changed})

    def upload(self, paper: int, slot: str, content: bytes, who: int = AUTHOR) -> str:
        """Sends a whole file as the site does and returns the last result."""
        begun = self.begin(paper, slot, content, who)
        result = begun["result"]
        for part in range(1, begun.get("parts", 0) + 1):
            result = self.send_part(paper, slot, content, part, who)["result"]
        return result

    def store(self) -> None:
        """What deploy/files.py says once the files are on the disk."""
        self.owner.execute("update ssc.files set stored_at = now() where sha256 in (select sha256 from ssc.file_parts)")
        self.owner.execute("truncate ssc.file_parts")

    def publish(self, state: str = "public", seed: str = "a", **changed) -> int:
        """A whole paper whose files are on the disk."""
        paper = self.create(**changed)
        for slot, content in (("pdf", pdf(seed)), ("page", webp(seed))):
            self.assertEqual(self.upload(paper, slot, content), "saved")
        self.store()
        self.set_state(paper, state)
        return paper

    def set_state(self, paper: int, state: str) -> None:
        if state == "taken_down":
            self.assertEqual(self.result("op_paper_take_down", OWNER, p_paper=paper, p_down=True, p_reason="x"), state)
        elif state != "draft":
            self.assertEqual(self.result("web_paper_set_state", p_paper=paper, p_state=state), "updated")

    def paper(self, paper: int, who: int = AUTHOR) -> dict | None:
        return self.ask("web_paper", who, p_paper=paper).get("paper")

    def comments(self, paper: int, who: int = MEMBER) -> list[dict]:
        return self.ask("web_paper", who, p_paper=paper)["comments"]

    def comment(self, paper: int, who: int = MEMBER, *, parent: str | None = None, text: str = "a question") -> str:
        """Returns the ID of a new comment."""
        comment = str(uuid.uuid4())
        self.assertEqual(self.result("web_paper_comment", who, p_paper=paper, p_id=comment, p_text=text, p_parent=parent),
                         "added")
        return comment
