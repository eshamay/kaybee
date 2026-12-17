"""Reopen museum evidence through the CLI, including independent interventions."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from kaybee import store
from kaybee.evidence import Invalid
from tests.gallery import build, claim, commit, EARLY, FIXTURE, LATE, NOON, probe
from tests.museum import call


class Gallery(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name).resolve()
        self.root = self.folder / "gallery"

    def read(self, op, *opts):
        return call(self.root, op, "--scope", "visit", *opts)["result"]

    def test_matched_searches_and_qualifications(self):
        for assisted in (False, True):
            root = self.folder / str(assisted)
            receipts, _, _ = build(root, assisted)
            before = call(root, "status")["snapshot"]
            for i, (question, rewrite) in enumerate(FIXTURE["questions"]):
                cutoff = LATE if i == 3 else EARLY
                hits, _ = probe(root, receipts, assisted, question, rewrite, cutoff)
                required = ({"S1", "S2", "S3", "S4"}, {"S4", "S5", "Copy"}, {"S2", "S3"},
                            {"S2", "S2b"}, {"S4"}, {"Hall", "Ship"})[i]
                self.assertTrue(required <= set(hits), (question, hits))
                if cutoff == EARLY:
                    self.assertNotIn("S2b", hits)
            self.assertEqual(call(root, "status")["snapshot"], before)

    def test_correction_changes_exact_guide_premises(self):
        receipts, _, _ = build(self.root, True)

        def at(cutoff, when=NOON):
            result = self.read("investigate", "--query", "Case", "--rewrite", "tour",
                               "--as-of", cutoff, "--effective-at", when)
            return {c["id"]: c for c in result["assertions"]["items"]}, result["references"]

        old, refs = at(EARLY)
        self.assertEqual(refs["opening"]["citation"]["text"], "North Hall opens Friday.")
        self.assertEqual(refs["o-S2"]["citation"]["text"], "Case 4 stays covered.")
        self.assertEqual(old["J1"]["support"], ["C1", "C2"])
        self.assertEqual(old["J1"]["counter"], ["C3"])
        self.assertTrue(old["C1"]["effective_uncertain"])
        self.assertFalse(old["J1"]["stale"])
        self.assertNotIn("C2b", old)
        self.assertEqual(at(LATE, "2026-05-08T18:59:59Z")[0], old)
        current, refs = at(LATE)
        self.assertNotIn("C2", current)
        self.assertEqual(current["C2b"]["previous"], "C2")
        self.assertEqual(current["J1"]["missing"], ["C2"])
        self.assertTrue(current["J1"]["stale"])
        self.assertTrue(refs["o-S2"]["excluded"])
        self.assertFalse(current["J1"]["traversable"])
        self.assertEqual(call(self.root, "record", "--id", "C2")["result"]["record"]["value"],
                         "covered")
        # External fixture map only. No document is saved in the collection.
        guides = {"G1": {"J1"}, "unrelated": {"C3"}}
        impact = call(self.root, "impact", "--revision", receipts["S2"]["revision"])["result"]
        self.assertIsNone(impact["next_offset"])
        affected = {r["id"] for r in impact["items"] if r["type"] == "claim"}
        self.assertEqual(affected, {"C2", "J1"})
        self.assertEqual([g for g, refs in guides.items() if affected & refs], ["G1"])
        self.assertIn("dated visitor", self.read("issues")["items"][0]["text"])
        self.assertEqual(at(EARLY)[0], old)

    def test_identities_and_lineage(self):
        build(self.root, True)
        opts = ["--alias", "North Hall"]
        self.assertTrue(self.read("resolve", *opts)["ambiguous"])
        choice = dict(type="pick", id="choice", alias="North Hall", scope="visit",
                      subject="exhibit", text="Use the gallery for visits.", basis="Exhibit register")
        with self.assertRaises(Invalid):
            commit(self.root, "agent", [choice], "2026-05-06T00:00Z")
        commit(self.root, "human", [choice], "2026-05-06T00:00Z", owner=True)
        self.assertTrue(self.read("resolve", *opts, "--as-of", LATE)["ambiguous"])
        self.assertTrue(call(self.root, "resolve", *opts)["result"]["ambiguous"])
        resolved = self.read("resolve", *opts)
        self.assertEqual(resolved["selected"], "exhibit")
        self.assertEqual({c["id"] for c in resolved["items"]}, {"exhibit", "vessel"})
        forged = claim("invented", "case", "in", "An unsupported join", ["o-S3"],
                       target="North Hall")
        with self.assertRaises(Invalid):
            commit(self.root, "invent", [forged], "2026-05-06T01:00Z")
        result = call(self.root, "origins", "--observation", "o-S4", "--observation", "o-Copy",
                      "--observation", "o-S5", "--observation", "o-S3")["result"]
        self.assertEqual(result["documented_origins"], 1)
        self.assertEqual(result["unknown"], ["o-S3"])
        for key in ("o-S5", "o-Copy"):
            self.assertEqual(result["derivations"][key], ["o-S4"])

    def test_missing_placement_and_unsupported_bridge(self):
        build(self.root, True, "missing")
        result = self.read("related", "--subject", "bowl")
        self.assertEqual(result["edges"], [])
        self.assertIn("placement", [x["id"] for x in self.read("issues")["items"]])
        blocked = self.read("related", "--subject", "case")
        self.assertEqual(blocked["edges"], [])
        self.assertEqual(blocked["blocked"][0]["reason"], "proposal")
        with self.assertRaises(Invalid):
            commit(self.root, "remembered", [
                claim("guess", "bowl", "in", "Unsupported", ["o-S3"], target="case")
            ], "2026-05-06T01:00Z")

    def test_contrary_citations_survive_unrelated_decision(self):
        build(self.root, True, "witnesses")

        def conflict():
            result = self.read("issues", "--effective-at", NOON)
            sides = [x for x in result["items"] if x["type"] == "conflict"]
            self.assertEqual(len(sides), 1)
            self.assertEqual(set(result["claims"]), {"East", "West"})
            return {x["citation"]["text"] for x in result["references"].values()}

        expected = {row[2] for row in FIXTURE["branches"]["witnesses"]}
        self.assertEqual(conflict(), expected)
        commit(self.root, "route", [dict(type="decision", id="route", scope="visit",
                                         text="Start outside.", basis="Meeting point")],
               "2026-05-09T00:00Z", owner=True)
        self.assertEqual(conflict(), expected)
        self.assertFalse(self.read("issues", "--as-of", LATE)["claims"])

    def test_unlinked_addition_and_pinned_coverage(self):
        receipts, _, _ = build(self.root, True, "unlinked")
        rev = receipts["Log"]["revision"]
        initial = call(self.root, "coverage", "--scope", "visit", "--limit", "1")
        self.assertTrue(initial["truncated"])
        call(self.root, "coverage", "--scope", "visit", "--offset", "1", fail=True)
        rows = self.read("coverage", "--base", initial["snapshot"], "--offset", "1")["items"]
        self.assertEqual(rows[-1]["revision"], rev)
        self.assertEqual(rows[-1]["uninspected"], [[0, 23]])
        self.assertEqual(call(self.root, "impact", "--revision", rev)["result"]["total"], 0)
        early = self.read("coverage", "--through", "8")["items"]
        row, = [r for r in early if r["revision"] == receipts["S2"]["revision"]]
        self.assertEqual(row["inspected"], [[25, 46]])
        self.assertEqual(row["uninspected"], [[0, 25]])
        self.assertEqual(self.read("investigate", "--query", "Amber")["passages"]
                         ["literal"]["hits"][0]["citation"]["revision"], rev)
        with store.connection(self.root) as db:
            self.assertEqual(store.metadata(db)["snapshot"], initial["snapshot"])
