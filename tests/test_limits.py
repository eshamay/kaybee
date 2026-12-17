"""Clock rollback and response limits on disposable collections."""

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from kaybee import actions, integrity, store
from kaybee.evidence import Invalid


class InquiryLimits(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "collection"
        store.initialize(self.root, "Evidence limits")

    def invoke(self, operation, *args, fail=False):
        process = subprocess.run(
            [sys.executable, "-B", "-m", "kaybee", operation, "--kb", self.root, "--json", *args],
            capture_output=True, timeout=15)
        if fail:
            self.assertEqual(process.returncode, 1)
            self.assertEqual(process.stdout, b"")
            return json.loads(process.stderr)
        self.assertEqual(process.returncode, 0, process.stderr)
        self.assertLessEqual(len(process.stdout), 65536)
        return json.loads(process.stdout)

    def apply(self, db, key, changes):
        base = store.metadata(db)["snapshot"]
        proposal = actions.propose(db, key, base, changes)
        return actions.apply(db, key, base, changes, proposal["digest"])

    def test_large_expansion_leaves_exact_ids_for_follow_up(self):
        with store.connection(self.root, write=True) as db:
            text = b"Contents" + b"." * 79992
            receipt = store.receive(db, text, "Register", "first", store.metadata(db)["snapshot"])
            subjects = [dict(type="subject", id=rid, scope="tour", name=name,
                             description=name, aliases=[])
                        for rid, name in (("a", "Bowl"), ("b", "Case"))]
            observations = [dict(type="observation", id=f"span{i}",
                                 citation=store.passage(db, receipt["revision"], i, i + 4000)["citation"])
                            for i in range(0, len(text), 4000)]
            support = [r["id"] for r in observations]
            claim = dict(type="claim", id="location-1", claim="location", scope="tour",
                         subject="a", predicate="in", target="b", kind="report",
                         text="Placement report", support=support)
            event = self.apply(db, "review", [*subjects, *observations, claim])
        for op, extra in [("related", ()), ("investigate", ("--query", "Contents"))]:
            reply = self.invoke(op, "--scope", "tour", "--subject", "a", "--limit", "1", *extra)
            self.assertTrue(reply["truncated"])
            result = reply["result"]
            self.assertNotIn("references", result)
            self.assertEqual(result["omitted_references"], len(observations))
            first = result["edges"][0] if op == "related" else result["assertions"]["items"][0]
            self.assertEqual(first["support"], support)
            record = self.invoke("record", "--id", support[0], "--base", reply["snapshot"])["result"]
            self.assertEqual(record["record"], observations[0])
            self.assertEqual(record["action"], {k: event[k] for k in ("key", "recorded", "route")})

    def test_compact_byte_limit_counts_utf8_and_rejects_oversized_page(self):
        rows = [dict(type="subject", id=f"s{i}", scope="map", name="Place",
                     description=f"Candidate {i}", aliases=["é" * 250 + str(n) for n in range(31)])
                for i in range(5)]
        with store.connection(self.root, write=True) as db:
            self.apply(db, "names", rows)
        failed = self.invoke("resolve", "--alias", "Place", "--limit", "5", fail=True)
        self.assertIn("byte limit", failed["error"])
        first = self.invoke("resolve", "--alias", "Place", "--limit", "4")
        self.assertEqual(first["result"]["items"], rows[:4])
        self.assertTrue(first["truncated"])
        last = self.invoke("resolve", "--alias", "Place", "--limit", "4", "--offset", "4",
                           "--base", first["snapshot"])
        self.assertEqual(last["result"]["items"], rows[4:])

    def test_single_record_must_fit_for_follow_up(self):
        row = dict(type="subject", id="point", scope="map", name="Place",
                   description="Harbor", aliases=["é" * 250 + str(n) for n in range(121)])
        with store.connection(self.root, write=True) as db:
            before = dict(store.metadata(db))
            with self.assertRaises(Invalid):
                self.apply(db, "oversized", [row])
            self.assertEqual(dict(store.metadata(db)), before)
            row["aliases"] = row["aliases"][:115]
            self.apply(db, "smaller", [row])
        self.assertEqual(self.invoke("record", "--id", "point")["result"]["record"], row)

    def test_backdated_receipts_and_actions_leave_snapshot_intact(self):
        row = dict(type="subject", id="one", scope="map", name="Bay", description="Inlet", aliases=[])
        with store.connection(self.root, write=True) as db, patch("kaybee.store.datetime") as source, \
                patch("kaybee.actions.datetime") as event:
            source.now.return_value = datetime(2026, 5, 4, tzinfo=timezone.utc)
            store.receive(db, b"Inlet.", "Map", "original", store.metadata(db)["snapshot"])
            before = dict(store.metadata(db))
            event.now.return_value = datetime(2026, 5, 3, tzinfo=timezone.utc)
            with self.assertRaisesRegex(Invalid, "clock"):
                self.apply(db, "subject", [row])
            self.assertEqual(dict(store.metadata(db)), before)
            event.now.return_value = datetime(2026, 5, 6, tzinfo=timezone.utc)
            self.apply(db, "subject", [row])
            saved = dict(store.metadata(db))
            event.now.return_value = source.now.return_value = datetime(2026, 5, 5, tzinfo=timezone.utc)
            with self.assertRaisesRegex(Invalid, "clock"):
                store.receive(db, b"More.", "Map", "later", saved["snapshot"])
            with self.assertRaisesRegex(Invalid, "clock"):
                self.apply(db, "other", [dict(row, id="two")])
        with store.connection(self.root) as db:
            self.assertEqual(dict(store.metadata(db)), saved)
            self.assertEqual(actions.records(db), {"one": row})
            self.assertEqual(db.execute("SELECT count(*) FROM sources").fetchone()[0], 1)
            self.assertEqual(actions.records(db, as_of="2026-05-05T00:00Z"), {})
            integrity.validate(db)
