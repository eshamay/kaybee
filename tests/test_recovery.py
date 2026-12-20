"""Observe disposable KBs from separate connections and fresh CLI processes."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from kaybee import recovery, store
from tests.museum import ROOT, FIXTURES, call, workspace


def records(root):
    """Independent inventory including bytes, receipt IDs and every durable field."""
    with closing(sqlite3.connect((root / store.DATABASE).as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        rows = db.execute("SELECT * FROM sources ORDER BY sequence").fetchall()
        for row in rows:
            assert hashlib.sha256(row[-1]).hexdigest() == row[-2]
        return db.execute("SELECT * FROM kb").fetchone(), rows


class Recovery(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.root = self.folder / "active"
        self.path = self.root / store.DATABASE
        self.text = self.folder / "input.txt"
        self.text.write_bytes(FIXTURES["S2"] + b"\n\nNorth Hall overflow.")
        self.initial = call(self.root, "init", "--purpose", "Recovery")
        self.note = self.root / "owner.txt"
        self.note.write_bytes(b"Independent writing\r\n")
        self.before = self.owner_files()
        self.addCleanup(self.check_owner)
        self.first = self.receive("first", self.initial["snapshot"])
        self.base = self.first["snapshot"]
        self.backup = self.folder / "backup"
        self.restored = self.folder / "restored"

    def owner_files(self):
        return {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
                for p in self.root.iterdir() if p != self.path}

    def check_owner(self):
        self.assertEqual(self.owner_files(), self.before)

    def receive(self, key, base, *, root=None, fail=False):
        return call(root or self.root, "receive", "--input", self.text, "--origin", "Notice",
                    "--key", key, "--base", base, fail=fail)

    def damage(self, sql, values=()):
        with closing(sqlite3.connect(self.path)) as db:
            db.execute(sql, values)
            db.commit()

    def make_backup(self):
        return call(self.root, "backup", "--base", self.base,
                    "--destination", self.backup)["result"]

    def restore(self, sha, fail=False):
        return call(self.backup, "restore", "--base", self.base, "--digest", sha,
                    "--destination", self.restored, fail=fail)

    def test_swapped_originals_cannot_be_certified(self):
        self.text.write_bytes(b"Changed notice")
        self.base = self.receive("next", self.base)["snapshot"]
        a, b = records(self.root)[1]
        self.damage("UPDATE sources SET content=CASE sequence WHEN 1 THEN ? ELSE ? END", (b[-1], a[-1]))
        before = self.path.read_bytes()
        for flags in ((), ("--primary-only",)):
            call(self.root, "backup", "--base", self.base, "--destination", self.backup, *flags, fail=True)
            self.assertFalse(self.backup.exists())
        call(self.root, "search", "--query", "absent", fail=True)
        self.receive("unrelated", self.base, fail=True)
        self.assertEqual(self.path.read_bytes(), before)

    def test_degraded_search_and_rebuild(self):
        self.base = self.receive("second", self.base)["snapshot"]
        before = records(self.root)
        hits = call(self.root, "search", "--query", "North")["result"]
        revision = self.first["result"]["revision"]
        for sql in [
            "UPDATE index_state SET generation='stale'",
            "UPDATE index_state SET format=99",
            "DELETE FROM search_index WHERE rowid=1",
            "UPDATE passages SET revision='wrong' WHERE id=1",
            "DELETE FROM search_index_data WHERE id>10",
            "DROP TABLE search_index",
            "DROP TABLE passages",
            "DROP TABLE index_state",
        ]:
            with self.subTest(damage=sql):
                self.damage(sql)
                degraded = call(self.root, "status")
                self.assertFalse(degraded["coverage"]["index_healthy"])
                call(self.root, "validate", fail=True)
                call(self.root, "search", "--query", "North", fail=True)
                self.receive("blocked", self.base, fail=True)
                direct = call(self.root, "passage", "--revision", revision, "--bytes", "0:24")
                self.assertEqual(direct["result"]["citation"]["text"], "North Hall opens Friday.")
                self.assertIsNone(direct["coverage"]["passages"])
                call(self.root, "rebuild", "--base", self.initial["snapshot"], fail=True)
                call(self.root, "rebuild", "--base", self.base)
                self.assertEqual(records(self.root), before)
                self.assertEqual(call(self.root, "search", "--query", "North")["result"], hits)
                call(self.root, "validate")

    def test_primary_damage_blocks_writes(self):
        self.damage("UPDATE sources SET content=?", (b"Changed",))
        damaged = self.path.read_bytes()
        self.receive("blocked", self.base, fail=True)
        call(self.root, "validate", fail=True)
        call(self.root, "rebuild", "--base", self.base, fail=True)
        call(self.root, "backup", "--base", self.base, "--destination", self.backup, fail=True)
        self.assertFalse(self.backup.exists())
        self.assertEqual(self.path.read_bytes(), damaged)

    def test_wrong_id_with_valid_digest(self):
        self.damage("UPDATE sources SET source_id='another'")
        call(self.root, "validate", fail=True)
        self.receive("blocked", self.base, fail=True)
        call(self.root, "rebuild", "--base", self.base, fail=True)

    def test_backup_restore_divergence_and_collisions(self):
        original = records(self.root)
        with store.connection(self.root, write=True) as writer:
            writer.execute("UPDATE sources SET content=?", (b"uncommitted",))
            info = self.make_backup()
            writer.rollback()
        sha = info["sha256"]
        self.assertEqual(info["through"], 1)
        self.assertEqual(info["snapshot"], self.base)
        self.assertEqual(info["kb_id"], self.initial["kb_id"])
        self.assertEqual(records(self.backup), original)
        self.assertEqual(hashlib.sha256((self.backup / store.DATABASE).read_bytes()).hexdigest(), sha)
        self.assertFalse((self.backup / self.note.name).exists())
        self.receive("blocked", self.base, root=self.backup, fail=True)
        self.restore("0" * 64, fail=True)
        self.assertFalse(self.restored.exists())
        live = self.receive("later", self.base)["snapshot"]
        advanced = records(self.root)
        recovered = self.restore(sha)["result"]
        token = recovered["restored_snapshot"]
        self.assertEqual(recovered["through"], 1)
        self.assertNotIn(token, [self.base, live])
        self.assertEqual(records(self.restored)[1], original[1])
        self.assertEqual(call(self.restored, "validate")["result"]["inventory"], info["inventory"])
        self.assertEqual(hashlib.sha256((self.restored / store.DATABASE).read_bytes()).hexdigest(),
                         recovered["restored_sha256"])
        self.assertEqual(records(self.root), advanced)
        self.assertEqual(records(self.backup), original)
        call(self.restored, "search", "--query", "Hall", "--offset", "1",
             "--base", self.base, fail=True)
        self.restore(sha, fail=True)
        call(self.root, "backup", "--base", live, "--destination", self.backup, fail=True)
        self.assertEqual(records(self.backup), original)
        branch = self.receive("later", token, root=self.restored)
        self.assertNotEqual(branch["snapshot"], live)
        self.assertNotEqual(branch["result"]["revision"], advanced[1][-1][2])
        call(self.restored, "validate")

    def test_backup_damage_and_redirects(self):
        link = self.folder / "link"
        link.symlink_to(self.root, target_is_directory=True)
        for path in (self.root, self.folder, link / "copy"):
            call(self.root, "backup", "--base", self.base, "--destination", path, fail=True)
        sha = self.make_backup()["sha256"]
        manifest = self.backup / "manifest.json"
        clean = manifest.read_bytes()
        manifest.write_text(json.dumps(dict(json.loads(clean), through=9)))
        self.restore(sha, fail=True)
        manifest.write_bytes(clean)
        with (self.backup / store.DATABASE).open("ab") as changed:
            changed.write(b"extra")
        self.restore(sha, fail=True)
        self.assertFalse(self.restored.exists())

    def test_copy_failure_before_publication(self):
        before = records(self.root)
        with store.connection(self.root) as reader:
            with patch.object(recovery.os, "link", side_effect=OSError("publication failed")):
                with self.assertRaisesRegex(OSError, "publication failed"):
                    recovery.copy(reader, self.root, self.backup)
        self.assertFalse((self.backup / store.DATABASE).exists())
        self.assertEqual(records(self.root), before)
        call(self.backup, "status", fail=True)
        self.backup = self.folder / "retry"
        self.assertEqual(self.make_backup()["snapshot"], self.base)

    def test_busy_and_competing_writes(self):
        with store.connection(self.root, write=True):
            self.assertTrue(self.receive("busy", self.base, fail=True)["retryable"])
        with ThreadPoolExecutor(max_workers=2) as pool:
            def attempt(key):
                return subprocess.run(
                    [sys.executable, "-B", "-m", "kaybee", "receive", "--kb", self.root,
                     "--origin", "Notice", "--input", self.text, "--key", key,
                     "--base", self.base], cwd=ROOT, capture_output=True)
            results = list(pool.map(attempt, ["a", "b"]))
        self.assertCountEqual([r.returncode for r in results], [0, 1])
        error = next(json.loads(r.stderr) for r in results if r.returncode)
        self.assertIn("Snapshot", error["error"])
        self.assertEqual(len(records(self.root)[1]), 2)

    def test_disk_full_rollback(self):
        before = records(self.root)
        with self.assertRaises(sqlite3.OperationalError) as caught:
            with store.connection(self.root, write=True) as db:
                pages = db.execute("PRAGMA page_count").fetchone()[0]
                db.execute(f"PRAGMA max_page_count={pages}")
                store.receive(db, b"x" * 262144, "Large", "large", self.base)
        self.assertEqual(caught.exception.sqlite_errorcode, sqlite3.SQLITE_FULL)
        self.assertEqual(records(self.root), before)
        call(self.root, "validate")
        self.assertEqual(self.receive("large", self.base)["result"]["sequence"], 2)

    def test_exit_at_write_boundaries(self):
        before = records(self.root)
        for step in ["index", "before", "rebuild", "after"]:
            with self.subTest(step=step):
                proc = subprocess.run([sys.executable, "-B", "-m", "tests.interrupt",
                                       self.root, self.text, self.base, step], cwd=ROOT)
                self.assertEqual(proc.returncode, 71)
                observed = records(self.root)
                call(self.root, "validate")
                if step != "after":
                    self.assertEqual(observed, before)
                    call(self.root, "receipt", "--key", "lost", fail=True)
                else:
                    info = call(self.root, "receipt", "--key", "lost")["result"]
                    self.assertEqual(info["sequence"], 2)
                    replay = self.receive("lost", self.base)["result"]
                    self.assertTrue(replay["replayed"])
                    self.assertEqual(replay["receipt_id"], info["receipt_id"])
                    self.assertEqual(records(self.root), observed)
                    self.assertEqual(len(observed[1]), 2)
