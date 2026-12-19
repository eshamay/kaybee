"""CLI search must keep the original refusal order within one read snapshot."""

from hashlib import sha256
from pathlib import Path
import unittest
from unittest.mock import patch

from kaybee import __main__ as cli, integrity, store
from kaybee.evidence import Invalid
from tests.museum import workspace


class SearchIntegrity(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "kb"
        self.parser = cli.parser()
        self.notes = ["Café north.", "Café south.", "Café lamps."]
        store.initialize(self.root, "Maps")
        with store.connection(self.root, write=True) as db:
            self.base = store.metadata(db)["snapshot"]
            for note in self.notes:
                row = store.receive(db, note.encode(), "Map", note, self.base)
                self.base = row["committed_snapshot"]

    def search(self, query, *flags):
        return cli.run(self.parser.parse_args(
            ["search", "--kb", str(self.root), "--query", query, *flags]))

    def damage(self, sql):
        with store.connection(self.root, write=True) as db:
            db.execute(sql)

    def test_hits_misses_and_continuations(self):
        for query in ("café", "absent"):
            with patch.object(integrity, "inventory", wraps=integrity.inventory) as audit:
                response = self.search(query, "--limit", "2", "--base", self.base)
                self.assertEqual([c.kwargs["full"] for c in audit.call_args_list], [True])
            self.assertEqual(response["snapshot"], self.base)
            self.assertEqual(response["result"]["eligible_revisions"], 3)
            self.assertEqual(response["coverage"]["sources"], 3)
            self.assertTrue(response["coverage"]["index_healthy"])
            if query == "absent":
                self.assertFalse(response["truncated"])
                self.assertEqual(response["result"]["hits"], [])
                continue
            self.assertTrue(response["truncated"])
            self.assertEqual(response["result"]["next_offset"], 2)
            last = self.search(query, "--offset", "2", "--limit", "2", "--base", self.base)
            self.assertTrue(last["truncated"])
            self.assertIsNone(last["result"]["next_offset"])
            hits = response["result"]["hits"] + last["result"]["hits"]
            self.assertEqual(hits, self.search(query)["result"]["hits"])
            self.assertEqual([hit["sequence"] for hit in hits], [1, 2, 3])
            for note, hit in zip(self.notes, hits):
                cite = hit["citation"]
                self.assertEqual(cite["text"], note)
                self.assertEqual((cite["start"], cite["end"]), (0, len(note.encode())))
                self.assertEqual(cite["sha256"], sha256(note.encode()).hexdigest())
                self.assertEqual(cite["sha256"], cite["source_sha256"])

    def test_byte_damage_on_excluded_source_and_miss(self):
        self.damage("UPDATE sources SET content=x'00' WHERE sequence=3")
        with self.assertRaisesRegex(Invalid, "Stored source digest mismatch"):
            self.search("absent", "--through", "1")
        with store.connection(self.root) as db:
            with self.assertRaisesRegex(Invalid, "Stored source digest mismatch"):
                store.search(db, "absent", 1, 0, through=1)
        with self.assertRaisesRegex(Invalid, "Stored source digest mismatch"):
            self.search("absent", "--as-of", "bad")

    def test_multiple_faults(self):
        self.damage("UPDATE sources SET content=x'00' WHERE sequence=3")
        with self.assertRaisesRegex(Invalid, "Limit must"):
            self.search("!!!", "--limit", "0")
        with self.assertRaisesRegex(Invalid, "distinct search words"):
            self.search("!!!")
        self.damage("DELETE FROM index_state")
        with self.assertRaisesRegex(Invalid, "Degraded search index"):
            self.search("!!!", "--limit", "0")
        with self.assertRaisesRegex(Invalid, "Continuation needs"):
            self.search("absent", "--offset", "1")
        with self.assertRaisesRegex(Invalid, "Snapshot changed"):
            self.search("absent", "--base", "stale")
        self.damage("UPDATE sources SET origin='different' WHERE sequence=1")
        for flags in ([], ["--base", "stale"], ["--offset", "1"]):
            with self.assertRaisesRegex(Invalid, "Durable inventory mismatch"):
                self.search("absent", *flags)
        with self.assertRaisesRegex(Invalid, "Unexpected KB identity"):
            self.search("absent", "--kb-id", "other")

    def test_metadata_damage_precedes_byte_damage(self):
        self.damage("UPDATE sources SET content=x'00', origin='changed'")
        with self.assertRaisesRegex(Invalid, "Durable inventory mismatch"):
            self.search("absent")
