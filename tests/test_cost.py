"""Strict audit behavior on synthetic postings and captured originals."""

from contextlib import closing
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from kaybee import __main__ as cli, captures, integrity, store
from kaybee.evidence import Invalid
from kaybee.ingest import ingest
from kaybee.pdf import PDF
from tests.museum import call, workspace
from tests.test_pdf import bulletin


class Audit(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "audit"
        store.initialize(self.root, "Offline audit")

    def test_unreachable_correction_with_intact_fingerprint(self):
        data = (" ".join(f"word{i:05d}" for i in range(2400)) + " zzzcobalt zzzcobalt").encode()
        with store.connection(self.root, write=True) as db:
            old = store.receive(db, b"Red desk", "Desk", "old", store.metadata(db)["snapshot"])
            new = store.receive(db, data, "Desk", "new", old["committed_snapshot"],
                                source_id=old["source_id"], predecessor=old["revision"])
            original = integrity.fingerprint(db)
        base = new["committed_snapshot"]
        path = store.location(self.root)
        with closing(sqlite3.connect(path)) as db:
            query = "SELECT rowid FROM search_index WHERE search_index MATCH 'zzzcobalt'"
            self.assertEqual(len(db.execute(query).fetchall()), 1)
            # Misroute the last leaf without editing the posting list.
            changed = db.execute("UPDATE search_index_idx SET term=x'ff' WHERE term="
                                 "(SELECT max(term) FROM search_index_idx WHERE length(term)>0)")
            self.assertEqual(changed.rowcount, 1)
            db.commit()
            self.assertEqual(db.execute(query).fetchall(), [])
        before = path.read_bytes()
        with store.connection(self.root) as db:
            self.assertEqual(integrity.fingerprint(db), original)
            self.assertEqual(sum(t[0] == "zzzcobalt" for t in db.execute("SELECT * FROM temp.tokens")), 2)
            for word, offset, view in (("zzzcobalt", 0, {}), ("absent", 0, {}),
                                      ("desk", 0, {"through": 1}), ("word", 1, {})):
                with self.subTest(word=word), self.assertRaisesRegex(Invalid, "index"):
                    store.search(db, word, 1, offset, **view)
        for key in ("old", "unrelated"):
            with self.subTest(key=key), store.connection(self.root, write=True) as db:
                with self.assertRaises(Invalid):
                    store.receive(db, b"Other", "Desk", key, base)
        note = self.root.parent / "old.txt"
        note.write_bytes(b"Red desk")
        replay = call(self.root, "receive", "--key", "old", "--origin", "Desk", "--input", note,
                      "--base", old["committed_snapshot"])
        self.assertEqual(replay["result"], dict(old, replayed=True))
        self.assertIn("Degraded search index", " ".join(replay["warnings"]))
        self.assertFalse(replay["coverage"]["index_healthy"])
        call(self.root, "validate", fail=True)
        saved, restored = self.root.parent / "backup", self.root.parent / "restored"
        args = ("--base", base, "--destination", saved)
        call(self.root, "backup", *args, fail=True)
        self.assertFalse(saved.exists())
        copy = call(self.root, "backup", *args, "--primary-only")["result"]
        call(saved, "restore", "--base", base, "--destination", restored, "--primary-only",
             "--digest", copy["sha256"])
        with store.connection(restored) as db:
            self.assertEqual(integrity.validate(db)["inventory"], copy["inventory"])
            self.assertEqual(store.original(db, new["revision"]), data)
            hits = store.search(db, "zzzcobalt", 1, 0)["hits"]
            self.assertEqual([h["citation"]["revision"] for h in hits], [new["revision"]])
        self.assertEqual(path.read_bytes(), before)

    def test_wrong_document_length_cannot_signal_healthy_search(self):
        with store.connection(self.root, write=True) as db:
            for key in ("one", "two"):
                store.receive(db, b"Green", "Grass", key, store.metadata(db)["snapshot"])
            db.execute("UPDATE search_index_docsize SET sz=x'7f' WHERE id=1")
        before = store.location(self.root).read_bytes()
        with store.connection(self.root) as db:
            self.assertEqual([row[0] for row in db.execute(
                "SELECT rowid FROM search_index WHERE search_index MATCH 'green' "
                "ORDER BY bm25(search_index), rowid")], [2, 1])
            self.assertFalse(integrity.index_health(db)["healthy"])
            with self.assertRaises(Invalid):
                store.search(db, "green", 1, 0)
            with self.assertRaises(Invalid):
                integrity.validate(db)
        self.assertEqual(store.location(self.root).read_bytes(), before)

    def test_incomplete_ranked_page_is_refused(self):
        with store.connection(self.root, write=True) as db:
            for key in ("first", "next", "last"):
                store.receive(db, b"Garden", "Bulletin", key, store.metadata(db)["snapshot"])

        class ShortPage(sqlite3.Connection):
            def execute(self, sql, params=()):
                if "ORDER BY bm25(search_index)" in sql:
                    sql = sql.replace("ORDER BY", "AND p.id != 2 ORDER BY")
                return super().execute(sql, params)

        with closing(ShortPage(store.location(self.root))) as db:
            db.row_factory = sqlite3.Row
            db.execute("BEGIN")
            for offset in (0, 1):
                with self.subTest(offset=offset), self.assertRaisesRegex(Invalid, "index"):
                    store.search_with_health(db, "garden", 1, offset, machine=True)

    def test_missing_posting_with_intact_body(self):
        with store.connection(self.root, write=True) as db:
            first = store.receive(db, b"orchid zephyr", "note", "one", store.metadata(db)["snapshot"])
            expected = integrity.validate(db)
        base = first["committed_snapshot"]
        with closing(sqlite3.connect(store.location(self.root))) as db:
            size = db.execute("SELECT sz FROM search_index_docsize WHERE id=1").fetchone()[0]
            totals = db.execute("SELECT block FROM search_index_data WHERE id=1").fetchone()[0]
            db.execute("UPDATE search_index SET body='orchid' WHERE rowid=1")
            db.commit()
            db.execute("UPDATE search_index_content SET c0='orchid zephyr' WHERE id=1")
            db.execute("UPDATE search_index_docsize SET sz=? WHERE id=1", (size,))
            db.execute("UPDATE search_index_data SET block=? WHERE id=1", (totals,))
            db.commit()
            self.assertEqual(db.execute("SELECT body FROM search_index").fetchone()[0], "orchid zephyr")
            self.assertFalse(db.execute("SELECT rowid FROM search_index WHERE search_index MATCH 'zephyr'").fetchall())
        with store.connection(self.root, write=True) as db:
            with self.assertRaisesRegex(Invalid, "index"):
                store.receive(db, b"Other", "letter", "two", base)
            self.assertEqual(store.metadata(db)["snapshot"], base)
            with self.assertRaisesRegex(Invalid, "index"):
                store.search(db, "zephyr", 12, 0)
            self.assertEqual(integrity.rebuild(db, base), expected)
            self.assertEqual(store.search(db, "zephyr", 12, 0)["total"], 1)

    def test_twelve_hits_hash_the_same_original_once_per_search(self):
        raw = bulletin(b"Friday")
        path = self.root.parent / "report.pdf"
        path.write_bytes(raw)
        pdf = PDF({"doc": path}, lambda _: ["zephyr " + str(i) for i in range(12)], "synthetic/1")
        with store.connection(self.root) as db:
            meta = store.metadata(db)
        response = ingest(self.root, pdf, "doc", allowed={"doc"}, key="first",
                          base=meta["snapshot"], kb_id=meta["id"])
        self.assertEqual(response["status"], "complete")
        args = cli.parser().parse_args(["search", "--query", "zephyr", "--kb", str(self.root)])
        for route in ("cli", "direct"):
            with self.subTest(route=route), patch.object(captures, "digest", wraps=captures.digest) as hashed:
                if route == "cli":
                    result = cli.run(args)["result"]
                else:
                    with store.connection(self.root) as db:
                        result = store.search(db, "zephyr", 12, 0)
                self.assertEqual(len(result["hits"]), 12)
                self.assertEqual(sum(c.args == (raw,) for c in hashed.call_args_list), 1)
        with closing(sqlite3.connect(store.location(self.root))) as db:
            db.execute("UPDATE captures SET raw=?", (raw + b"!",))
            db.commit()
        with self.assertRaisesRegex(Invalid, "capture digest"):
            cli.run(args)
