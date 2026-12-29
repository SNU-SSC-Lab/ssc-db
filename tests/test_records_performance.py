"""How long the functions take with 5,000 records of 4 KB and 10,000 files (SPEC-0004)."""
import random

from psycopg.types.json import Jsonb

from records import MEMBER, OWNER, RecordsTest, pdf, record, sha
from stack import digest, measure_db_call_ms, p95_ms

ME = digest(str(MEMBER))


class RecordsPerformanceTest(RecordsTest):
    def setUp(self):
        super().setUp()
        rng = random.Random(20261229)
        words = ["".join(chr(rng.randrange(0xAC00, 0xD7A4)) for _ in range(rng.randrange(2, 5))) for _ in range(3000)]
        self.common, self.bodies = words[0], [" ".join(rng.choices(words, k=500))[:1700] for _ in range(5000)]
        self.open()
        with self.owner.cursor() as cursor, cursor.copy("copy ssc.records (source, source_id, kind, title, happened_on, "
                                                        "fields, related, body) from stdin") as rows:
            for number, body in enumerate(self.bodies):
                rows.write_row(("sessions", f"s{number}", "session", f"Title {number}", f"2026-10-{1 + number % 31:02}",
                                "{}", "{}", body))
        self.owner.execute("insert into ssc.files (sha256, bytes, media_type) "
                           "select encode(sha256(n::text::bytea), 'hex'), 10, 'application/pdf' "
                           "from generate_series(1, 10000) n")
        self.owner.execute("insert into ssc.record_files (record_id, position, key, name, sha256) "
                           "select 1 + n % 5000, n, 'key-' || n, 'name', encode(sha256(n::text::bytea), 'hex') "
                           "from generate_series(1, 10000) n")
        self.owner.execute("vacuum analyze ssc.records, ssc.files, ssc.record_files")

    def p95(self, limit: float, call: str, parameters, *, result: str = "ok", times: int = 50) -> None:
        """parameters gives those of each call, by its number."""
        samples = [measure_db_call_ms(self.owner, f"ssc.{call}", parameters(number), expected_result=result)
                   for number in range(times)]
        self.assertLessEqual(p95_ms(samples), limit, call)

    def test_the_functions_keep_their_limits(self):                                             # 27
        body_kb = sum(len(body.encode()) for body in self.bodies) / 5000 / 1024
        self.assertGreater(body_kb, 4)
        for words in (None, self.common, "no such words"):
            self.p95(100, "web_records(%s, p_words => %s)", lambda _: (ME, words))
            if words:
                self.p95(200, "ax_find_records('ssc01', 'pc', %s)", lambda _: (words,))
        self.p95(100, "web_records(%s, p_page => %s)", lambda _: (ME, 5000 // 30))   # the last full page
        self.p95(100, "web_record(%s, %s)", lambda number: (ME, number + 1))
        self.p95(200, "ax_read_record('ssc01', 'pc', %s)", lambda number: (number + 1,))
        self.p95(20, "ax_save_record('sessions', %s)", lambda number: (Jsonb(record(
            f"s{number}", body=self.bodies[number + 1], files=[pdf("slides", bytes=80 << 20)])),), result="updated")
        # A record with 300 photos. Without its limit the site would give up after 10 s while the withdrawal goes on.
        self.owner.execute("insert into ssc.files (sha256, bytes, media_type) select encode(sha256(n::text::bytea), 'hex'), 10, "
                           "'image/webp' from generate_series(10001, 10300) n")
        self.owner.execute("insert into ssc.record_files (record_id, position, key, name, sha256) select 5000, n, 'key-' || n, "
                           "'name', encode(sha256(n::text::bytea), 'hex') from generate_series(10001, 10300) n")
        self.p95(1000, "op_withdraw(%s, %s, null, null, 'x')", lambda _: (digest(str(OWNER)), 5000), result="withdrawn", times=1)
        self.p95(1000, "ax_save_file_part(%s, %s, 10, %s)",
                 lambda number: (sha("slides"), number + 1, random.randbytes(8 << 20)), times=9)
