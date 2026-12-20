"""Observe SQLite's writer admission and commit boundaries on disposable stores."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
import sqlite3
from threading import Event
from time import sleep
import unittest
from unittest.mock import patch

from kaybee import ingest, store
from kaybee.evidence import Invalid
from tests.museum import workspace
from tests.test_capture_recovery import ITEM, submit


class Contention(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "active"
        store.initialize(self.root, "Contention")
        with store.connection(self.root) as db:
            self.initial = store.metadata(db)

    def append(self, key, *, base=None, ready=None):
        with store.connection(self.root, write=True) as db:
            if base is None:
                base = store.metadata(db)["snapshot"]
            result = store.receive(db, key.encode(), "Queue", key, base)
            if ready:
                ready.set()
        return result

    def test_five_second_reader(self):
        ready = Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            with store.connection(self.root) as db:
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "delete")
                pending = pool.submit(self.append, "one", ready=ready)
                self.assertTrue(ready.wait(5))
                sleep(5)
            landed = pending.result(timeout=5)
        replay = self.append("one", base=self.initial["snapshot"])
        self.assertEqual(landed["receipt_id"], replay["receipt_id"])
        self.assertTrue(replay["replayed"])

    def test_eight_front_bound_and_eight_prebound(self):
        stop = Event()

        def read():
            while not stop.is_set():
                with store.connection(self.root) as db:
                    store.metadata(db)
                sleep(0.005)

        with ThreadPoolExecutor(max_workers=11) as pool:
            readers = [pool.submit(read) for _ in range(3)]
            try:
                results = list(pool.map(self.append, [f"r{i}" for i in range(8)]))
            finally:
                stop.set()
            for reader in readers:
                reader.result()
            self.assertEqual(sorted(item["sequence"] for item in results), list(range(1, 9)))
            with store.connection(self.root) as db:
                base = store.metadata(db)["snapshot"]

            def stale(i):
                try:
                    self.append(f"same{i}", base=base)
                    return True
                except Invalid as error:
                    self.assertIn("Snapshot", str(error))
                    return False

            self.assertEqual(sum(pool.map(stale, range(8))), 1)
        with closing(sqlite3.connect(store.location(self.root))) as db:
            self.assertEqual(db.execute("SELECT count(DISTINCT receipt_key) FROM sources").fetchone()[0], 9)

    def test_expanded_selection_refused_before_writer(self):
        item = replace(ITEM, omissions=(), raw=b"z", segments=(("L", "word"),))
        with patch.object(ingest, "MAX_PREPARED_BYTES", 128), patch.object(ingest, "_write") as write:
            reply = submit(self.root, self.initial["id"], self.initial["snapshot"], "batch", item)
            write.assert_not_called()
        self.assertEqual(reply["code"], "prepared_bytes")
        self.assertEqual(reply["receipts"], [])
        with store.connection(self.root) as db:
            self.assertEqual(store.metadata(db)["snapshot"], self.initial["snapshot"])
