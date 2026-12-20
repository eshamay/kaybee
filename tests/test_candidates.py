"""Opt-in receipt matching and preservation of independent source identities."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
import unittest
from unittest.mock import patch

from kaybee import candidates, connectors, store
from kaybee.ingest import ingest
from kaybee.pdf import PDF
from kaybee.validation import Invalid
from tests.museum import call, workspace
from tests.test_connectors import A, B, Paged, Single
from tests.test_pdf import bulletin


class Candidates(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "kb"
        self.path = self.root.parent / "notice.md"
        store.initialize(self.root, "Exhibition schedule")
        with store.connection(self.root) as db:
            self.info = store.metadata(db)
        self.base = self.info["snapshot"]

    def receive(self, key, base, *args, fail=False):
        return call(self.root, "receive", "--origin", "Notice", "--key", key, "--base", base,
                    "--input", self.path, "--check-candidates", *args, fail=fail)

    def test_correction_requires_choice_and_leaves_one_head(self):
        self.path.write_bytes(b"Friday")
        first = self.receive("one", self.base)
        revision = first["result"]["revision"]
        current = first["snapshot"]
        self.path.write_bytes(b"Monday")
        refused = self.receive("two", current, fail=True)
        self.assertIn("--separate", refused["error"])
        self.assertIn("--predecessor", refused["error"])
        page = call(self.root, "lookup", "--base", current, "--origin", "Notice")["result"]
        row, = page["matches"]
        self.assertEqual(row["matched_by"], ["origin"])
        self.assertEqual(row["revision"], revision)
        self.assertTrue(row["head"])
        args = ("--predecessor", revision, "--source-id", row["source_id"])
        self.receive("two", current, *args, "--separate", fail=True)
        second = self.receive("two", current, *args)
        self.assertEqual(second["result"]["candidates"], page)
        self.assertTrue(any("matching" in warning for warning in second["warnings"]))
        self.assertEqual(second["result"]["sequence"], 2)
        self.assertEqual(second["result"]["source_id"], row["source_id"])
        self.receive("branch", second["snapshot"], *args, fail=True)
        call(self.root, "lookup", "--base", current, "--origin", "Notice", fail=True)
        latest = call(self.root, "search", "--query", "Friday Monday")["result"]
        self.assertEqual([h["citation"]["text"] for h in latest["hits"]], ["Monday"])
        retry = self.receive("two", current, *args)["result"]
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["receipt_id"], second["result"]["receipt_id"])

    def test_lookup_history_and_bounded_prior_results(self):
        data = b"Archive"
        self.path.write_bytes(data)
        with store.connection(self.root, write=True) as db:
            first = store.receive(db, data, "Notice", "original", self.base)
            second = store.receive(db, b"New", "Notice", "new", first["committed_snapshot"],
                                   source_id=first["source_id"], predecessor=first["revision"])
            base = second["committed_snapshot"]
            for i in range(11):
                base = store.receive(db, data, "Notice", str(i), base)["committed_snapshot"]
        page = call(self.root, "lookup", "--base", base, "--origin", "Notice", "--offset", "12")
        old, = page["result"]["matches"]
        self.assertEqual(old["revision"], first["revision"])
        self.assertFalse(old["head"])
        self.assertFalse(old["withdrawn"])
        self.assertFalse(page["truncated"])
        copy = self.receive("copy", base, "--separate")
        self.assertTrue(copy["truncated"])
        prior = copy["result"]["candidates"]
        self.assertEqual(len(prior["matches"]), 12)
        self.assertEqual((prior["next_offset"], prior["total"]), (12, 13))

    def test_recheck_after_another_writer_and_allow_separate_copy(self):
        data = b"Friday"
        digest = sha256(data).hexdigest()
        with store.connection(self.root) as db:
            self.assertEqual(candidates.lookup(db, sha256=digest)["total"], 0)
        with store.connection(self.root, write=True) as db:
            first = store.receive(db, data, "Museum", "first", self.base)
        with store.connection(self.root, write=True) as db:
            with self.assertRaisesRegex(Invalid, "Snapshot"):
                store.receive(db, data, "Notice", "second", self.base, separate=True)
            base = first["committed_snapshot"]
            with self.assertRaisesRegex(Invalid, "lookup"):
                store.receive(db, data, "Notice", "second", base, check_candidates=True)
            second = store.receive(db, data, "Notice", "second", base, separate=True)
            match, = second["candidates"]["matches"]
            self.assertEqual(match["matched_by"], ["sha256"])
            self.assertEqual(match["receipt_id"], first["receipt_id"])
            self.assertNotEqual(second["source_id"], first["source_id"])
            self.assertTrue(store.receive(db, data, "Museum", "first", self.base,
                                          check_candidates=True)["replayed"])
            args = dict(origin="Notice", sha256=digest.upper(), limit=1)
            page = candidates.lookup(db, **args)
            self.assertEqual(page["matches"][0]["matched_by"], ["origin", "sha256"])
            self.assertEqual((page["total"], page["remaining"], page["next_offset"]), (2, 1, 1))
            last = candidates.lookup(db, offset=page["next_offset"], **args)
            self.assertEqual(last["matches"], [match])
            self.assertIsNone(last["next_offset"])
            for invalid in ({}, {"origin": " "}, {"sha256": "0" * 63}, {"sha256": "x" * 64},
                            dict(args, offset=-1), dict(args, limit=13)):
                with self.assertRaises(Invalid):
                    candidates.lookup(db, **invalid)

    def test_two_pdf_routes_keep_ranks_and_original_digests(self):
        raw = bulletin(b"Friday")
        path = self.path.with_suffix(".pdf")
        path.write_bytes(raw)
        reader = PDF({"file": path}, lambda _: ["Friday", "Friday"], "synthetic/1")
        remote = reader.capture("link", raw, "Linked report")
        ids = []
        base = self.base
        for provider, ref in ((reader, "file"), (Single(remote), "link")):
            result = ingest(self.root, provider, ref, allowed={ref}, key=ref,
                            base=base, kb_id=self.info["id"])
            self.assertEqual(result["status"], "complete")
            ids.append(result["receipts"][0]["revision"])
            base = result["snapshot"]
        with store.connection(self.root) as db:
            page = candidates.lookup(db, sha256=sha256(raw).hexdigest())
            self.assertEqual([r["revision"] for r in page["matches"]], ids[::-1])
            self.assertTrue(all(r["connected"] for r in page["matches"]))
            extracted = sha256(b"Friday\n\nFriday").hexdigest()
            self.assertEqual(candidates.lookup(db, sha256=extracted)["total"], 0)
            hits = store.search(db, "Friday", 12, 0)["hits"]
            self.assertEqual([h["citation"]["revision"] for h in hits], ids[:1] * 2 + ids[1:] * 2)
            for i, hit in enumerate(hits):
                self.assertEqual(hit["duplicate_of"], [ids[1 - i // 2]])
                self.assertNotIn("duplicate_of", hit["citation"])
            self.assertFalse(any("duplicate_of" in h for h in store.search(db, "Friday", 2, 0)["hits"]))

    def submit(self, item):
        return ingest(self.root, Single(item), "a", allowed={"a"}, key="sample",
                      base=self.base, kb_id=self.info["id"])

    def test_empty_and_invisible_inputs_never_commit(self):
        for text in ("", " \r\n", "\ufeff\u200b\u2066\u00ad", "\u0301\ufe0f", "\u3164\u2800"):
            with self.subTest(text=text):
                self.path.write_bytes(text.encode())
                with self.assertRaisesRegex(Invalid, "searchable text"):
                    store.prepare(self.path, "note", "key")
                with store.connection(self.root, write=True) as db:
                    with self.assertRaisesRegex(Invalid, "searchable text"):
                        store.receive(db, text.encode(), "note", "key", self.base)
                item = replace(A, segments=(("part", text),))
                with self.assertRaises(connectors.Failure) as failure:
                    connectors.validate(item)
                self.assertEqual(failure.exception.detail, "no_searchable_text")
                result = self.submit(item)
                self.assertEqual((result["code"], result["effect"]), ("no_searchable_text", "none"))
        with store.connection(self.root) as db:
            self.assertEqual(store.metadata(db)["snapshot"], self.base)

    def test_visible_unicode_preserves_original_bytes(self):
        text = "\ufeff駅 e\u0301 🦉\r\n"
        data = text.encode()
        self.path.write_bytes(data)
        connected = self.submit(replace(A, segments=(("part", text),)))
        self.assertEqual(connected["status"], "complete")
        with store.connection(self.root, write=True) as db:
            raw = store.prepare(self.path, "note", "key")
            local = store.receive(db, raw, "note", "key", connected["snapshot"])
            for row in (local, connected["receipts"][0]):
                self.assertEqual(store.source(db, row["revision"])["content"], data)
            hits = store.search(db, "駅", 12, 0)["hits"]
            self.assertEqual(len(hits), 2)
            self.assertFalse(any("duplicate_of" in h for h in hits))

    def test_file_capture_and_aggregate_byte_limits(self):
        self.assertEqual(connectors.MAX_BYTES, 33554432)
        data = b"x" * (connectors.MAX_BYTES + 1)
        self.path.write_bytes(data)
        with self.assertRaisesRegex(Invalid, "33554432"):
            store.prepare(self.path, "note", "key")
        with store.connection(self.root, write=True) as db:
            with self.assertRaisesRegex(Invalid, "33554432"):
                store.receive(db, data, "note", "key", self.base)
        result = self.submit(replace(A, raw=data))
        self.assertEqual((result["code"], result["limit"]), ("capture_bytes", 33554432))
        limit = max(map(connectors.capture_size, (A, B)))
        with patch.object(connectors, "MAX_BYTES", limit):
            provider = Paged({None: connectors.Page((A, B))})
            result = ingest(self.root, provider, None, allowed={"a", "b"}, key="both",
                            base=self.base, kb_id=self.info["id"])
            self.assertEqual((result["code"], result["limit"]), ("selection_bytes", limit))
        with store.connection(self.root) as db:
            self.assertEqual(store.metadata(db)["snapshot"], self.base)
