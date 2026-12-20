"""Historical views of a correction and the original citation contract."""

from datetime import datetime
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from kaybee import store
from tests.museum import FIXTURES, call, workspace

URL = "https://museum.example/bulletin"
CORRECTION = b"Correction for Friday. Case 4 will be uncovered at noon."
NOON = "2026-05-08T12:00:00-07:00"
START = "2026-05-08T00:00:00-07:00"
END = "2026-05-09T00:00:00-07:00"


class Revisions(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.root = self.folder / "museum"
        self.initial = call(self.root, "init", "--purpose", "Exhibit plans")
        self.file = self.folder / "bulletin.md"
        self.file.write_bytes(FIXTURES["S2"])

    def receive_on(self, day, key, base, start, **links):
        # Fixture clock only. The public CLI always records the real UTC receipt.
        with store.connection(self.root, write=True) as db:
            with patch("kaybee.store.datetime") as clock:
                clock.now.return_value = datetime.fromisoformat(f"2026-05-{day}T17:00:00+00:00")
                return store.receive(db, self.file.read_bytes(), URL, key, base,
                                     effective_from=start, effective_until=END, **links)

    def test_same_locator_and_effective_cutoff(self):
        first = self.receive_on("02", "one", self.initial["snapshot"], START)
        self.file.write_bytes(CORRECTION)
        second = self.receive_on("05", "two", first["committed_snapshot"], NOON,
                                 predecessor=first["revision"], source_id=first["source_id"])
        item = call(self.root, "passage", "--revision", first["revision"], "--bytes", "0:5",
                    "--base", second["committed_snapshot"], "--effective-at", "2025-01-01T00:00Z")
        standing = item["result"]["standing"]
        self.assertEqual(standing["requested"]["reasons"], ["outside_interval"])
        self.assertEqual(standing["current"]["reasons"], ["superseded"])
        self.file.unlink()
        self.assertEqual(first["source_id"], second["source_id"])
        self.assertNotEqual(first["receipt_id"], second["receipt_id"])
        self.assertEqual(second["sequence"], 2)

        def texts(*args):
            result = call(self.root, "search", "--query", "Friday", *args)["result"]
            return [hit["citation"]["text"].encode() for hit in result["hits"]]

        old = FIXTURES["S2"]
        self.assertEqual(texts("--as-of", "2026-05-03T12:00:00-07:00"), [old])
        self.assertEqual(texts("--through", "1", "--effective-at", NOON), [old])
        self.assertEqual(texts(), [CORRECTION])
        self.assertEqual(texts("--effective-at", "2026-05-08T18:59:59Z"), [old])
        self.assertEqual(texts("--effective-at", "2026-05-08T19:00:00Z"), [CORRECTION])
        self.assertEqual(texts("--effective-at", END), [])
        self.assertCountEqual(texts("--history"), [old, CORRECTION])
        self.assertEqual(call(self.root, "search", "--query", "stays")["result"]["hits"], [])
        for start, end in [(0, 24), (25, 46)]:
            result = call(self.root, "passage", "--revision", first["revision"],
                          "--bytes", f"{start}:{end}")["result"]
            self.assertEqual(result["citation"]["text"].encode(), old[start:end])

    def test_schema_one_refused_unchanged(self):
        db_path = self.root / store.DATABASE
        db = sqlite3.connect(db_path)
        db.execute("PRAGMA user_version = 1")
        db.close()
        before = db_path.read_bytes()
        for op in ["status", "validate", "rebuild"]:
            err = call(self.root, op, "--base", self.initial["snapshot"], fail=True)
            self.assertIn("Unsupported KB schema", err["error"])
        self.assertEqual(db_path.read_bytes(), before)

    def test_copies_branches_retries_and_unknown_time(self):
        def receive(key, base, *options, fail=False):
            return call(self.root, "receive", "--input", self.file, "--origin", URL,
                        "--base", base, "--key", key, *options, fail=fail)

        base = self.initial["snapshot"]
        first = receive("one", base, "--effective-from", "open", "--effective-until", "open")["result"]
        copy = receive("copy", first["committed_snapshot"])["result"]
        self.assertNotEqual(first["source_id"], copy["source_id"])
        self.assertIsNone(copy["derived_from"])
        self.assertEqual(first["source_sha256"], copy["source_sha256"])
        self.file.write_bytes(b"Friday plans from a second notice.")
        retelling = receive("reported", copy["committed_snapshot"],
                            "--derived-from", first["revision"])["result"]
        self.assertEqual(retelling["derived_from"], first["revision"])
        source = first["source_id"]
        links = ("--source-id", source, "--predecessor", first["revision"])
        current = retelling["committed_snapshot"]
        receive("bad", current, "--source-id", copy["source_id"],
                "--predecessor", first["revision"], fail=True)
        receive("bad", current, "--kb-id", "other", fail=True)
        receive("bad", current, "--effective-from", END, "--effective-until", START, fail=True)
        receive("bad", current, "--effective-from", "2026-05-08T12:00", fail=True)
        a = receive("a", current, *links)["result"]
        self.file.write_bytes(CORRECTION)
        b = receive("b", a["committed_snapshot"], *links, "--effective-from", NOON)["result"]
        replay = receive("b", base, *links, "--effective-from", NOON)["result"]
        self.assertTrue(replay["replayed"])
        self.assertEqual(b["receipt_id"], replay["receipt_id"])
        receive("b", base, *links, fail=True)
        receive("b", base, *links, "--effective-from", NOON, "--derived-from", copy["revision"],
                fail=True)
        receive("b", base, *links, "--effective-from", NOON, "--kb-id", "wrong", fail=True)
        info = call(self.root, "receipt", "--key", "b")["result"]
        self.assertEqual(info["committed_snapshot"], b["committed_snapshot"])
        self.assertEqual(info["sequence"], 5)
        opts = ("--query", "Friday", "--source-id", source)
        heads = call(self.root, "search", *opts)["result"]["hits"]
        self.assertCountEqual([h["citation"]["revision"] for h in heads], [a["revision"], b["revision"]])
        view = call(self.root, "search", *opts, "--effective-at", NOON)
        self.assertEqual(len(view["result"]["hits"]), 3)
        self.assertEqual(view["result"]["uncertain_revisions"], 2)
        self.assertTrue(any("uncertain" in w for w in view["warnings"]))
        call(self.root, "search", *opts, "--offset", "1", "--base", current, fail=True)
        call(self.root, "search", *opts, "--through", "1", "--as-of", NOON, fail=True)
