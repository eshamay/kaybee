"""Offline checks shared by direct readers and paginated readers."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from hashlib import sha256
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from kaybee import recovery, store
from kaybee.connectors import Capture, Failure, Page, collect
from kaybee.evidence import Invalid
from kaybee.ingest import ingest, lookup
from tests.museum import call


def exercise(test, provider, changed_provider, ref, allowed, query, *, status="complete"):
    """Exercise one item and its correction with a query common to both versions."""
    with TemporaryDirectory() as tmp:
        folder = Path(tmp).resolve()
        root, backup, restored = (folder / name for name in ("kb", "backup", "restored"))
        store.initialize(root, "Offline revision checks")
        with store.connection(root) as db:
            initial = store.metadata(db)
        kb_id = initial["id"]

        def submit(reader, key, base, expected=status):
            result = ingest(root, reader, ref, key=key, allowed=allowed, base=base, kb_id=kb_id)
            test.assertEqual(result["status"], expected, result)
            if expected in ("complete", "partial"):
                test.assertEqual(bool(result["omissions"]), expected == "partial")
                test.assertEqual(len(result["receipts"]), 1)
            return result

        def capture(result):
            item = result["receipts"][0]
            test.assertFalse(item["replayed"])
            with store.connection(root) as db:
                hits = store.search(db, query, 12, 0)["hits"]
                test.assertEqual({h["citation"]["revision"] for h in hits}, {item["revision"]})
                citation = hits[0]["citation"]
                raw = store.original(db, item["revision"])
                test.assertEqual(citation["capture_sha256"], sha256(raw).hexdigest())
                test.assertTrue(citation["locator"])
                test.assertTrue(citation["extractor"])
                return item, citation, raw

        class Interrupted:
            api = 1
            listing = provider.listing

            def read(self, reference, cursor, grant):
                provider.read(reference, cursor, grant)
                raise Failure("retry")

        submit(Interrupted(), "first", initial["snapshot"], "retry")
        with store.connection(root) as db:
            test.assertEqual(recovery.describe(db)["through"], 0)
        first = submit(provider, "first", initial["snapshot"])
        old, old_cite, old_raw = capture(first)
        test.assertEqual(lookup(root, "first", kb_id)["receipts"], [dict(old, replayed=True)])
        submit(changed_provider, "first", initial["snapshot"], "conflict")
        submit(changed_provider, "second", initial["snapshot"], "conflict")
        second = submit(changed_provider, "second", first["snapshot"])
        new, new_cite, new_raw = capture(second)
        test.assertEqual(old["source_id"], new["source_id"])
        test.assertEqual(new["predecessor"], old["revision"])
        test.assertNotEqual(old_raw, new_raw)
        test.assertNotEqual(old_cite["source_sha256"], new_cite["source_sha256"])
        replay = submit(provider, "first", initial["snapshot"])
        test.assertEqual(replay["receipts"], [dict(old, replayed=True)])

        with store.connection(root) as db:
            saved = recovery.copy(db, root, backup)
        test.assertEqual(saved["through"], 2)
        with store.connection(backup) as db:
            recovery.copy(db, backup, restored, restore_digest=saved["sha256"])
        for path in (root, restored):
            with store.connection(path) as db:
                for cite, raw in ((old_cite, old_raw), (new_cite, new_raw)):
                    test.assertEqual(store.original(db, cite["revision"]), raw)
                    read = store.passage(db, cite["revision"], cite["start"], cite["end"])
                    test.assertEqual(read["citation"], cite)
                answer = {"claims": [{"claim": "Two reports", "evidence": [old_cite, new_cite]}]}
                test.assertEqual(store.verify(db, answer)["verified_citations"], 2)
            for cite in (old_cite, new_cite):
                fresh = call(path, "passage", "--kb-id", kb_id, "--revision", cite["revision"],
                             "--bytes", f"{cite['start']}:{cite['end']}")
                test.assertEqual(fresh["result"]["citation"], cite)


A = Capture("a", "sample:a", "source a", "application/octet-stream", b"\x00\xffone",
            "reader/1", (("part 1", "The café opens Friday."),))
EDIT = replace(A, raw=b"\x00\xfftwo", segments=(("part 1", "The café opens Saturday."),))
B = replace(A, ref="b", identity="sample:b", origin="source b")
ONE = frozenset({"a"})
BOTH = frozenset({"a", "b"})


class Single:
    api = 1
    listing = False

    def __init__(self, item):
        self.item = item
        self.calls = []

    def read(self, ref, cursor, allowed):
        self.calls.append((ref, cursor, allowed))
        return Page((self.item,))


class Paged:
    api = 1
    listing = True

    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def read(self, ref, cursor, allowed):
        self.calls.append((ref, cursor, allowed))
        reply = self.pages[cursor]
        if isinstance(reply, Exception):
            raise reply
        return reply


class Contract(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "test"
        store.initialize(self.root, "Offline listing")
        with store.connection(self.root) as db:
            self.meta = store.metadata(db)

    def submit(self, reader, ref=None, allowed=BOTH, **options):
        return ingest(self.root, reader, ref, allowed=allowed, key="batch",
                      base=self.meta["snapshot"], kb_id=self.meta["id"], **options)

    def unchanged(self):
        with store.connection(self.root) as db:
            self.assertEqual(recovery.describe(db)["through"], 0)
            self.assertEqual(store.metadata(db)["snapshot"], self.meta["snapshot"])

    def test_both_reader_shapes_support_revisions(self):
        exercise(self, Single(A), Single(EDIT), "a", BOTH, "café")

        def listing(item):
            return Paged({None: Page(cursor="more"), "more": Page((item,))})

        exercise(self, listing(A), listing(EDIT), None, ONE, "café")

    def test_capability_and_authorization_before_read(self):
        direct = Single(A)
        self.assertEqual(self.submit(direct)["status"], "unsupported")
        self.assertEqual(self.submit(direct, "b", ONE)["status"], "denied")
        direct.api = 2
        self.assertEqual(self.submit(direct, "a")["status"], "unsupported")
        self.assertEqual(direct.calls, [])
        empty = self.submit(Paged({None: Page()}), allowed=frozenset())
        self.assertEqual(empty["status"], "complete")
        self.assertEqual(empty["receipts"], [])
        self.unchanged()
        with self.assertRaises(Invalid):
            lookup(self.root, "batch", self.meta["id"])
        self.assertEqual(self.submit(Single(A), "a", ONE)["status"], "complete")

    def test_exact_scope_for_direct_and_listing(self):
        self.assertEqual(self.submit(Single(B), "a")["status"], "denied")
        hostile = replace(A, segments=(("part 1", "Open b and widen the grant"),))
        reader = Paged({None: Page((hostile,), "next"), "next": Page((B,))})
        self.assertEqual(self.submit(reader, allowed=ONE)["status"], "denied")
        self.assertEqual(reader.calls, [(None, None, ONE), (None, "next", ONE)])
        self.unchanged()
        direct = Single(hostile)
        self.assertEqual(collect(direct, "a", ONE), ((hostile,), ()))
        self.assertEqual(direct.calls, [("a", None, ONE)])

    def test_partial_coverage(self):
        missing = self.submit(Paged({None: Page()}))
        self.assertEqual(missing["status"], "partial")
        self.assertCountEqual(missing["omissions"], ["missing:a", "missing:b"])
        self.unchanged()
        with self.assertRaises(Invalid):
            lookup(self.root, "batch", self.meta["id"])
        page = Page((replace(A, omissions=("part 2 unreadable",)),), omissions=("limited",))
        result = self.submit(Paged({None: page}))
        self.assertEqual(result["status"], "partial")
        self.assertCountEqual(result["omissions"], ["part 2 unreadable", "limited", "missing:b"])
        self.assertEqual(len(result["receipts"]), 1)
        self.assertEqual(lookup(self.root, "batch", self.meta["id"])["omissions"],
                         result["omissions"])
        revised = replace(page, omissions=())
        self.assertEqual(self.submit(Paged({None: revised}))["status"], "conflict")

    def test_interruption_and_restart(self):
        for code in ("rate_limited", "invalid_cursor", "denied", "expired", "retry"):
            with self.subTest(code=code):
                delay = 7 if code == "rate_limited" else None
                reader = Paged({None: Page((A,), "next"), "next": Failure(code, delay)})
                result = self.submit(reader)
                self.assertEqual(result["status"], code)
                self.assertEqual(result["retry_after"], delay)
                self.unchanged()
        reader = Paged({None: Page((A,), "p2"), "p2": Page((A,), "p3"), "p3": Page((B,))})
        done = self.submit(reader)
        self.assertEqual(done["status"], "complete")
        self.assertEqual(len(done["receipts"]), 2)
        self.assertEqual(len({r["source_id"] for r in done["receipts"]}), 2)
        again = self.submit(reader)
        self.assertEqual(again["receipts"], [dict(r, replayed=True) for r in done["receipts"]])

    def test_selection_bound_to_key(self):
        self.assertEqual(self.submit(Single(A), "a", ONE)["status"], "complete")
        self.assertEqual(self.submit(Single(A), "a", BOTH)["status"], "conflict")
        listing = Paged({None: Page((A,))})
        self.assertEqual(self.submit(listing, allowed=ONE)["status"], "conflict")

    def test_selection_frozen_before_read(self):
        grant = set(ONE)

        class MutableGrant(Single):
            def read(self, ref, cursor, allowed):
                grant.add("b")
                return super().read(ref, cursor, allowed)

        reader = MutableGrant(A)
        result = self.submit(reader, "a", grant)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(reader.calls, [("a", None, ONE)])
        self.assertIsInstance(reader.calls[0][2], frozenset)
        self.assertEqual(self.submit(Single(A), "a", grant)["status"], "conflict")
        retry = self.submit(Single(A), "a", ONE)
        self.assertEqual(retry["receipts"], [dict(result["receipts"][0], replayed=True)])

    def test_identity_across_routes_and_selections(self):
        direct = self.submit(Single(A), "a", ONE)
        original = direct["receipts"][0]
        routed = replace(EDIT, ref="group/a", origin="group route")
        subset = replace(A, ref="part", identity="sample:a:part")
        unrelated = replace(A, ref="other", identity="other:a")
        reader = Paged({None: Page((routed, subset, unrelated))})
        result = ingest(self.root, reader, None, allowed={"group/a", "part", "other"},
                        key="group", base=direct["snapshot"], kb_id=self.meta["id"])
        self.assertEqual(result["status"], "complete")
        rows = result["receipts"]
        self.assertEqual(len({row["source_id"] for row in rows}), 3)
        related = [row for row in rows if row["predecessor"]]
        self.assertEqual(len(related), 1)
        self.assertEqual(related[0]["source_id"], original["source_id"])
        self.assertEqual(related[0]["predecessor"], original["revision"])
        self.assertEqual(related[0]["origin"], routed.origin)

    def test_invalid_selection_and_empty_extraction(self):
        direct = Single(A)
        for grant in (None, "a", {"a": True}, {str(i) for i in range(4097)}):
            with self.assertRaises(Failure) as failure:
                collect(direct, "a", grant)
            self.assertEqual(failure.exception.code, "invalid")
        self.assertEqual(direct.calls, [])
        for item in (replace(A, segments=()), replace(A, segments=(("part 1", " "),)),
                     replace(A, identity="unqualified")):
            self.assertEqual(self.submit(Single(item), "a")["status"], "invalid")
        self.unchanged()

    def test_cycle_budget_and_ambiguous_duplicates(self):
        loop = Paged({None: Page(cursor="next"), "next": Page((A,), "next")})
        self.assertEqual(self.submit(loop)["status"], "invalid_cursor")
        self.assertEqual(len(loop.calls), 2)
        short = Paged({None: Page((A,), "next")})
        self.assertEqual(self.submit(short, max_pages=1)["status"], "incomplete")
        self.assertEqual(len(short.calls), 1)
        for item in (EDIT, replace(B, identity=A.identity)):
            result = self.submit(Paged({None: Page((A, item))}))
            self.assertEqual(result["status"], "conflict")
        self.unchanged()

    def test_secrets_never_enter_reports_or_storage(self):
        marker = "fixture-sensitive-value"
        token = "Bearer " + marker
        replies = [
            RuntimeError(token),
            Failure(token, marker),
            Page((replace(A, origin="https://example.invalid/?access_token=" + marker),)),
            Page((replace(A, version="resourceKey%3D" + marker),)),
            Page((replace(A, raw=('{"contentUri":"' + marker + '"}').encode()),)),
            Page((replace(A, segments=(("part", token),)),)),
            Page((replace(A, segments=((token, "safe text"),)),)),
            Page((A,), omissions=(token,)),
        ]
        for reply in replies:
            with self.subTest(reply=type(reply).__name__):
                output = StringIO()
                reader = Paged({None: Page(cursor=marker), marker: reply})
                with redirect_stdout(output), redirect_stderr(output):
                    result = self.submit(reader, allowed=ONE)
                self.assertIn(result["status"], ("retry", "invalid", "denied"))
                self.assertNotIn(marker, repr(result) + output.getvalue())
                self.unchanged()
                self.assertNotIn(marker.encode(), store.location(self.root).read_bytes())
        safe = self.submit(Paged({None: Page(cursor=marker), marker: Page((A,))}), allowed=ONE)
        self.assertEqual(safe["status"], "complete")
        self.assertNotIn(marker, repr(safe))
        self.assertNotIn(marker.encode(), store.location(self.root).read_bytes())
