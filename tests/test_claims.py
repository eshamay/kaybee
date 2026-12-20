"""Exercise assertion rules independently of action serialization."""

import unittest

from kaybee import claims
from kaybee.evidence import Invalid


START = "2026-05-08T00:00-07:00"
NOON = "2026-05-08T12:00-07:00"
END = "2026-05-09T00:00-07:00"


class Claims(unittest.TestCase):
    def setUp(self):
        self.records = {name: dict(type="subject", id=name, scope="museum")
                        for name in ("bowl", "case", "gallery")}
        self.records["ship"] = dict(type="subject", id="ship", scope="port")
        self.selected = {}
        for name in ("x", "y", "z"):
            self.records[name] = dict(type="observation", id=name, citation={"revision": name})
            self.selected[name] = False

    def add(self, rid, **options):
        change = dict(type="claim", id=rid, claim=rid, scope="museum", subject="bowl",
                      predicate="in", text="Placement report", kind="report", support=["x"])
        change.update(options)
        claims.validate(None, self.records, change)
        self.records[rid] = change

    def view(self, when=None):
        return claims.project(self.records, self.selected, when)

    def test_reject_bad_premises_endpoints_and_shapes(self):
        self.add("hypothesis", kind="proposal", support=[], target="gallery")
        self.add("observation-only", claim="placement", target="case")
        for bad in (
                dict(target="missing"), dict(subject="North Hall"), dict(target="ship"),
                dict(target="x"), dict(target="case", value="something"),
                dict(unit="degrees"), dict(single=True), dict(single=1, value="42"),
                dict(kind="decision"), dict(approved=True), dict(counter="x"), dict(context=[{}]),
                dict(support=[]), dict(support=[], counter=["x"]), dict(support=["case"]),
                dict(support=["self"]), dict(context=["future"]), dict(counter=["x"]),
                dict(support=["placement"]), dict(kind="inference", reason="Thus"),
                dict(kind="inference", support=["observation-only"]),
                dict(kind="interpretation", support=["hypothesis"]),
                dict(kind="interpretation", subject="ship", scope="port", support=["observation-only"]),
                dict(previous="observation-only", reason="Update"), dict(claim="placement"),
                dict(claim="placement", previous="observation-only"),
                dict(effective_from=NOON, effective_until=NOON), dict(effective_from="2026-05-08")):
            with self.subTest(bad=bad), self.assertRaises(Invalid):
                self.add("self", **bad)

    def test_effective_date_and_revision_projection(self):
        self.add("first", effective_from=START, effective_until=END)
        self.add("second", claim="first", previous="first", reason="Revised plan",
                 effective_from=NOON, effective_until=END)
        self.assertEqual(list(self.view()), ["second"])
        self.assertEqual(list(self.view("2026-05-08T18:59Z")), ["first"])
        self.assertEqual(list(self.view("2026-05-08T19:00Z")), ["second"])
        self.assertEqual(self.view(END), {})
        with self.assertRaises(Invalid):
            self.add("third", claim="first", previous="first", reason="Wrong head")
        self.add("third", claim="first", previous="second", reason="Uncertain start",
                 effective_until=END)
        self.assertEqual(list(self.view(NOON)), ["second", "third"])
        self.assertFalse(self.view(NOON)["second"]["effective_uncertain"])
        self.assertTrue(self.view(NOON)["third"]["effective_uncertain"])
        self.add("fourth", claim="first", previous="third", reason="Earlier clarification",
                 effective_from="open", effective_until=NOON)
        self.assertEqual(list(self.view(START)), ["fourth"])
        self.assertEqual(list(self.view(NOON)), ["second", "third"])

    def test_stale_propagation_across_roles_and_derivation(self):
        self.records["y"]["derived_from"] = "x"
        self.add("p", support=["y"], target="case")
        self.add("q", support=["z"], counter=["p"])
        self.add("r", support=["z"], context=["q"])
        self.add("s", kind="inference", support=["r"], reason="Conditional", target="case")
        self.assertTrue(self.view()["s"]["traversable"])
        del self.selected["x"]
        result = self.view()
        for rid, missing in zip("pqrs", ("y", "p", "q", "r")):
            self.assertEqual(result[rid]["missing"], [missing])
            self.assertTrue(result[rid]["stale"])
            self.assertFalse(result[rid]["traversable"])
        blocked = claims.related(result, "bowl", "outgoing", 2, 8)
        self.assertEqual(blocked["edges"], [])
        self.assertEqual([item["reason"] for item in blocked["blocked"]], ["stale", "stale"])
        self.selected["x"] = False
        self.add("p2", claim="p", previous="p", reason="New account", support=["z"])
        self.assertEqual(self.view()["q"]["missing"], ["p"])
        self.assertEqual(self.view()["q"]["missing_reasons"], {"p": ["superseded"]})
        self.assertTrue(self.view()["s"]["stale"])
        self.assertFalse(self.view()["p2"]["stale"])

    def test_conflicting_accounts_unknown_dates_and_unmatched_units(self):
        def measured(rid, value, unit, start, end):
            self.add(rid, predicate="temperature", single=True, value=value, unit=unit,
                     text="Measured temperature", effective_from=start, effective_until=end)

        measured("a", "10", "C", START, NOON)
        measured("b", "15", "C", NOON, END)
        self.assertEqual(claims.conflicts(self.view()), [])
        measured("c", "20", "C", NOON, END)
        measured("d", "68", "F", NOON, END)
        measured("e", "15", "C", None, END)
        flags = claims.conflicts(self.view(NOON))
        self.assertEqual({(x["left"], x["right"]): x["type"] for x in flags}, {
            ("b", "c"): "conflict", ("b", "d"): "incomparable", ("c", "d"): "incomparable",
            ("c", "e"): "uncertain", ("d", "e"): "incomparable"})
        self.assertEqual(len(self.view(NOON)), 4)

    def test_conflict_keeps_source_uncertainty_separate_from_asserted_interval(self):
        for ref, value in (("x", "covered"), ("y", "uncovered")):
            self.add("state" + ref, predicate="state", value=value, single=True, support=[ref],
                     effective_from=NOON, effective_until=END)
        self.selected["x"] = True
        flag, = claims.conflicts(self.view(NOON))
        self.assertEqual(flag["type"], "conflict")
        self.assertTrue(flag["premise_time_uncertain"])
        self.assertFalse(flag["stale"])
        del self.selected["y"]
        flagged, = claims.conflicts(self.view(NOON))
        self.assertEqual(flagged, dict(flag, stale=True))

    def test_traverse_cycles_once_and_stop_at_unsupported_links(self):
        self.add("a", target="case")
        self.add("b", predicate="contains", subject="case", target="bowl")
        self.add("c", subject="case", target="gallery", kind="proposal", support=[])
        self.add("d", subject="gallery", target="bowl")
        view = self.view()
        forward = claims.related(view, "bowl", "outgoing", 8, 8)
        self.assertEqual([(e["id"], e["hop"]) for e in forward["edges"]], [("a", 1), ("b", 2)])
        self.assertEqual(forward["blocked"], [{"id": "c", "reason": "proposal", "missing": []}])
        self.assertFalse(forward["truncated"])
        reverse = claims.related(view, "case", "incoming", 1, 8)
        self.assertEqual(reverse["edges"], [dict(view["a"], direction="incoming", hop=1)])
        self.assertTrue(reverse["truncated"])
        self.assertEqual(reverse["omitted"]["depth"], 2)
        both = claims.related(view, "bowl", "both", 2, 1)
        self.assertTrue(both["truncated"])
        self.assertEqual(both["omitted"]["limit"], 3)
        for bad in [("reverse", 2, 8), ("outgoing", 0, 8), ("incoming", 1, 0)]:
            with self.assertRaises(Invalid):
                claims.related(view, "case", *bad)
