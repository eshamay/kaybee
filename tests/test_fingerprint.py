"""Compatibility with the original schema 4 JSON lines and posting order."""

from hashlib import sha256
import json
from pathlib import Path
import unittest

from kaybee import integrity, store
from kaybee.evidence import Invalid
from tests.museum import workspace


def original_digest(rows):
    h = sha256()
    for row in rows:
        h.update(json.dumps(tuple(row), ensure_ascii=False, separators=(",", ":")).encode())
        h.update(b"\n")
    return h.hexdigest()


def original_fingerprint(db):
    passages = list(db.execute("""
        SELECT p.id, p.revision, p.start, p.end, p.heading, f.body
        FROM passages p JOIN search_index f ON p.id=f.rowid ORDER BY p.id
    """))
    postings = db.execute("""
        SELECT term, doc, col, offset FROM temp.tokens ORDER BY term, doc, col, offset
    """)
    return len(passages), original_digest([*passages, *postings])


class Fingerprint(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "kb"
        store.initialize(self.root, 'Names "and" café')

    def add(self, db, n, text):
        store.receive(db, text.encode(), "Exhibit", str(n), store.metadata(db)["snapshot"])

    def test_original_stream_and_inventory(self):
        with store.connection(self.root, write=True) as db:
            for n, text in enumerate(("", "alpha beta alpha", '## café "A"\\B\r\n\r\n'
                                      "東 京\tline\n🦊\n\n" + "repeat " * 300)):
                if text:
                    self.add(db, n, text)
                actual = integrity.fingerprint(db)
                self.assertEqual(actual, original_fingerprint(db))
                state = db.execute("SELECT passages, fingerprint FROM index_state").fetchone()
                self.assertEqual(tuple(state), actual)
                meta = db.execute("SELECT id, purpose FROM kb").fetchone()
                sources = db.execute("SELECT " + ", ".join(integrity.FIELDS) +
                                     " FROM sources ORDER BY sequence")
                expected = original_digest([meta, *sources])
                for full in (False, True):
                    self.assertEqual(integrity.check_records(db, full=full), expected)
            self.assertGreater(actual[0], 3)

    def test_escaping_and_unusual_posting_fields(self):
        with store.connection(self.root) as db:
            db.execute("CREATE TEMP TABLE tokens(term, doc, col, offset)")
            db.executemany("INSERT INTO tokens VALUES(?,?,?,?)", [
                ('a"\\\n\t\x01λ', 9, "body", 17), ("λ", 2, 'oth"er', 0),
                ("λ", 1, "body", None), ("λ", 1, "body", 100),
                ("λ", 1, "body", 2), (None, 1, None, None)])
            self.assertEqual(integrity.fingerprint(db), original_fingerprint(db))
            db.execute("INSERT INTO tokens VALUES(?, 1, 'body', 0)", (b"blob",))
            with self.assertRaisesRegex(Invalid, "Invalid stored field type"):
                integrity.fingerprint(db)

    def test_changed_or_missing_positions_with_intact_text(self):
        for changed in ("beta alpha alpha", "alpha beta"):
            with self.subTest(changed=changed), store.connection(self.root, write=True) as db:
                self.add(db, 1, "alpha beta alpha")
                before = integrity.fingerprint(db)
                # Alter the postings, then restore only the displayed FTS content.
                db.execute("UPDATE search_index SET body=?", (changed,))
                db.execute("UPDATE search_index_content SET c0='alpha beta alpha'")
                self.assertEqual(db.execute("SELECT body FROM search_index").fetchone()[0],
                                 "alpha beta alpha")
                after = integrity.fingerprint(db)
                self.assertEqual(before[0], after[0])
                self.assertNotEqual(before[1], after[1])
                self.assertEqual(after, original_fingerprint(db))
                with self.assertRaisesRegex(Invalid, "Degraded search index"):
                    integrity.require_index(db)
                db.rollback()

    def test_state_and_both_row_counts(self):
        with store.connection(self.root, write=True) as db:
            self.add(db, 1, "two terms")
            db.execute("UPDATE index_state SET passages=0")
            self.assertFalse(integrity.index_health(db)["healthy"])
            for table in ("passages", "search_index"):
                db.execute("SAVEPOINT damage")
                db.execute(f"DELETE FROM {table}")
                with self.assertRaisesRegex(Invalid, "Index row count mismatch"):
                    integrity.fingerprint(db)
                db.execute("ROLLBACK TO damage")
                db.execute("RELEASE damage")
