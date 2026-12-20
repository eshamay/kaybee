"""Backup interruption, writer concurrency and destination failure controls."""

from concurrent.futures import ThreadPoolExecutor
from functools import partial
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from threading import Event
import time
import unittest
from unittest.mock import patch

from kaybee import __main__ as cli, actions, recovery, store
from kaybee.validation import Invalid
from tests.museum import ROOT, call, require_workspace, workspace
from tests.test_compatibility import files, inventory
from tests import test_spill


def pause_copy(folder):
    """Pause only the child that owns a partially copied test database."""
    require_workspace(folder)
    source = folder / "working"
    if not (source / "owner.txt").is_file():
        raise ValueError("Expected the disposable backup fixture")

    def progress(status, remaining, total):
        if status == sqlite3.SQLITE_OK and 0 < remaining <= total // 2:
            with (folder / "copying").open("x", encoding="ascii") as marker:
                marker.write(f"{remaining} {total}")
            sys.stdin.buffer.read()
            raise AssertionError("Expected the parent to interrupt this copy")

    class Paused(sqlite3.Connection):
        def backup(self, target, *args, **kwargs):
            target.execute("PRAGMA cache_size=6")
            super().backup(target, pages=1, progress=progress)

    with (patch.object(sqlite3, "connect", partial(sqlite3.connect, factory=Paused)),
          store.connection(source) as reader):
        recovery.copy(reader, source, folder / "backup")


class InterruptedSource(unittest.TestCase):
    def test_hard_links_cannot_recover_over_the_preserved_copy(self):
        spill = test_spill.Spill()
        self.addCleanup(spill.doCleanups)
        spill.setUp()
        for selected in (spill.path, spill.journal):
            with self.subTest(file=selected.name):
                alias = spill.root.parent / ("alias-" + selected.name)
                alias.mkdir()
                for path in (spill.path, spill.journal):
                    copy = os.link if selected == path else shutil.copyfile
                    copy(path, alias / path.name)
                with self.assertRaises(Invalid):
                    recovery.recover(alias, expected_id=spill.kb_id, base=spill.base)
                self.assertEqual(files(spill.root), spill.interrupted)


class Copies(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.root = self.folder / "working"
        self.dest = self.folder / "backup"
        store.initialize(self.root, "Archive inspection")
        (self.root / "owner.txt").write_bytes(b"Preserve these notes\r\n")
        with store.connection(self.root, write=True) as db:
            self.base = store.receive(db, b"Notice. " * 16000, "notice", "first",
                                      store.metadata(db)["snapshot"])["committed_snapshot"]
        self.before = files(self.root)
        self.original = inventory(self.root, 4)

    def backup(self):
        args = cli.parser().parse_args(["backup", "--kb", str(self.root), "--base", self.base,
                                        "--destination", str(self.dest)])
        return cli.run(args)

    def test_writer_commits_before_destination_audit(self):
        prepared = Event()
        start = Event()
        original = recovery.describe
        source = []

        def writer():
            self.assertTrue(start.wait(timeout=10))
            with store.connection(self.root, write=True) as db:
                changes = [dict(type="subject", id="map", name="Map", description="Visitor map",
                                scope="museum", aliases=[])]
                request = (db, "record", self.base, changes)
                digest = actions.propose(*request)["digest"]
                result = actions.apply(*request, digest)
                prepared.set()
            return result["committed_snapshot"]

        class DuringCopy(sqlite3.Connection):
            def backup(reader, target, *args, **kwargs):
                super().backup(target, *args, **kwargs)
                source.append(reader)
                start.set()
                self.assertTrue(prepared.wait(timeout=10))
                self.assertTrue(reader.in_transaction)

        audits = []

        def audit(reader, **kwargs):
            if source and reader is not source[0]:
                self.assertFalse(source[0].in_transaction, "Still holding the source during target audit")
                audits.append(future.result(timeout=10))
            return original(reader, **kwargs)

        with (ThreadPoolExecutor(max_workers=1) as pool,
              patch.object(sqlite3, "connect", partial(sqlite3.connect, factory=DuringCopy)),
              patch.object(recovery, "describe", side_effect=audit)):
            future = pool.submit(writer)
            response = self.backup()
        self.assertEqual(audits, [future.result()])
        self.assertEqual(response["snapshot"], self.base)
        self.assertEqual(response["result"]["snapshot"], self.base)
        self.assertEqual(inventory(self.dest, 4), self.original)
        self.assertEqual(call(self.root, "status")["snapshot"], future.result())
        self.assertNotEqual(future.result(), self.base)
        call(self.dest, "action", "--key", "record", fail=True)
        self.assertEqual(files(self.root)["owner.txt"], self.before["owner.txt"])
        restored = self.folder / "restored"
        call(self.dest, "restore", "--base", self.base, "--digest", response["result"]["sha256"],
             "--destination", restored)
        self.assertEqual(inventory(restored, 4)["sources"], self.original["sources"])
        self.assertEqual(inventory(restored, 4)["actions"], [])

    def test_link_failure_precedes_copy(self):
        with (patch.object(recovery.os, "link", side_effect=OSError("no link support")),
              patch.object(recovery, "describe", wraps=recovery.describe) as audit):
            with self.assertRaisesRegex(OSError, "no link support"):
                self.backup()
        audit.assert_not_called()
        self.assertFalse((self.dest / store.DATABASE).exists())
        self.assertFalse((self.dest / "manifest.json").exists())
        self.assertEqual(files(self.root), self.before)

    def test_interrupted_copy_cannot_restore(self):
        with subprocess.Popen([sys.executable, "-B", "-m", "tests.test_copy_boundaries", self.folder],
                              cwd=ROOT, stdin=subprocess.PIPE) as child:
            try:
                ready = self.folder / "copying"
                deadline = time.monotonic() + 15
                while not ready.exists() or not ready.stat().st_size:
                    self.assertIsNone(child.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.01)
                remaining, total = map(int, ready.read_text(encoding="ascii").split())
                self.assertGreater(remaining, 0)
                self.assertLess(remaining, total)
                self.assertFalse((self.dest / store.DATABASE).exists())
            finally:
                child.kill()
                child.wait(timeout=10)
        self.assertNotEqual(child.returncode, 0)
        self.assertTrue(any(self.dest.iterdir()))
        self.assertFalse((self.dest / "manifest.json").exists())
        interrupted = files(self.dest)
        restored = self.folder / "restore"
        call(self.dest, "restore", "--base", self.base, "--digest", "0" * 64,
             "--destination", restored, fail=True)
        self.assertFalse(restored.exists())
        self.assertEqual(files(self.dest), interrupted)
        self.assertEqual(files(self.root), self.before)
        self.dest = self.folder / "fresh"
        self.backup()
        self.assertEqual(inventory(self.dest, 4), self.original)

    def test_damage_before_audit_stops_publication(self):
        class Changed(sqlite3.Connection):
            def backup(reader, target, *args, **kwargs):
                super().backup(target, *args, **kwargs)
                target.execute("UPDATE sources SET content=X'00'")
                target.commit()

        with patch.object(sqlite3, "connect", partial(sqlite3.connect, factory=Changed)):
            with self.assertRaisesRegex(Invalid, "digest"):
                self.backup()
        self.assertFalse((self.dest / store.DATABASE).exists())
        self.assertFalse((self.dest / "manifest.json").exists())
        self.assertEqual(files(self.root), self.before)

    def test_late_collision_preserves_the_other_file(self):
        link = os.link
        final = self.dest / store.DATABASE

        def publish(source, destination):
            if destination == final:
                with final.open("xb") as file:
                    file.write(b"Unrelated file")
            return link(source, destination)

        with patch.object(recovery.os, "link", side_effect=publish):
            with self.assertRaises(FileExistsError):
                self.backup()
        self.assertEqual(final.read_bytes(), b"Unrelated file")
        self.assertFalse((self.dest / "manifest.json").exists())
        self.assertEqual(files(self.root), self.before)


if __name__ == "__main__":
    pause_copy(Path(sys.argv[1]))
