"""Stable continuation on a pinned synthetic collection."""

from datetime import datetime
from itertools import combinations
from pathlib import Path
import unittest
from unittest.mock import patch

from kaybee import __main__ as cli, actions, claims, store
from tests.museum import call, workspace


def subject(name):
    return dict(type="subject", id=name, name=name, description="Point", scope="map", aliases=[])


def claim(n, **fields):
    return dict(type="claim", id=f"r{n}", claim=f"c{n}", subject="hub", scope="map",
                predicate="link", kind="report", support=["log"], text="Log entry.", **fields)


def build(root, rows):
    store.initialize(root, "Station log")
    with store.connection(root, write=True) as db:
        source = store.receive(db, b"Log.", "Register", "source", store.metadata(db)["snapshot"])
        citation = store.passage(db, source["revision"], 0, 4)["citation"]
        changes = [subject("hub"), dict(type="observation", id="log", citation=citation), *rows]
        for start in range(0, len(changes), 256):
            args = (db, f"batch-{start}", store.metadata(db)["snapshot"], changes[start:start+256])
            actions.apply(*args, actions.propose(*args)["digest"])
        return store.metadata(db)["snapshot"]


class Paging(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "map"

    def test_first_page_is_bounded(self):
        rows = [claim(i, single=True, value=str(i)) for i in range(4000)]
        base = build(self.root, rows)
        args = cli.parser().parse_args(["issues", "--kb", str(self.root), "--base", base,
                                       "--scope", "map", "--limit", "2"])
        # Stop an eager implementation before it can allocate millions of pairs.
        count = 0
        original = claims.compare

        def measured(a, b):
            nonlocal count
            count += 1
            if count > 3:
                self.fail("First page continued comparing unrelated pairs")
            return original(a, b)

        with patch.object(claims, "compare", measured):
            result = cli.run(args)["result"]
        self.assertEqual(count, 3)
        self.assertEqual([(r["left"], r["right"]) for r in result["items"]],
                         [("r0", "r1"), ("r0", "r2")])
        self.assertTrue(result["next_cursor"])

    def test_pairs_continue_after_issues(self):
        prefix = dict(type="issue", id="gap", scope="map", affected=[], text="Missing date")
        rows = [claim(i, single=True, value=str(i)) for i in range(7)]
        base = build(self.root, [prefix, *rows])
        args = ["--scope", "map", "--limit", "3", "--base", base]
        page = call(self.root, "issues", *args)["result"]
        self.assertIsNone(page["total"])
        self.assertEqual(page["items"].pop(0)["id"], "gap")
        first_cursor = page["next_cursor"]
        result = []
        while True:
            for pair in page["items"]:
                result.append((pair["left"], pair["right"]))
                self.assertTrue(set(result[-1]) <= page["claims"].keys())
            if page["next_cursor"] is None:
                break
            page = call(self.root, "issues", *args, "--cursor", page["next_cursor"])["result"]
            self.assertLess(len(result), 22)
        self.assertEqual(result, list(combinations((r["id"] for r in rows), 2)))
        self.assertEqual(page["total"], 22)
        self.assertEqual(page["remaining"], 0)
        direct = call(self.root, "issues", *args, "--offset", "3")["result"]
        self.assertEqual([(p["left"], p["right"]) for p in direct["items"]], result[2:5])
        for extra in [("--through", "1"), ("--offset", "1"), ("--scope", "other")]:
            call(self.root, "issues", *args, "--cursor", first_cursor, *extra, fail=True)
        with store.connection(self.root, write=True) as db:
            current = store.receive(db, b"Update.", "Log", "new", base)["committed_snapshot"]
        call(self.root, "issues", "--scope", "map", "--base", current,
             "--cursor", first_cursor, fail=True)

    def test_related_blocked_depth_and_stale(self):
        rows = [subject("port"), subject("bay")]
        for i in range(150):
            row = claim(i, target="port")
            if i in (0, 53, 149):
                row.update(kind="proposal", support=[])
            rows.append(row)
        rows.append(dict(claim(150, target="bay"), subject="port"))
        base = build(self.root, rows)
        args = ["--scope", "map", "--subject", "hub", "--direction", "outgoing",
                "--depth", "1", "--limit", "50"]
        cursor = []
        order, blocked = [], []
        for page in range(3):
            response = call(self.root, "related", *args, "--base", base, *cursor)
            result = response["result"]
            order.extend(result["order"])
            blocked.extend(b["id"] for b in result["blocked"])
            self.assertEqual(len(result["edges"]) + len(result["blocked"]), 50)
            if page < 2:
                self.assertTrue(result["next_cursor"])
                cursor = ["--cursor", result["next_cursor"]]
        self.assertEqual(order, [f"r{i}" for i in range(150)])
        self.assertEqual(blocked, ["r0", "r53", "r149"])
        self.assertEqual(result["omitted"], {"limit": 0, "depth": 1})
        self.assertIsNone(result["next_cursor"])
        self.assertTrue(response["truncated"])
        call(self.root, "related", *args, *cursor, fail=True)
        for flag, changed in [("--depth", "2"), ("--direction", "both"), ("--subject", "port")]:
            call(self.root, "related", *args, "--base", base, *cursor, flag, changed, fail=True)
        with store.connection(self.root, write=True) as db:
            later = store.receive(db, b"More.", "Register", "second", base)["committed_snapshot"]
        for token in (base, later):
            call(self.root, "related", *args, "--base", token, *cursor, fail=True)

    def test_sparse_pages_keep_scan_position(self):
        # The first group has over 8,192 pairs but no conflicts.
        rows = [claim(i, single=True, value="same") for i in range(129)]
        rows.extend(dict(claim(i, single=True, value=str(i)), predicate="other")
                    for i in (129, 130))
        base = build(self.root, rows)
        args = ["--scope", "map", "--base", base]
        first = call(self.root, "issues", *args)
        self.assertTrue(first["truncated"])
        self.assertEqual(first["result"]["items"], [])
        cursor = first["result"]["next_cursor"]
        later = call(self.root, "issues", *args, "--cursor", cursor)
        self.assertFalse(later["truncated"])
        self.assertEqual(later["result"]["total"], 1)
        self.assertEqual(set(later["result"]["claims"]), {"r129", "r130"})
        call(self.root, "issues", *args, "--cursor", cursor + "0", fail=True)

    def test_intervals_and_units_against_exhaustive_comparison(self):
        morning, noon, evening = [f"2026-06-03T{hour}:00Z" for hour in ("09", "12", "18")]
        rows = [dict(claim(i, value=value, unit=unit, single=True), effective_from=start,
                     effective_until=end, predicate=predicate)
                for i, (value, unit, start, end, predicate) in enumerate([
                    ("A", "m", morning, noon, "size"), ("B", "m", noon, evening, "size"),
                    ("A", "m", morning, evening, "size"), ("B", "ft", None, evening, "size"),
                    ("A", "m", morning, evening, "height"), ("b", "m", noon, None, "size"),
                    ("B", "m", morning, evening, "height"), ("A", "ft", None, noon, "height"),
                ])]
        base = build(self.root, rows)
        expected = []
        for predicate in ("size", "height"):
            for a, b in combinations([row for row in rows if row["predicate"] == predicate], 2):
                starts = [row["effective_from"] for row in (a, b)]
                ends = [row["effective_until"] for row in (a, b)]
                lower = [datetime.fromisoformat(s) for s in starts if s]
                upper = [datetime.fromisoformat(s) for s in ends if s]
                if lower and upper and max(lower) >= min(upper):
                    continue
                if a["unit"] != b["unit"]:
                    flag = "incomparable"
                elif a["value"] == b["value"]:
                    continue
                else:
                    flag = "uncertain" if None in starts + ends else "conflict"
                expected.append((a["id"], b["id"], flag))
        observed, extra = [], []
        for _ in range(len(expected) + 1):
            page = call(self.root, "issues", "--scope", "map", "--limit", "2",
                        "--base", base, *extra)["result"]
            observed.extend((row["left"], row["right"], row["type"]) for row in page["items"])
            if not page["next_cursor"]:
                break
            extra = ["--cursor", page["next_cursor"]]
        self.assertEqual(observed, expected)
        self.assertEqual(page["total"], len(expected))
