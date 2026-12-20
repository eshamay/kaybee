"""Observe both public routes and independently check the same evidence."""
from contextlib import ExitStack
import hashlib
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

from kaybee import __main__ as cli, evidence, integrity, protocol, store
from tests.test_fingerprint import original_fingerprint


class Shared(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "garden"
        store.initialize(self.root, "Garden")
        with store.connection(self.root) as db:
            self.base = store.metadata(db)["snapshot"]
            self.kb = store.metadata(db)["id"]

    def test_caught_late_failure_rolls_back(self):
        with store.connection(self.root, write=True) as db:
            db.execute("CREATE TRIGGER refuse AFTER INSERT ON index_state "
                       "BEGIN SELECT RAISE(ABORT,'refused'); END")
        with store.connection(self.root, write=True) as db:
            with self.assertRaisesRegex(sqlite3.IntegrityError, "refused"):
                store.receive(db, b"Rose", "Rose", "key", self.base)
        with store.connection(self.root) as db:
            self.assertEqual(self.base, store.metadata(db)["snapshot"])
            self.assertEqual(db.execute("SELECT count(*) FROM sources").fetchone()[0], 0)
            integrity.validate(db)

    def test_batches_and_positions(self):
        with store.connection(self.root, write=True) as db:
            data = ("Café red rose. " * 1200).encode()
            store.receive(db, data, "Flowers", "key", self.base)
            self.assertEqual(integrity.fingerprint(db), original_fingerprint(db))
            self.assertGreater(db.execute("SELECT count(*) FROM temp.tokens").fetchone()[0], 3072)
            db.execute("UPDATE search_index SET body='rose' WHERE rowid=1")
            self.assertFalse(integrity.index_health(db)["healthy"])

    @unittest.skipUnless(sys.platform == "darwin" and sys.version_info[:3] == (3, 14, 6)
                         and sqlite3.sqlite_version == "3.53.4", "K1 requires the pinned Mac runtime")
    def test_same_work_and_explicit_tie_break(self):
        from tests import test_local_gate as fixture
        gate = fixture.Gate()
        gate.setUp()
        self.addCleanup(gate.doCleanups)
        note = self.root.parent / "note.txt"
        with ExitStack() as stack:
            traces = [stack.enter_context(patch.object(evidence, name, wraps=getattr(evidence, name)))
                      for name in ("ingest", "index_windows", "verify_source", "search", "verify_window")]
            for i, data in enumerate((b"Rose east.", b"Rose west."), 1):
                note.write_bytes(data)
                args = ["--kb", str(self.root), "--kb-id", self.kb, "--base", self.base]
                ack = cli.run(protocol.request("receive", args + [
                    "--input", str(note), "--origin", str(i), "--key", str(i)]))
                self.base = args[-1] = ack["snapshot"]
                result = cli.run(protocol.request("search", args + ["--query", "rose"]))["result"]
                self.assertTrue(all(t.called for t in traces))
                for trace in traces:
                    trace.reset_mock()
                local = gate.add(fixture.addition(str(i), data))
                pin = gate.call("status")["pin"]
                page = gate.call("search", pin=pin, words="rose")
                self.assertTrue(all(t.called for t in traces))
                for trace in traces:
                    trace.reset_mock()
                self.assertEqual(local["receipt"]["sequence"], ack["result"]["sequence"])
                self.assertEqual(ack["result"]["source_sha256"], hashlib.sha256(data).hexdigest())
                expected = list(range(1, i+1))
                self.assertEqual([h["sequence"] for h in result["hits"]], expected)
                self.assertEqual([h["sequence"] for h in page["hits"]], expected[::-1])
                for a, b in zip(result["hits"], reversed(page["hits"]), strict=True):
                    self.assertEqual(tuple(a["citation"][k] for k in ("start", "end", "text")),
                                     (b["start"], b["end"], b["text"]))
