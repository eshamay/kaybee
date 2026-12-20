"""Distinguish index loss and damaged primary evidence in disposable copies."""

from contextlib import closing
from pathlib import Path
import sqlite3
import unittest

from kaybee import store
from tests.museum import call, workspace


class Primary(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "source"
        store.initialize(self.root, "Primary inventory")
        self.saved = self.root.parent / "saved"
        self.restored = self.root.parent / "restored"
        with store.connection(self.root, write=True) as db:
            receipt = store.receive(db, b"original", "test", "one", store.metadata(db)["snapshot"])
            self.base, self.rev = receipt["committed_snapshot"], receipt["revision"]

    def test_index_loss_needs_explicit_copy_and_rebuild(self):
        inventory = call(self.root, "validate")["result"]["inventory"]
        with closing(sqlite3.connect(store.location(self.root))) as db:
            db.execute("DROP TABLE index_state")
        before = store.location(self.root).read_bytes()
        args = ("--destination", self.saved, "--base", self.base)
        call(self.root, "backup", *args, fail=True)
        manifest = call(self.root, "backup", *args, "--primary-only")["result"]
        self.assertEqual(manifest["kind"], "primary-only")
        self.assertEqual(manifest["inventory"], inventory)
        self.assertEqual(store.location(self.root).read_bytes(), before)
        call(self.saved, "search", "--query", "original", fail=True)
        args = ("--destination", self.restored, "--base", self.base, "--digest", manifest["sha256"])
        call(self.saved, "restore", *args, fail=True)
        restored = call(self.saved, "restore", *args, "--primary-only")["result"]
        self.assertNotEqual(restored["restored_snapshot"], self.base)
        self.assertEqual(call(self.restored, "validate")["result"]["inventory"], inventory)
        hits = call(self.restored, "search", "--query", "original")["result"]["hits"]
        self.assertEqual(hits[0]["citation"]["revision"], self.rev)

    def test_damage_blocks_both_kinds(self):
        with closing(sqlite3.connect(store.location(self.root))) as db:
            db.execute("UPDATE sources SET content=?", (b"OriginAl",))
            db.commit()
        for flags in ((), ("--primary-only",)):
            reply = call(self.root, "backup", "--base", self.base, "--destination",
                         self.saved, *flags, fail=True)
            self.assertIn(self.rev, reply["error"])
            self.assertFalse(self.saved.exists())
        call(self.root, "search", "--query", "original", fail=True)

    def test_damaged_identifier_is_not_displayed(self):
        with closing(sqlite3.connect(store.location(self.root))) as db:
            db.execute("UPDATE sources SET revision='corrupt-private-field', content=?", (b"!",))
            db.commit()
        error = call(self.root, "validate", fail=True)["error"]
        self.assertNotIn("corrupt-private-field", error)
        self.assertIn("unknown", error)
