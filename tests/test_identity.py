"""Scoped candidates, provenance and inspection boundaries in disposable stores."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from kaybee import identity, store
from kaybee.connectors import Capture, Page
from kaybee.evidence import Invalid
from kaybee.ingest import ingest


class Identity(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "identity"
        store.initialize(self.root, "Field notes")
        self.records = {}

    def add(self, record):
        with store.connection(self.root) as db:
            identity.validate(db, self.records, record)
        self.records[record["id"]] = record

    def receive(self, key, text, parent=None):
        with store.connection(self.root, write=True) as db:
            data = text.encode()
            row = store.receive(db, data, "Register", key, store.metadata(db)["snapshot"],
                                derived_from=parent)
            return store.passage(db, row["revision"], 0, len(data))["citation"]

    def test_pick_preserves_alternatives_and_scope(self):
        first = dict(type="subject", id="pier", scope="map", name="Café", aliases=["Dock"],
                     description="East dock")
        self.add(first)
        self.add(dict(first, id="boat", name="Boat", aliases=["CAFÉ"], description="Ferry"))
        self.add(dict(first, id="vendor", scope="orders"))
        self.assertTrue(identity.resolve(self.records, " cafe\u0301 ", "map")["ambiguous"])
        self.assertEqual(identity.resolve(self.records, "Boat", "map")["selected"], "boat")
        self.assertEqual(identity.resolve(self.records, "Café", "orders")["selected"], "vendor")
        pick = dict(type="pick", id="one", alias="Café", scope="map", subject="pier",
                    text="Walking route", basis="Land map")
        self.assertRaises(Invalid, self.add, dict(pick, subject="vendor"))
        self.assertRaises(Invalid, self.add, dict(pick, alias="Dock"))
        self.add(pick)
        chosen = identity.resolve(self.records, "CAFÉ", "map")
        self.assertEqual(chosen["selected"], "pier")
        self.assertEqual(len(chosen["candidates"]), 2)
        self.assertTrue(identity.resolve(self.records, "Café")["ambiguous"])
        self.assertEqual(identity.resolve(self.records, "boat", "map")["selected"], "boat")
        self.assertIsNone(identity.resolve(self.records, "boat", "orders")["selected"])
        for collision in [dict(id="Cafe\u0301"), dict(id="new", aliases=[" PIER "]),
                          dict(id="other", name="Pier", scope="orders")]:
            with self.subTest(collision=collision):
                self.assertRaises(Invalid, self.add, {**first, **collision})
        self.assertEqual(identity.resolve(self.records, "Café", "map")["selected"], "pier")

    def test_group_is_per_observation_and_derivation_is_transitive(self):
        first = self.receive("source", "Ice. Fog.")
        with store.connection(self.root) as db:
            ice = store.passage(db, first["revision"], 0, 4)["citation"]
            fog = store.passage(db, first["revision"], 5, 9)["citation"]
        self.add(dict(type="observation", id="a", citation=ice, group="north", basis="Log N"))
        self.add(dict(type="observation", id="b", citation=fog, group="south", basis="Log S"))
        copy = self.receive("copy", ice["text"], first["revision"])
        other = self.receive("other", ice["text"])
        retelling = self.receive("story", "Cold.", copy["revision"])
        self.add(dict(type="observation", id="c", citation=copy, derived_from="a"))
        self.add(dict(type="observation", id="d", citation=other))
        self.add(dict(type="observation", id="e", citation=retelling, derived_from="c"))
        result = identity.origins(self.records, ["a", "b", "c", "d", "e"])
        self.assertEqual(result["groups"], ["north", "south"])
        self.assertEqual(result["unknown"], ["d"])
        self.assertEqual(result["derivations"]["e"], ["c", "a"])

    def test_malformed_or_contradictory_lineage(self):
        first = self.receive("source", "Cloudy.")
        other = self.receive("other", "Cloudy.")
        copy = self.receive("copy", "Cloudy.", first["revision"])
        item = dict(type="observation", id="a", citation=other)
        self.add(item)
        self.assertRaises(Invalid, self.add, dict(item, id="b", group="other", basis="x"))
        item = dict(type="observation", id="b", citation=copy)
        for extra in [dict(group="new"), dict(group="new", basis="copy"),
                      dict(derived_from="a"), dict(derived_from="b"),
                      dict(citation=dict(copy, text="Changed.")), dict(approved=True)]:
            with self.subTest(extra=extra):
                self.assertRaises(Invalid, self.add, {**item, **extra})
        self.add(item)
        self.assertEqual(identity.origins(self.records, ["b"])["unknown"], ["b"])

    def test_inspection_is_explicit_scoped_and_bound_to_revision(self):
        first = self.receive("one", "0123456789")
        second = self.receive("two", "0123456789")
        self.add(dict(type="observation", id="one", citation=first))
        self.add(dict(type="review", id="two", scope="fish", citation=first))
        with store.connection(self.root) as db:
            for start, end in [(3, 6), (1, 4), (6, 7), (8, 9)]:
                cite = store.passage(db, first["revision"], start, end)["citation"]
                self.add(dict(type="review", id=str(start), scope="birds", citation=cite))
            rows = identity.coverage(db, self.records, "birds", [first["revision"], second["revision"]])
            self.assertEqual(rows[0]["inspected"], [[1, 7], [8, 9]])
            self.assertEqual(rows[0]["uninspected"], [[0, 1], [7, 8], [9, 10]])
            self.assertEqual(rows[1]["uninspected"], [[0, 10]])
            self.assertEqual(identity.coverage(db, self.records, "birds", []), [])

    def test_native_segments_exclude_artificial_separators_and_show_omissions(self):
        class Reader:
            api = 1
            listing = False

            def read(self, ref, cursor, allowed):
                item = Capture(ref, "sample:log", "Log", "text/plain", b"original", "log/1",
                               (("row 1", "é"), ("row 2", "Sleet.")), omissions=("row 3",))
                return Page((item,), omissions=("summary",))

        with store.connection(self.root) as db:
            meta = store.metadata(db)
        result = ingest(self.root, Reader(), "log", allowed={"log"}, key="weather",
                        base=meta["snapshot"], kb_id=meta["id"])
        revision = result["receipts"][0]["revision"]
        with store.connection(self.root) as db:
            cite = store.passage(db, revision, 0, 2)["citation"]
            review = dict(type="review", id="r", scope="winter", citation=cite)
            self.assertRaises(Invalid, self.add, dict(review, citation=dict(cite, locator="row 2")))
            self.assertRaises(Invalid, self.add, dict(review, citation=dict(cite, end=1)))
            self.assertRaises(Invalid, self.add, dict(review, citation=dict(cite, start=False)))
            self.assertRaises(Invalid, self.add, dict(review, citation=dict(cite, version=False)))
            self.add(review)
            row, = identity.coverage(db, self.records, "winter", [revision])
            self.assertEqual(row["inspected"], [[0, 2]])
            self.assertEqual(row["uninspected"], [[4, 10]])
            self.assertEqual(row["omissions"], ["row 3"])
            self.assertIn("summary", row["batch_omissions"])
