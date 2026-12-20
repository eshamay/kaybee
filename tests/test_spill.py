"""Observe a real rollback journal after interrupting a disposable writer."""

from contextlib import closing
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from kaybee import recovery, store
from kaybee.evidence import Invalid
from tests.museum import ROOT, call, require_workspace, workspace
from tests.test_compatibility import files, inventory


def spill(root, base):
    require_workspace(root.parent)
    if root.name != "spill" or not (root / "owner.txt").is_file():
        raise ValueError("Expected a disposable spill fixture")
    with store.connection(root, write=True) as db:
        db.execute("PRAGMA cache_size=8")
        db.execute("PRAGMA cache_spill=ON")
        first = store.receive(db, b"Uncommitted.", "Log", "pending", base)
        token = first["committed_snapshot"]
        second = store.receive(db, b"Interrupted entry. " * 16000, "Log", "lost", token)
        with (root.parent / "ready").open("x", encoding="ascii") as ready:
            ready.write(token + " " + second["committed_snapshot"])
        sys.stdin.buffer.read()
        raise AssertionError("The parent should interrupt this transaction")


class Spill(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "spill"
        self.path = store.location(self.root)
        self.journal = self.path.with_name(self.path.name + "-journal")
        store.initialize(self.root, "Spill")
        self.note = self.root / "owner.txt"
        self.note.write_bytes(b"Independent notes.\r\n")
        with store.connection(self.root, write=True) as db:
            for key in ("one", "two"):
                store.receive(db, key.encode(), "Register", key, store.metadata(db)["snapshot"])
            self.expected = recovery.describe(db)
        self.original = inventory(self.root, 4)
        self.base = self.expected["snapshot"]
        self.kb_id = self.expected["kb_id"]
        before = files(self.root)
        with subprocess.Popen([sys.executable, "-B", "-m", "tests.test_spill", self.root, self.base],
                              cwd=ROOT, stdin=subprocess.PIPE) as writer:
            try:
                ready = self.root.parent / "ready"
                deadline = time.monotonic() + 15
                while not ready.exists() or ready.stat().st_size < 65:
                    self.assertIsNone(writer.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                tokens = ready.read_text(encoding="ascii").split()
                self.assertNotIn(self.base, tokens)
                self.assertNotEqual(files(self.root)[self.path.name], before[self.path.name])
                self.assertGreater(self.journal.stat().st_size, 512)
                self.assertNotEqual(self.journal.read_bytes()[:8], bytes(8))
            finally:
                writer.kill()
                writer.wait(timeout=10)
        self.assertNotEqual(writer.returncode, 0)
        self.interrupted = files(self.root)
        self.assertNotEqual(before[self.path.name], self.interrupted[self.path.name])
        self.assertEqual(before[self.note.name], self.interrupted[self.note.name])
        # The child is dead. Inspect the untrusted, unrecovered page only as
        # evidence of spill, never to select a valid snapshot.
        uri = self.path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri + "&immutable=1", uri=True)) as db:
            self.pending = db.execute("SELECT snapshot FROM kb").fetchone()[0]
            self.assertIn(self.pending, tokens)
        with closing(sqlite3.connect(uri, uri=True)) as db:
            with self.assertRaises(sqlite3.OperationalError) as failure:
                db.execute("SELECT snapshot FROM kb").fetchone()
            self.assertEqual(failure.exception.sqlite_errorname, "SQLITE_READONLY_ROLLBACK")
        self.assertEqual(files(self.root), self.interrupted)

    def test_reads_and_normal_writes_require_explicit_recovery(self):
        for op in ("status", "validate", "rebuild"):
            with self.subTest(op=op):
                error = call(self.root, op, "--base", self.base, fail=True)
                self.assertIn("journal", error["error"].lower())
                self.assertIn("recover", error["error"].lower())
                self.assertEqual(files(self.root), self.interrupted)
        for write in (False, True):
            with self.assertRaises(store.PendingRecovery):
                with store.connection(self.root, write=write, expected_id=self.kb_id):
                    self.fail("Pending recovery was bypassed")
            self.assertEqual(files(self.root), self.interrupted)

    def test_rehearsal_preserves_interrupted_files(self):
        for kb_id, base in [("0" * 32, self.base), (self.kb_id, self.pending)]:
            with self.assertRaises(Invalid):
                recovery.recover(self.root, expected_id=kb_id, base=base)
            self.assertEqual(files(self.root), self.interrupted)
        with patch.object(recovery.os, "access", return_value=False):
            with self.assertRaises(Invalid):
                recovery.recover(self.root, expected_id=self.kb_id, base=self.base)
        self.assertEqual(files(self.root), self.interrupted)

    def test_missing_expectations_refused(self):
        for key, kb_id, base in [("id", None, self.base), ("base", self.kb_id, None)]:
            with self.subTest(missing=key):
                copy = self.root.parent / key
                shutil.copytree(self.root, copy)
                with self.assertRaises(Invalid):
                    recovery.recover(copy, expected_id=kb_id, base=base)
                self.assertEqual(files(copy), self.interrupted)

    def test_recover_disposable_copy_to_exact_prefix(self):
        copy = self.root.parent / "copy"
        shutil.copytree(self.root, copy)
        self.assertEqual(files(copy), self.interrupted)
        result = recovery.recover(copy, expected_id=self.kb_id, base=self.base)
        self.assertEqual(result, self.expected)
        self.assertEqual(inventory(copy, 4), self.original)
        self.assertFalse((copy / self.journal.name).exists())
        self.assertEqual((copy / self.note.name).read_bytes(), b"Independent notes.\r\n")
        report = call(copy, "validate", "--base", self.base)
        self.assertEqual(report["result"]["inventory"], result["inventory"])
        for key in ("pending", "lost"):
            call(copy, "receipt", "--key", key, fail=True)
        self.assertEqual(files(self.root), self.interrupted)


if __name__ == "__main__":
    spill(Path(sys.argv[1]), sys.argv[2])
