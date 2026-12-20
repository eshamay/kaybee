"""Observe captured evidence from fresh processes and independent SQLite reads."""

from contextlib import closing
from dataclasses import replace
from functools import partial
import hashlib
import multiprocessing
import os
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from kaybee import store
from kaybee.connectors import Capture, Page
from kaybee.evidence import Invalid
from kaybee.ingest import ingest, lookup
from tests.museum import call, workspace


QUOTE = "Café 🌱\r\nSeed count 12."
ITEM = Capture("sample", "fixture:sample", "Cabinet", "application/octet-stream",
               b"\x00\xffsample", "fixture-1", (("leaf-1", QUOTE), ("leaf-3", QUOTE)),
               omissions=("leaf-2",))
OTHER = replace(ITEM, ref="extra", identity="fixture:extra", raw=b"\x01extra",
                segments=(("leaf-4", "Unrelated observation."),), omissions=())


class Batch:
    api = 1
    listing = True

    def __init__(self, items):
        self.items = items

    def read(self, ref, cursor, allowed):
        return Page(self.items)


def submit(root, kb_id, base, key, *items):
    return ingest(root, Batch(items), None, allowed=frozenset(c.ref for c in items),
                  key=key, base=base, kb_id=kb_id)


def inventory(root):
    with closing(sqlite3.connect((root / store.DATABASE).as_uri() + "?mode=ro", uri=True)) as db:
        sources = db.execute("SELECT * FROM sources ORDER BY sequence").fetchall()
        captures = db.execute("SELECT * FROM captures ORDER BY revision").fetchall()
        return sources, captures


def interrupt(root, kb_id, base, after):
    """Exit a spawned writer without returning its response or running cleanup."""
    class Interrupted(sqlite3.Connection):
        def commit(self):
            if not self.total_changes:
                return super().commit()
            if after:
                super().commit()
            os._exit(71)

    with patch.object(sqlite3, "connect", partial(sqlite3.connect, factory=Interrupted)):
        submit(root, kb_id, base, "batch", ITEM, OTHER)


class CaptureRecovery(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.root = self.folder / "active"
        initial = call(self.root, "init", "--purpose", "Evidence recovery")
        self.kb_id = initial["kb_id"]
        self.base = initial["snapshot"]

    def first(self):
        result = submit(self.root, self.kb_id, self.base, "first", ITEM)
        self.assertEqual(result["status"], "partial")
        self.assertIn("leaf-2", result["omissions"])
        return result["receipts"][0]

    def test_incomplete_indexed_batch_never_replays(self):
        saved = submit(self.root, self.kb_id, self.base, "together", OTHER, ITEM)
        self.assertEqual(len(saved["receipts"]), 2)
        before = inventory(self.root)
        path = store.location(self.root)
        raw = path.read_bytes()

        class MissingFirst(sqlite3.Connection):
            def execute(self, sql, params=()):
                if "from captures" in sql.lower() and "operation=?" in sql.replace(" ", "").lower():
                    sql = sql.replace("ORDER BY", "AND ordinal>0 ORDER BY")
                return super().execute(sql, params)

        with patch.object(sqlite3, "connect", partial(sqlite3.connect, factory=MissingFirst)):
            with self.assertRaises(Invalid):
                lookup(self.root, "together", self.kb_id)
            for key in ("together", "fresh"):
                refused = submit(self.root, self.kb_id, saved["snapshot"], key, OTHER, ITEM)
                self.assertEqual((refused["code"], refused["effect"]), ("store", "none"))
        self.assertEqual(inventory(self.root), before)
        self.assertEqual(path.read_bytes(), raw)
        with closing(sqlite3.connect(path)) as db:
            db.execute("UPDATE captures SET ordinal=2 WHERE ordinal=0")
            db.commit()
        damaged = path.read_bytes()
        with self.assertRaises(Invalid):
            lookup(self.root, "together", self.kb_id)
        self.assertEqual(path.read_bytes(), damaged)

    def test_truncated_final_lookup_cannot_report_complete(self):
        a = replace(ITEM, omissions=())
        saved = submit(self.root, self.kb_id, self.base, "both", a, OTHER)
        self.assertEqual(saved["status"], "complete")
        self.assertEqual(len(saved["receipts"]), 2)
        path = store.location(self.root)
        before = path.read_bytes()

        class MissingLast(sqlite3.Connection):
            seeks = 0

            def execute(self, sql, params=()):
                if "from captures" in sql.lower() and "operation=?" in sql.replace(" ", "").lower():
                    self.seeks += 1
                    if self.seeks == 2:
                        sql += " LIMIT 1"
                return super().execute(sql, params)

        with patch.object(sqlite3, "connect", partial(sqlite3.connect, factory=MissingLast)):
            with self.assertRaises(Invalid):
                lookup(self.root, "both", self.kb_id)
        self.assertEqual(path.read_bytes(), before)

    def test_connected_replay_warns_about_degraded_search(self):
        first = self.first()
        with store.connection(self.root, write=True) as db:
            db.execute("DELETE FROM index_state")
        path = store.location(self.root)
        before = path.read_bytes()
        for result in (lookup(self.root, "first", self.kb_id),
                       submit(self.root, self.kb_id, self.base, "first", ITEM)):
            self.assertEqual(result["receipts"], [dict(first, replayed=True)])
            self.assertIn("Degraded search index", " ".join(result.get("warnings", [])))
        self.assertEqual(path.read_bytes(), before)

    def test_schema_two_marker_refused_unchanged(self):
        path = self.root / store.DATABASE
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 4)
            db.execute("PRAGMA user_version = 2")
        before = path.read_bytes()
        self.assertEqual(submit(self.root, self.kb_id, self.base, "first", ITEM)["status"], "invalid")
        for op in ("status", "validate", "rebuild"):
            err = call(self.root, op, "--base", self.base, fail=True)
            self.assertIn("Unsupported KB schema", err["error"])
        self.assertEqual(path.read_bytes(), before)

    def test_batch_commit_boundaries(self):
        for after in (False, True):
            writer = multiprocessing.get_context("spawn").Process(
                target=interrupt, args=(self.root, self.kb_id, self.base, after))
            writer.start()
            writer.join(20)
            if writer.is_alive():
                writer.kill()
                writer.join()
                self.fail("Writer did not reach the commit boundary")
            self.assertEqual(writer.exitcode, 71)
            call(self.root, "validate")
            sources, captures = inventory(self.root)
            if not after:
                self.assertEqual((sources, captures), ([], []))
                self.assertEqual(call(self.root, "status")["snapshot"], self.base)
                with self.assertRaises(Invalid):
                    lookup(self.root, "batch", self.kb_id)
            else:
                self.assertEqual((len(sources), len(captures)), (2, 2))
                landed = lookup(self.root, "batch", self.kb_id)
                self.assertEqual(landed["status"], "partial")
                self.assertEqual(len(landed["receipts"]), 2)
                self.assertEqual({r["committed_snapshot"] for r in landed["receipts"]},
                                 {landed["snapshot"]})
                retry = submit(self.root, self.kb_id, self.base, "batch", ITEM, OTHER)
                self.assertEqual(retry["receipts"], landed["receipts"])
                self.assertTrue(all(r["replayed"] for r in retry["receipts"]))
                self.assertEqual(inventory(self.root), (sources, captures))

    def test_replay_after_correction(self):
        first = self.first()
        changed = replace(ITEM, raw=b"\x00edit", segments=(("leaf-1", "Seed count 14."),),
                          omissions=(), origin="Routed cabinet")
        stale = submit(self.root, self.kb_id, self.base, "edit", changed)
        self.assertEqual(stale["status"], "conflict")
        edit = submit(self.root, self.kb_id, first["committed_snapshot"], "edit", changed)
        self.assertEqual(edit["status"], "complete")
        second = edit["receipts"][0]
        self.assertEqual(second["source_id"], first["source_id"])
        self.assertEqual(second["predecessor"], first["revision"])
        before = inventory(self.root)
        self.assertEqual(self.first(), dict(first, replayed=True))
        for altered in (replace(ITEM, raw=b"\x00other"),
                        replace(ITEM, segments=(("leaf-9", QUOTE), ITEM.segments[1])),
                        replace(ITEM, extractor="fixture-2"), replace(ITEM, omissions=())):
            with self.subTest(altered=altered):
                result = submit(self.root, self.kb_id, edit["snapshot"], "first", altered)
                self.assertEqual(result["status"], "conflict")
        with self.assertRaises(Invalid):
            lookup(self.root, "first", "different")
        self.assertEqual(inventory(self.root), before)

    def test_direct_correction_rejected(self):
        first = self.first()
        before = inventory(self.root)
        with store.connection(self.root, write=True) as db:
            extracted = (QUOTE + "\n\n" + QUOTE).encode()
            with self.assertRaises(Invalid):
                store.receive(db, extracted, ITEM.origin, first["key"], first["committed_snapshot"])
            with self.assertRaises(Invalid):
                store.receive(db, b"Direct text", "Cabinet", "direct", first["committed_snapshot"],
                              source_id=first["source_id"], predecessor=first["revision"])
        self.assertEqual(inventory(self.root), before)
        call(self.root, "validate")

    def test_original_and_locator_damage(self):
        first = self.first()
        revision = first["revision"]
        base = first["committed_snapshot"]
        with closing(sqlite3.connect(self.root / store.DATABASE)) as db:
            raw, meta = db.execute("SELECT raw, metadata FROM captures").fetchone()
            wrong = meta.replace("leaf-3", "leaf-8")
            self.assertNotEqual(wrong, meta)
            for damaged in ((raw + b"x", meta), (raw, wrong)):
                with self.subTest(damaged=damaged):
                    db.execute("UPDATE captures SET raw=?, metadata=?", damaged)
                    db.commit()
                    before = inventory(self.root)
                    call(self.root, "validate", fail=True)
                    call(self.root, "search", "--query", "Seed", fail=True)
                    call(self.root, "passage", "--revision", revision, "--bytes", "0:3", fail=True)
                    call(self.root, "rebuild", "--base", base, fail=True)
                    with self.assertRaises(Invalid):
                        lookup(self.root, "first", self.kb_id)
                    self.assertEqual(inventory(self.root), before)

    def test_malformed_or_missing_capture(self):
        first = self.first()
        with closing(sqlite3.connect(self.root / store.DATABASE)) as db:
            for sql in ("UPDATE captures SET metadata='{}'", "DELETE FROM captures"):
                with self.subTest(sql=sql):
                    db.execute(sql)
                    db.commit()
                    with store.connection(self.root) as reader:
                        with self.assertRaises(Invalid):
                            store.original(reader, first["revision"])
                    call(self.root, "validate", fail=True)
                    call(self.root, "rebuild", "--base", first["committed_snapshot"], fail=True)

    def test_segments_after_restore(self):
        first = self.first()
        revision = first["revision"]
        hits = call(self.root, "search", "--query", "Seed")["result"]["hits"]
        self.assertEqual(len(hits), 2)
        quote = QUOTE.encode()
        full = quote + b"\n\n" + quote
        citations = [h["citation"] for h in hits]
        for cite, (loc, _), start in zip(citations, ITEM.segments, (0, len(quote) + 2)):
            self.assertEqual(cite["locator"], loc)
            self.assertEqual(cite["extractor"], ITEM.extractor)
            self.assertEqual(cite["capture_sha256"], hashlib.sha256(ITEM.raw).hexdigest())
            self.assertEqual(cite["source_sha256"], hashlib.sha256(full).hexdigest())
            self.assertEqual(cite["sha256"], hashlib.sha256(quote).hexdigest())
            self.assertEqual((cite["start"], cite["end"]), (start, start + len(quote)))
        for span in ("0:4", f"0:{len(full)}", f"{len(quote)}:{len(quote) + 2}"):
            call(self.root, "passage", "--revision", revision, "--bytes", span, fail=True)

        changed = replace(ITEM, raw=b"\x00edit", segments=(("leaf-1", "Updated count."),),
                          omissions=())
        edit = submit(self.root, self.kb_id, first["committed_snapshot"], "edit", changed)
        current = edit["receipts"][0]["revision"]
        updated = call(self.root, "search", "--query", "Updated")["result"]["hits"]
        citations.append(updated[0]["citation"])
        backup, restored = self.folder / "saved", self.folder / "restored"
        info = call(self.root, "backup", "--base", edit["snapshot"], "--destination", backup)["result"]
        call(backup, "restore", "--base", edit["snapshot"], "--digest", info["sha256"],
             "--destination", restored)
        self.assertEqual(inventory(restored), inventory(self.root))
        new_base = call(restored, "validate")["snapshot"]
        self.assertNotEqual(new_base, edit["snapshot"])
        call(restored, "rebuild", "--base", new_base)
        self.assertEqual(inventory(restored), inventory(self.root))
        with store.connection(restored) as db:
            def check(candidate):
                return store.verify(db, {"claims": [{"claim": "Count", "evidence": [candidate]}]})

            self.assertEqual(store.original(db, revision), ITEM.raw)
            self.assertEqual(store.original(db, current), changed.raw)
            for cite in citations:
                recovered = store.passage(db, cite["revision"], cite["start"], cite["end"])
                self.assertEqual(recovered["citation"], cite)
                self.assertEqual(check(cite)["verified_citations"], 1)
                for field in ("locator", "extractor", "capture_sha256"):
                    with self.assertRaises(Invalid):
                        check({k: v for k, v in cite.items() if k != field})
        landed = lookup(restored, "first", self.kb_id)
        self.assertEqual(landed["receipts"], [dict(first, replayed=True)])
        self.assertIn("leaf-2", landed["omissions"])
