"""Independent byte vectors and synthetic regressions for the internal local reader."""

from contextlib import closing
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import platform
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from kaybee import store as legacy
from kaybee.local import Invalid, Pending, apply, cite, create, search, view
from kaybee.local import query, store
from tests.museum import require_workspace, workspace

NOTICE = "# Rose\r\nCafé is not open.\r\n".encode()
SECOND = b"Rose.\n\nRose cafe\xcc\x81.\n\nNo rose."
ROOT = "7628dd84907985eba29c635d1381069a78c935cc854d2e714ad6af21abbc99ee"
REQUEST = "197b7657a5d9afbaf20aed27daa8f1a3ff937517caa1b311232ef1186e35f2b2"
REV = "78d669b93bdd1f94ef242d971d119d28488c5b8f52a685cce51fc70dae56e7e6"
RECEIPT = "0eb7349f89332ae579a974445791581a331038c9148adf1a6a6f50059043f960"
TIP = "e2d69444d97823cdc630d2d076e8b820ec93dd796bb1f3d8b027de64fcef4c6f"
OBSERVED = "2026-01-03T00:00:00Z"


def request(**changes):
    fields = dict(route="local", operation="add", source="rose", predecessor=None,
                  origin="Notice", raw=NOTICE, representation="markdown", reader="K1/1",
                  mapping="identity", scope="garden", tier="supplied",
                  acquired="2026-01-02T00:00:00Z", effective_from=None, effective_until=None,
                  derivations=(), gaps=(), limitations=(), policy="1", separate=0)
    return tuple((fields | changes).items())


def approve(digest):
    return True


def inventory(root):
    return {p.name: sha256(p.read_bytes()).hexdigest() for p in root.iterdir()}


@unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64"
                     and sys.implementation.name == "cpython" and sys.version_info[:3] == (3, 14, 6)
                     and sqlite3.sqlite_version == "3.53.4", "K1 requires the pinned Mac runtime")
class Local(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "garden"
        self.path = self.root / "local.sqlite3"
        with patch.object(store, "identity", side_effect=["a" * 32, "b" * 32]):
            self.sel = create(self.root, "Garden\r\n")

    def add(self, key="one", **changes):
        receipt = apply(self.sel, self.sel.tip, key, request(**changes), guard=approve)
        self.sel = replace(self.sel, tip=receipt.tip)
        return receipt

    def first(self):
        with patch.object(store, "utc", return_value=OBSERVED):
            return self.add()

    def test_golden(self):
        self.assertEqual(self.sel.tip, ROOT)
        with patch.object(store, "utc", return_value=OBSERVED):
            receipt = apply(self.sel, ROOT, "one", request(), guard=lambda h: h == REQUEST)
        self.assertEqual((receipt.sequence, receipt.request, receipt.revision, receipt.id,
                          receipt.observed, receipt.tip), (1, REQUEST, REV, RECEIPT, OBSERVED, TIP))
        self.sel = replace(self.sel, tip=TIP)
        snap = view(self.sel)
        span = cite(snap, REV, 8, 13)
        self.assertEqual(span["text"], "Café")
        self.assertEqual(span["source_sha256"],
                         "16d3cdb0f1d51855192fd733e9c284603ff4a3ffdd7f07ae980da29af280e3b6")
        self.assertEqual(span["sha256"],
                         "73473dcc12b763085904a5279d048c4d5b3b008c46f1f32443b99de04aa83a14")
        self.assertEqual(span["heading"], "# Rose")
        self.assertIn("not open", span["after"])
        self.assertFalse(span["meaning_checked"])
        self.assertEqual(cite(snap, REV, 0, 28)["text"].encode(), NOTICE)
        for offsets in [(8, 12), (12, 13), (9, 9), (False, 8), (0, 29)]:
            with self.assertRaises(Invalid):
                cite(snap, REV, *offsets)
        self.add("two", source="plan", origin="Plan", raw=SECOND)
        hits = search(view(self.sel), "café rose")["hits"]
        self.assertEqual([(h["score"], h["sequence"], h["start"]) for h in hits],
                         [(2, 2, 7), (2, 1, 0), (1, 2, 0), (1, 2, 21)])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT term,start,end FROM positions ORDER BY rowid").fetchall(),
                             [("rose", 2, 6), ("café", 8, 13), ("is", 14, 16), ("not", 17, 20),
                              ("open", 21, 25), ("rose", 0, 4), ("rose", 7, 11), ("café", 12, 18),
                              ("no", 21, 23), ("rose", 24, 28)])


    def test_wrong_grant_and_late_refusal(self):
        before = inventory(self.root)
        for guard in (None, lambda h: h == "0" * 64, lambda h: 1):
            with self.assertRaisesRegex(Invalid, "Approval"):
                apply(self.sel, ROOT, "one", request(), guard=guard)
            self.assertEqual(inventory(self.root), before)
        with self.assertRaisesRegex(RuntimeError, "late"):
            apply(self.sel, ROOT, "one", request(), guard=lambda h: self.fail_late())
        self.assertEqual(inventory(self.root), before)
        self.assertFalse(search(view(self.sel), "Rose")["hits"])
        self.assertEqual(self.add("other", source="herb", raw=b"Mint").sequence, 1)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT key FROM events").fetchall(), [("other",)])

    def fail_late(self):
        raise RuntimeError("late")

    def test_final_mutation_barrier_and_wrong_successor(self):
        original = store._insert
        before = inventory(self.root)

        def damage(db, *args):
            original(db, *args)
            db.execute("DELETE FROM positions WHERE ordinal=0")

        with patch.object(store, "_insert", damage), self.assertRaises(Invalid):
            self.add()
        self.assertEqual(before, inventory(self.root))
        verify = store._verify
        attempts = []

        def check(db, selected):
            if selected.tip != ROOT:
                attempts.append(True)
                db.execute("DELETE FROM events")
            return verify(db, selected)

        with patch.object(store, "_verify", check), self.assertRaises(sqlite3.OperationalError):
            self.add()
        self.assertTrue(attempts)
        self.assertEqual(before, inventory(self.root))
        self.assertEqual(self.first().revision, REV)

    def test_uncertainty(self):
        def lost(db):
            db.commit()
            raise OSError("reply lost")

        with patch.object(store, "_commit", lost), self.assertRaises(Pending):
            self.first()
        with self.assertRaises(Invalid):
            view(self.sel)

    def test_conflicts_and_exact_replay_on_reopen(self):
        original = self.first()
        for iteration in range(2):
            before = inventory(self.root)
            for edits in (dict(scope="other"), dict(gaps=("omitted",)), dict(raw=b"Rose"),
                          dict(acquired=OBSERVED), dict(limitations=("partial",)),
                          dict(representation="text"), dict(source="other"), dict(separate=1),
                          dict(effective_from=OBSERVED), dict(origin="Other")):
                with self.subTest(edits=edits), self.assertRaises(Invalid):
                    apply(self.sel, ROOT, "one", request(**edits), guard=approve)
            with self.assertRaises(Invalid):
                apply(self.sel, TIP, "one", request(), guard=approve)
            self.assertEqual(apply(self.sel, ROOT, "one", request(), guard=approve), original)
            self.assertEqual(before, inventory(self.root))
            if not iteration:
                self.add("two", source="other", raw=SECOND, origin="Other")
                self.sel = replace(self.sel)

    def test_identity_and_unchanged(self):
        self.first()
        for i in range(2, 11):
            receipt = self.add(str(i), operation="observe", predecessor=REV, acquired=OBSERVED)
            self.assertEqual((receipt.revision, receipt.changed, receipt.sequence), (REV, False, i))
        self.assertEqual(receipt.received_bytes, len(NOTICE) * 10)
        self.assertEqual(search(view(self.sel), "rose")["total"], 1)
        for edits in (dict(source="other", raw=SECOND), dict(source="other", origin="B"),
                      dict(source="rose", separate=1),
                      dict(operation="observe", predecessor=REV, effective_from=OBSERVED),
                      dict(operation="observe", predecessor=REV, scope="beds"),
                      dict(operation="correct", predecessor="0" * 64, raw=SECOND)):
            with self.assertRaises(Invalid):
                self.add("bad", **edits)
        other = self.add("copy", source="other", separate=1, derivations=(("copy", REV),))
        self.assertNotEqual(other.revision, REV)
        new = self.add("new", operation="correct", predecessor=REV, effective_from=OBSERVED)
        self.assertTrue(new.changed)
        with self.assertRaises(Invalid):
            self.add("fork", operation="correct", predecessor=REV, raw=SECOND)
        with self.assertRaises(Invalid):
            self.add("wrong", operation="correct", source="other", predecessor=new.revision, raw=SECOND)

    def test_correction_first_open_and_clock_reversal(self):
        self.first()
        stale = view(self.sel)
        with patch.object(store, "utc", return_value="2025-01-01T00:00:00Z"):
            correction = self.add("fix", operation="correct", predecessor=REV, raw=b"Open at noon.")
        fresh = view(self.sel)
        self.assertEqual(search(fresh, "noon")["hits"][0]["revision"], correction.revision)
        self.assertFalse(search(fresh, "rose")["hits"])
        self.assertEqual(cite(fresh, correction.revision, 8, 12)["text"], "noon")
        self.assertFalse(cite(fresh, REV, 8, 13)["eligible"])
        with self.assertRaises(Invalid):
            search(stale, "rose")
        with self.assertRaises(Invalid):
            cite(stale, REV, 8, 13)
        old = view(self.sel, 1)
        span = cite(old, REV, 8, 13)
        self.assertTrue(span["eligible"] and span["historical"] and span["byte_match"])
        self.assertFalse(span["current"])
        self.assertEqual(span["warning"], "Superseded")
        self.assertEqual(query.counts([span, span]), {"uses": 2, "distinct_spans": 1})
        with self.assertRaises(Invalid):
            cite(old, correction.revision, 0, 4)
        self.assertFalse(search(view(self.sel, 0), "open")["hits"])
        for cut in (-1, 3, True, 1.0):
            with self.assertRaises(Invalid):
                view(self.sel, cut)

    def test_strict_fields_and_limits(self):
        before = inventory(self.root)
        for edits in (dict(raw=b""), dict(raw=b"!!!"), dict(raw=b"a" * 16385),
                      dict(raw=b"\xff"), dict(origin="é" * 257), dict(tier="trusted"),
                      dict(gaps=("z" * 512,) * 16), dict(mapping="hidden"), dict(policy="2"),
                      dict(acquired="today"), dict(effective_from=OBSERVED, effective_until=OBSERVED),
                      dict(derivations=(("derived", REV),)), dict(separate=True),
                      dict(derivations=tuple(("copy", str(i).zfill(64)) for i in range(17)))):
            with self.assertRaises(ValueError):
                self.add(**edits)
        for pairs in (request()[:-1], request() + (("extra", 0),), request()[:-1] + (("key", 1),),
                      request()[:-1] + (("scope", "other"),)):
            with self.assertRaises(Invalid):
                apply(self.sel, ROOT, "one", pairs, guard=approve)
        self.assertEqual(before, inventory(self.root))
        self.assertEqual(self.add(origin="é" * 256, raw=b"x" * 16384).sequence, 1)
        with self.assertRaises(Invalid):
            cite(view(self.sel), self.sel.tip, 0, 1)

    def test_pages_and_changed_pins(self):
        self.add(raw=b"Rose.\n\n" * 12 + b"No rose.")
        snap = view(self.sel)
        first = search(snap, "Rose")
        self.assertEqual([h["start"] for h in first["hits"]], list(range(0, 84, 7)))
        cursor = first["cursor"]
        last = search(snap, "Rose", cursor)
        self.assertEqual([h["text"] for h in last["hits"]], ["No rose."])
        self.assertIsNone(last["cursor"])
        for other, word, changed in ((snap, "rose", cursor), (view(self.sel, 0), "Rose", cursor),
                                     (snap, "Rose", (24, cursor[1])),
                                     (replace(snap, pin=ROOT), "Rose", cursor)):
            with self.assertRaises(Invalid):
                search(other, word, changed)
        self.add("next", origin="Plan", source="plan", raw=SECOND)
        with self.assertRaises(Invalid):
            search(view(self.sel), "Rose", cursor)
        for words in ("", "!", " ".join(map(str, range(49)))):
            with self.assertRaises(Invalid):
                search(view(self.sel), words)
        self.assertEqual(search(view(self.sel), "rose " * 49)["total"], 16)

    def test_split_and_display(self):
        word = "a" * 1200
        raw = ("<x>[go](url)\u202e " + word + " Straße").encode()
        r = self.add(raw=raw)
        snap = view(self.sel)
        hit, = search(snap, word)["hits"]
        self.assertTrue(hit["incomplete"])
        self.assertEqual(hit["match_end"], raw.index(word.encode()) + len(word))
        self.assertNotIn("<", hit["display"])
        self.assertNotIn("[", hit["display"])
        self.assertNotIn("\u202e", hit["display"])
        self.assertEqual(json.loads(hit["display"]), hit["text"])
        self.assertEqual(search(snap, "STRASSE")["total"], 1)
        self.assertEqual(cite(snap, r.revision, raw.index(word.encode()), hit["match_end"])["text"], word)

    def test_index_damage(self):
        self.first()
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT * FROM positions ORDER BY rowid").fetchall()
            for change in ("DELETE FROM positions WHERE ordinal=0",
                           "UPDATE positions SET start=start+1 WHERE ordinal=1",
                           "INSERT INTO positions SELECT revision,9,'extra',0,1 FROM positions LIMIT 1"):
                db.execute(change)
                db.commit()
                before = inventory(self.root)
                with self.assertRaises(Invalid):
                    view(self.sel)
                with self.assertRaises(Invalid):
                    self.add("more", raw=SECOND, source="b", origin="B")
                self.assertEqual(inventory(self.root), before)
                db.execute("DELETE FROM positions")
                db.executemany("INSERT INTO positions VALUES(?,?,?,?,?)", rows)
                db.commit()
        view(self.sel)

    def test_wrong_positive_and_negative_term_seeks_block_correction(self):
        self.first()
        before = inventory(self.root)
        seek = store._seek
        for miss in (False, True):
            def broken(db, rev, terms):
                rows = seek(db, rev, terms)
                if rev == REV:
                    return rows
                if miss:
                    return rows or [(0, "ghost", 1, 2)]
                return []

            with patch.object(store, "_seek", broken), self.assertRaisesRegex(Invalid, "lookup"):
                self.add("fix", operation="correct", predecessor=REV, raw=b"Open at noon.")
            self.assertEqual(inventory(self.root), before)
        self.assertEqual(self.add("other", source="other", origin="Plan", raw=SECOND).sequence, 2)

    def test_qualification_at_end_of_long_heading(self):
        title = "# " + "A" * 125 + "é NOT APPROVED"
        raw = (title + "\r\n\r\nGarden.").encode()
        r = self.add(raw=raw)
        snap = view(self.sel)
        hit, = search(snap, "Garden")["hits"]
        self.assertEqual(hit["heading"], title)
        self.assertEqual(cite(snap, r.revision, len(raw) - 7, len(raw))["heading"], title)

    def test_restart_in_fresh_interpreter(self):
        self.first()
        before = inventory(self.root)
        subprocess.run([sys.executable, "-B", "-m", "tests.test_local_store", self.root],
                       check=True, timeout=30)
        self.assertEqual(inventory(self.root), before)

    def test_stale_selection_identity_and_lock(self):
        original = self.sel
        self.first()
        before = inventory(self.root)
        for wrong in (original, replace(self.sel, instance="c" * 32),
                      replace(self.sel, kb="d" * 32), replace(self.sel, purpose="Garden")):
            with self.assertRaises(Invalid):
                view(wrong)
        with self.assertRaises(Invalid):
            apply(self.sel, ROOT, "new", request(), guard=approve)
        with store._locked(self.root), self.assertRaises(BlockingIOError):
            view(self.sel)
        self.assertEqual(inventory(self.root), before)

    def test_slot_reserve_and_limits(self):
        self.first()
        for i in range(2, 100):
            receipt = self.add(str(i), operation="observe", predecessor=REV)
            self.assertEqual(receipt.warning, i >= 80)
        with self.assertRaisesRegex(Invalid, "Capacity"):
            self.add("last", operation="observe", predecessor=REV)
        base = self.sel.tip
        r = self.add("last", operation="correct", predecessor=REV, raw=SECOND)
        self.assertTrue(r.reserve)
        self.assertEqual(r.sequence, 100)
        self.assertEqual(apply(self.sel, base, "last", request(operation="correct", predecessor=REV,
                                                               raw=SECOND), guard=approve), r)
        with self.assertRaisesRegex(Invalid, "Capacity"):
            self.add("over", operation="correct", predecessor=r.revision, raw=NOTICE)
        self.assertEqual(search(view(self.sel), "rose")["total"], 3)

    def test_byte_reserve(self):
        raw = b"x " + b"z" * 16382
        first = self.add(raw=raw)
        for i in range(2, 64):
            self.add(str(i), operation="observe", predecessor=first.revision, raw=raw)
        with self.assertRaisesRegex(Invalid, "Capacity"):
            self.add("extra", source="other", origin="Plan", raw=b"x")
        r = self.add("fix", operation="correct", predecessor=first.revision, raw=b"y" * 16384)
        self.assertTrue(r.reserve)
        self.assertEqual(r.received_bytes, 1048576)
        with self.assertRaisesRegex(Invalid, "Capacity"):
            self.add("over", operation="correct", predecessor=r.revision, raw=b"x")
        snap = view(self.sel)
        self.assertEqual(len(cite(snap, r.revision, 0, 4096)["text"]), 4096)
        with self.assertRaises(Invalid):
            cite(snap, r.revision, 0, 4097)

    def test_intact_tables_wrong_results(self):
        self.first()
        self.add("more", source="plan", origin="Plan", raw=SECOND, derivations=(("derived", REV),))
        snap = view(self.sel)
        for module, method, value, words in (
                (store, "_seek", [], "rose"), (store, "_seek", [(1, "ghost", 1, 2)], "ghost"),
                (query, "_window", [], "rose"), (query, "_page", [], "rose"),
                (store, "_original", [(REV, SECOND, sha256(SECOND).hexdigest())], "rose"),
                (store, "_reverse", [], "rose"), (store, "_reverse", [(9, 0, "copy", REV)], "rose"),
                (store, "_lookup", [], "rose")):
            with self.subTest(method=method), patch.object(module, method, return_value=value):
                with self.assertRaises(Invalid):
                    search(snap, words)
        self.assertEqual(search(snap, "rose")["total"], 4)

    def test_omitted_window_and_invalid_edges(self):
        self.first()
        for edges in ((("derived", "0" * 64),), (("copy", REV),),
                      (("derived", REV),) * 2, (("trust", REV),)):
            with self.assertRaises(Invalid):
                self.add("new", source="other", raw=SECOND, origin="Plan", derivations=edges)
        self.add("new", source="other", raw=SECOND, origin="Plan", derivations=(("derived", REV),))
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("DELETE FROM windows WHERE ordinal=1")
            db.commit()
        with self.assertRaises(Invalid):
            view(self.sel)

    def test_schema_changed_after_probe(self):
        opening = store._open

        def changed(path, mode):
            if mode == "rw":
                with closing(opening(path, mode)) as other:
                    other.execute("CREATE VIEW unexpected AS SELECT key FROM events")
            return opening(path, mode)

        with patch.object(store, "_open", changed), self.assertRaises(Pending):
            self.add()
        with closing(opening(self.path, "ro")) as db:
            self.assertEqual(db.execute("SELECT * FROM events").fetchall(), [])

    def test_layout_and_legacy_isolation(self):
        old = self.root.with_name("legacy")
        legacy.initialize(old, "Garden")
        for root in (old, self.root):
            before = inventory(root)
            with self.assertRaises(Invalid):
                create(root, "Occupied")
            self.assertEqual(inventory(root), before)
        before = inventory(old)
        with self.assertRaises(Invalid):
            view(replace(self.sel, root=old))
        self.assertEqual(inventory(old), before)
        before = inventory(self.root)
        for write in (True, False):
            with self.assertRaises(Invalid), legacy.connection(self.root, write=write):
                self.fail("Legacy reader admitted K1")
        self.assertEqual(inventory(self.root), before)
        for suffix in ("-journal", "-wal", "-shm", ".other"):
            extra = self.root / (self.path.name + suffix)
            extra.write_bytes(b"preserve")
            before = inventory(self.root)
            with patch.object(sqlite3, "connect", side_effect=AssertionError):
                with self.assertRaises(Invalid):
                    self.add()
            self.assertEqual(inventory(self.root), before)
            extra.unlink()
        for change in ("PRAGMA user_version=99", "PRAGMA user_version=1; CREATE TABLE extra(a)"):
            with closing(sqlite3.connect(self.path)) as db:
                db.executescript(change)
            before = inventory(self.root)
            with patch.object(sqlite3, "connect", wraps=sqlite3.connect) as connect:
                with self.assertRaises(Invalid):
                    self.add()
                for call in connect.call_args_list:
                    self.assertNotIn("mode=rw", call.args[0])
            self.assertEqual(inventory(self.root), before)


if __name__ == "__main__":
    check = unittest.TestCase()
    require_workspace(Path(sys.argv[1]).parent)
    selected = store.Selection(Path(sys.argv[1]), "a" * 32, "b" * 32, "Garden\r\n", TIP)
    for change in (dict(scope="other"), dict(gaps=("gap",))):
        with check.assertRaises(Invalid):
            apply(selected, ROOT, "one", request(**change), guard=approve)
    check.assertEqual(apply(selected, ROOT, "one", request(), guard=approve).id, RECEIPT)
    check.assertEqual(search(view(selected), "Café")["hits"][0]["revision"], REV)
