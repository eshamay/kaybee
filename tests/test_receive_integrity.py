"""Check the receipt response against a fresh read of the committed index."""

from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from kaybee import __main__ as cli, integrity, store
from kaybee.evidence import Invalid
from tests.museum import workspace


class ReceiptIntegrity(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "kb"
        self.path = self.root / store.DATABASE
        self.note = self.root.parent / "notice.txt"
        self.note.write_bytes(b"North hall opens Friday.")
        store.initialize(self.root, "Exhibit")
        self.parser = cli.parser()
        self.base = self.status()["snapshot"]

    def status(self):
        return cli.run(self.parser.parse_args(["status", "--kb", str(self.root)]))

    def receive(self, key="first"):
        return cli.run(self.parser.parse_args([
            "receive", "--kb", str(self.root), "--input", str(self.note),
            "--origin", "Bulletin", "--key", key, "--base", self.base]))

    def reject(self, reason, key="next", error=Invalid):
        before = self.path.read_bytes()
        with self.assertRaisesRegex(error, reason):
            self.receive(key)
        self.assertEqual(self.path.read_bytes(), before)

    def test_new_receipt_and_stale_replay(self):
        with patch.object(integrity, "fingerprint", wraps=integrity.fingerprint) as scan:
            first = self.receive()
            self.assertEqual(scan.call_count, 2)
            scan.reset_mock()
            retry = self.receive()
            self.assertEqual(scan.call_count, 1)
        self.assertEqual(retry, dict(first, result=dict(first["result"], replayed=True)))
        self.assertEqual(first["coverage"], self.status()["coverage"])
        self.assertTrue(first["coverage"]["index_healthy"])
        self.assertFalse(first["warnings"])
        self.reject("Snapshot changed")
        self.note.write_bytes(b"Changed")
        self.reject("different input", "first")

    def test_damaged_index_blocks_new_keys_but_reports_replay(self):
        self.base = self.receive()["snapshot"]
        for sql in ("DELETE FROM search_index WHERE rowid=1",
                    "UPDATE search_index SET body='altered'",
                    "UPDATE index_state SET generation='old'",
                    "INSERT INTO index_state SELECT * FROM index_state"):
            with self.subTest(sql=sql):
                with store.connection(self.root, write=True) as db:
                    db.execute(sql)
                self.reject("Degraded search index")
                retry = self.receive()
                self.assertTrue(retry["result"]["replayed"])
                self.assertFalse(retry["coverage"]["index_healthy"])
                self.assertEqual(retry["warnings"], self.status()["warnings"])
                with store.connection(self.root, write=True) as db:
                    integrity.rebuild(db, self.base)

    def trigger(self, statement):
        receive = store.receive

        def inject(db, *args, **kwargs):
            db.execute(f"CREATE TEMP TRIGGER damage AFTER INSERT ON main.index_state "
                       f"BEGIN {statement}; END")
            return receive(db, *args, **kwargs)

        return patch.object(store, "receive", inject)

    def test_failed_seal_rolls_back(self):
        with self.trigger("SELECT RAISE(ABORT, 'failed seal')"):
            self.reject("failed seal", error=sqlite3.IntegrityError)
        self.assertEqual(self.status()["snapshot"], self.base)

    def test_state_write_side_effects_are_visible(self):
        for statement in ("UPDATE index_state SET fingerprint='bad'",
                          "UPDATE passages SET heading='changed'"):
            with self.subTest(statement=statement):
                with self.trigger(statement):
                    reply = self.receive(statement)
                self.assertFalse(reply["coverage"]["index_healthy"])
                self.assertEqual(reply["coverage"], self.status()["coverage"])
                self.assertEqual(reply["warnings"], self.status()["warnings"])
                self.base = reply["snapshot"]
                with store.connection(self.root, write=True) as db:
                    integrity.rebuild(db, self.base)
