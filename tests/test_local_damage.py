"""Independent damage, commit and interruption checks on disposable local stores."""

from contextlib import closing
import fcntl
import multiprocessing
import os
import sqlite3
import unittest
from unittest.mock import patch

from kaybee.local import Invalid, gate, query, recovery, store
from tests.test_local_gate import addition
from tests.test_local_recovery import GUIDE, OLD, Profile, REFUSED, TARGET, records
from tests.test_local_store import approve, inventory


def interrupt(root, copies, key):
    """Exit during SQL COMMIT execution, after spilling uncommitted pages."""
    insert = store._insert

    def spill(db, *args):
        db.execute("PRAGMA cache_size=2")
        db.execute("PRAGMA cache_spill=ON")
        insert(db, *args)

    def commit(db):
        active = False

        def trace(sql):
            nonlocal active
            active = sql.strip().upper() == "COMMIT"

        def progress():
            if active:
                os._exit(71)
            return 0

        db.set_trace_callback(trace)
        db.set_progress_handler(progress, 1)
        db.execute("COMMIT")

    with gate.locked(root, "add", clock=lambda: 100, protect=recovery.Vault(copies).backup) as session:
        with patch.object(store, "_insert", spill), patch.object(store, "_commit", commit):
            session.submit(key)


@unittest.skipUnless(TARGET, "K1 requires the pinned Mac runtime")
class Damage(Profile, unittest.TestCase):
    def test_damaged_schema_page_requires_good_snapshot(self):
        self.seed()
        current, saved = self.state()
        expected = records(current)
        path = current.root / store.DATABASE
        # Page one has a 100-byte database header, then a b-tree type byte.
        with path.open("r+b") as file:
            file.seek(100)
            self.assertIn(file.read(1), (b"\x05", b"\x0d"))
            file.seek(100)
            file.write(b"\xff")
        before = inventory(current.root)
        self.read("status", fail=True)
        with self.assertRaises(REFUSED), self.owner() as session:
            self.vault.repair(session, self.parent / "bad-page")
        with self.assertRaises(REFUSED), self.owner() as session:
            self.vault.backup(session)
        self.assertEqual(self.state()[1]["last"], saved["last"])
        restored = self.restore()
        self.assertEqual(records(restored), expected)
        self.assertEqual(inventory(current.root), before)

    def test_repair_only_verified_projections_in_new_clones(self):
        first, _ = self.seed()
        current, _ = self.state()
        expected = records(current)
        path = current.root / store.DATABASE
        healthy = path.read_bytes()
        faults = (
            "DELETE FROM positions WHERE ordinal=0",
            "UPDATE windows SET heading='Other'",
            "UPDATE windows SET ordinal=7 WHERE ordinal=0",
            "UPDATE positions SET term='changed' WHERE term='garden'",
            "DELETE FROM edges",
        )
        for i, statement in enumerate(faults):
            with self.subTest(statement=statement):
                # Independent cases start from the same healthy fixture.
                path.write_bytes(healthy)
                with closing(sqlite3.connect(path)) as db:
                    self.assertGreater(db.execute(statement).rowcount, 0)
                    db.commit()
                bad = inventory(current.root)
                self.read("status", fail=True)
                with self.assertRaises(REFUSED):
                    self.add(addition("other", b"Another report"))
                with self.owner() as session:
                    dest = self.parent / f"repair-{i}"
                    clone = self.vault.repair(session, dest)
                    with self.assertRaises(REFUSED):
                        self.vault.repair(session, dest)
                self.assertEqual(clone.root, dest)
                self.assertEqual(records(clone), expected)
                snap = query.view(clone)
                quote = query.cite(snap, first["revision"], 0, len(OLD))
                self.assertEqual(quote["text"].encode(), OLD)
                page = query.search(snap, "garden Sunday")
                self.assertEqual([h["sequence"] for h in page["hits"]], [2, 1])
                self.assertFalse(query.search(snap, "Monday")["hits"])
                self.assertEqual(self.state()[0], current)
                self.assertEqual(inventory(current.root), bad)

    def test_primary_damage_refuses_repair_and_backup(self):
        self.seed()
        current, saved = self.state()
        path = current.root / store.DATABASE
        healthy = path.read_bytes()
        for i, statement in enumerate((
                "UPDATE originals SET raw=x'41' WHERE rowid=1",
                "UPDATE events SET key='other' WHERE sequence=1",
                "UPDATE events SET payload='[]' WHERE sequence=2",
                "UPDATE events SET tip='broken' WHERE sequence=1")):
            with self.subTest(statement=statement):
                path.write_bytes(healthy)
                with closing(sqlite3.connect(path)) as db:
                    self.assertEqual(db.execute(statement).rowcount, 1)
                    db.commit()
                before = inventory(current.root)
                with self.assertRaises(REFUSED):
                    query.view(current)
                with self.assertRaises(REFUSED), self.owner() as session:
                    self.vault.repair(session, self.parent / f"invalid-{i}")
                with self.assertRaises(REFUSED):
                    self.add(addition("other", b"Another report"))
                self.assertEqual(inventory(current.root), before)
        with self.assertRaises(REFUSED), self.owner() as session:
            self.vault.backup(session)
        self.assertEqual(self.state()[1]["last"], saved["last"])
        self.assertEqual(inventory(current.root), before)

    def test_omitted_seeks_with_intact_enumeration(self):
        self.seed()
        current, saved = self.state()
        snap = query.view(current)
        expected = records(current)
        before = inventory(current.root)
        for method in ("_lookup", "_seek", "_original", "_reverse"):
            with self.subTest(method=method), patch.object(store, method, return_value=[]) as seek:
                with self.assertRaises(Invalid):
                    query.search(snap, "garden")
                with self.assertRaises(Invalid):
                    store.apply(current, current.tip, "new", addition("Other", b"Extra"), guard=approve)
                with self.assertRaises(REFUSED), self.owner() as session:
                    self.vault.backup(session)
                self.assertTrue(seek.called)
                self.assertEqual(self.state()[1]["last"], saved["last"])
                self.assertEqual(records(current), expected)
                self.assertEqual(inventory(current.root), before)
        with patch.object(query, "_page", return_value=[]), self.assertRaises(Invalid):
            query.search(snap, "garden")
        with patch.object(query, "_page", return_value=[(1, 2, 0, 0, 6)]), self.assertRaises(Invalid):
            query.search(snap, "missing")
        self.assertEqual(records(current), expected)

    def test_sqlite_page_limit_and_failed_final_validation(self):
        self.seed()
        current, _ = self.state()
        before = records(current)
        insert = store._insert

        def full(db, *args):
            pages, = db.execute("PRAGMA page_count").fetchone()
            db.execute(f"PRAGMA max_page_count={pages}")
            insert(db, *args)

        def damage(db, *args):
            insert(db, *args)
            db.execute("DELETE FROM positions WHERE ordinal=0")

        for failure, error in ((full, sqlite3.OperationalError), (damage, Invalid)):
            with self.subTest(failure=failure.__name__):
                key = self.grant(addition("Paper", b"row " * 4096))
                with patch.object(store, "_insert", failure), self.owner("add") as session:
                    with self.assertRaises(error) as raised:
                        session.submit(key)
                if failure is full:
                    self.assertEqual(raised.exception.sqlite_errorcode, sqlite3.SQLITE_FULL)
                self.read("status", fail=True)
                with self.owner("receipt") as session:
                    self.assertEqual(session.reconcile(), "absent")
                self.assertEqual(records(current), before)
                self.assertEqual(self.read("status")["cutoff"], 2)

    def test_simulated_sync_error_and_lost_acknowledgment(self):
        self.seed()
        current, _ = self.state()
        before = records(current)
        key = self.grant(addition("Paper", b"New report."))

        def during_sync(db):
            error = sqlite3.OperationalError("Simulated sync failure")
            error.sqlite_errorcode = sqlite3.SQLITE_IOERR_FSYNC
            raise error

        def after_commit(db):
            db.commit()
            raise OSError("No acknowledgement")

        for cut, outcome in ((during_sync, "absent"), (after_commit, "committed")):
            with self.subTest(cut=cut.__name__):
                with self.owner("add") as session, patch.object(store, "_commit", cut):
                    with self.assertRaises(store.Pending):
                        session.submit(key)
                self.read("receipt", handle=key, fail=True)
                with self.owner("receipt") as session:
                    self.assertEqual(session.reconcile(), outcome)
                rows = records(current)
                if outcome == "absent":
                    self.assertEqual(rows, before)
                else:
                    self.assertEqual(rows["events"][:-1], before["events"])
                    self.assertEqual(rows["events"][-1][1], key)
                    self.assertEqual(self.read("receipt", handle=key)["receipt"]["sequence"], 3)
                    self.assertEqual(self.state()[1]["last"]["cutoff"], 3)

    def test_unlock_before_guard_and_stale_request(self):
        key = self.grant(addition("Hours", OLD))
        current, _ = self.state()
        before = records(current)
        insert = store._insert
        with self.owner("add") as session:
            def unlock(db, *args):
                insert(db, *args)
                fcntl.flock(session.lock, fcntl.LOCK_UN)
            with patch.object(store, "_insert", unlock), self.assertRaises(REFUSED):
                session.submit(key)
        with self.owner("receipt") as session:
            self.assertEqual(session.reconcile(), "absent")
        self.assertEqual(records(current), before)
        self.add(addition("Map", GUIDE))
        with self.owner("add") as session, self.assertRaises(Invalid):
            session.submit(key)
        self.assertEqual(len(records(current)["events"]), 1)

    def test_hot_journal_from_active_commit_and_interrupted_clones(self):
        self.seed()
        current, _ = self.state()
        before = records(current)
        key = self.grant(addition("Paper", b"row " * 4096))
        worker = multiprocessing.get_context("spawn").Process(
            target=interrupt, args=(self.root, self.copies, key))
        worker.start()
        worker.join(30)
        if worker.is_alive():
            worker.kill()
            worker.join()
            self.fail("Commit hook timed out")
        self.assertEqual(worker.exitcode, 71)
        journal = current.root / (store.DATABASE + "-journal")
        self.assertGreater(journal.stat().st_size, 512)
        self.assertEqual(journal.read_bytes()[:8], bytes.fromhex("d9d505f920a163d7"))
        original = inventory(current.root)
        self.read("status", fail=True)
        with self.assertRaises(REFUSED):
            query.view(current)
        with self.owner("receipt") as session:
            with self.assertRaises(REFUSED):
                session.reconcile()
        rollback = recovery._rollback
        # These are exterior recovery cuts, not claims about a pager write.
        for i in (0, 1):
            def stop(path):
                if i:
                    rollback(path)
                raise OSError("Stop clone recovery")
            with self.owner("receipt") as session, patch.object(recovery, "_rollback", stop):
                with self.assertRaises(OSError):
                    recovery.recover_journal(session, self.parent / f"cut-{i}")
            self.assertEqual(inventory(current.root), original)
        with self.owner("receipt") as session:
            clone = recovery.recover_journal(session, self.parent / "diagnosis")
            self.assertEqual(session.state["pending"]["key"], key)
        self.assertEqual(records(clone), before)
        self.assertEqual(query.view(clone).cutoff, 2)
        self.read("status", fail=True)
        self.assertEqual(inventory(current.root), original)
