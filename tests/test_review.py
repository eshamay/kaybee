"""Synthetic proposal errors, replay and the limits of terminal prompts."""

from contextlib import closing
import json
import os
from pathlib import Path
import select
import sqlite3
import subprocess
import sys
import unittest

from kaybee import actions, store
from kaybee.evidence import Invalid
from tests.museum import ROOT, call, workspace
from tests.test_compatibility import inventory


def subject(key, scope="map"):
    return dict(id=key, type="subject", scope=scope, name=key, description="Museum", aliases=[])


class Review(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "review"
        self.file = Path(tmp.name) / "changes.json"
        store.initialize(self.root, "Review")
        with store.connection(self.root) as db:
            self.base = store.metadata(db)["snapshot"]

    def save(self, key, changes):
        with store.connection(self.root, write=True) as db:
            digest = actions.propose(db, key, self.base, changes)["digest"]
            result = actions.apply(db, key, self.base, changes, digest)
            self.base = result["committed_snapshot"]
            return digest

    def test_sixth_change(self):
        claim = dict(id="one", type="claim", claim="location", scope="map", subject="museum",
                     predicate="town", kind="proposal", text="In town.", support=[])
        self.save("first", [subject("museum"), claim])
        before = inventory(self.root, 4)
        prefix = [subject(f"draft-{i}", "guide") for i in range(5)]
        for last, detail in [(dict(claim, id="two", subject="draft-1", scope="guide"), "lineage"),
                             (dict(claim, id=""), "Record ID"),
                             (dict(claim, type="decision"), "route")]:
            with self.subTest(detail=detail):
                self.file.write_text(json.dumps([*prefix, last]), encoding="utf-8")
                err = call(self.root, "propose", "--key", "second", "--base", self.base,
                           "--input", self.file, fail=True)
                self.assertIn("Change 6", err["error"])
                self.assertIn(detail, err["error"])
                self.assertEqual(inventory(self.root, 4), before)

    def test_surrogate_field_preserves_change_number(self):
        prefix = [subject(f"draft-{i}") for i in range(5)]
        before = inventory(self.root, 4)
        for field in ("id", "type", "text"):
            item = dict(type="issue", id="check", text="Verify.", affected=[], scope="map")
            item[field] = "private\ud800"
            self.file.write_text(json.dumps([*prefix, item]), encoding="utf-8")
            for command, extra in [("propose", []), ("apply", ["--digest", "0" * 64])]:
                with self.subTest(field=field, command=command):
                    error = call(self.root, command, "--input", self.file,
                                 "--key", "draft", "--base", self.base, *extra, fail=True)
                    self.assertIn("Change 6", error["error"])
                    self.assertIn(field, error["error"].lower())
                    self.assertIn("UTF-8", error["error"])
                    self.assertNotIn("private", error["error"])
                    self.assertEqual(inventory(self.root, 4), before)

    def test_exact_retry_only(self):
        base = self.base
        original = [subject("first")]
        digest = self.save("first", original)
        self.save("second", [subject("second")])
        before = inventory(self.root, 4)
        with store.connection(self.root, write=True) as db:
            for changed, changes in [(self.base, original), (base, [subject("third")])]:
                with self.assertRaisesRegex(Invalid, "action --key"):
                    actions.apply(db, "first", changed, changes, digest)
            replay = actions.apply(db, "first", base, original, digest)
            self.assertTrue(replay["replayed"])
            self.assertEqual(replay["sequence"], 1)
        self.assertEqual(inventory(self.root, 4), before)

    def test_degraded_preview_and_recheck(self):
        original = self.base
        saved = [subject("hill")]
        committed = self.save("earlier", saved)
        changes = [subject("museum")]
        self.file.write_text(json.dumps(changes), encoding="utf-8")
        args = ["--input", self.file, "--base", self.base, "--key", "place"]
        digest = call(self.root, "propose", *args)["result"]["digest"]
        with closing(sqlite3.connect(store.location(self.root))) as db:
            db.execute("DROP TABLE search_index")
        before = inventory(self.root, 4)
        preview = call(self.root, "propose", *args)["result"]
        self.assertTrue(preview.get("write_blockers"))
        self.assertEqual(preview["digest"], digest)
        call(self.root, "apply", *args, "--digest", digest, fail=True)
        with store.connection(self.root, write=True) as db:
            replay = actions.apply(db, "earlier", original, saved, committed)
            self.assertTrue(replay["replayed"])
            owner = [dict(type="decision", id="pending", scope="tour", text="Wait.", basis="Gap")]
            blocked = actions.propose(db, "owner", self.base, owner)
            self.assertTrue(blocked["write_blockers"])
            with self.assertRaisesRegex(Invalid, "index"):
                actions.owner_preview(db, "owner", self.base, owner, blocked["digest"])
        self.assertEqual(inventory(self.root, 4), before)
        call(self.root, "rebuild", "--base", self.base)
        call(self.root, "apply", *args, "--digest", digest)

    def test_equal_citations_across_declared_groups(self):
        changes = []
        with store.connection(self.root, write=True) as db:
            for name, data in [("a", b"Ice. Wind."), ("b", b"Ice. Rain."), ("c", b"Fog.")]:
                item = store.receive(db, data, name, name, self.base)
                self.base = item["committed_snapshot"]
                cite = store.passage(db, item["revision"], 0, 4)["citation"]
                changes.append(dict(type="observation", id=name, citation=cite,
                                    group=name, basis="Station log"))
        self.save("notes", changes)
        result = call(self.root, "origins", "--observation", "a", "--observation", "b",
                      "--observation", "c")["result"]
        self.assertEqual(result["groups"], ["a", "b", "c"])
        self.assertEqual(result["equal_bytes"], [["a", "b"]])
        self.assertIn("declared", result["caution"])

    @unittest.skipUnless(hasattr(os, "openpty"), "requires a pseudo-terminal")
    def test_pipe_refused_and_disposable_terminal_reaches_prompt(self):
        changes = [dict(type="decision", id="record", scope="tour",
                        text="Synthetic example.", basis="Local test")]
        self.file.write_text(json.dumps(changes), encoding="utf-8")
        args = ["--kb", self.root, "--input", self.file, "--base", self.base, "--key", "test"]
        with store.connection(self.root) as db:
            digest = actions.propose(db, "test", self.base, changes)["digest"]
        cmd = [sys.executable, "-B", "-m", "kaybee", "owner", *args, "--digest", digest]
        before = inventory(self.root, 4)
        pipe = subprocess.run(cmd, cwd=ROOT, capture_output=True, input=b"\n", timeout=10)
        self.assertEqual(pipe.returncode, 1)
        self.assertIn(b"terminal", pipe.stderr)
        # Same-account software can supply a terminal. Cancel without confirming.
        master, slave = os.openpty()
        self.addCleanup(os.close, master)
        self.addCleanup(os.close, slave)
        with subprocess.Popen(cmd, cwd=ROOT, stdin=slave, stderr=slave,
                              stdout=subprocess.PIPE) as child:
            try:
                output = b""
                while b"Confirm by typing" not in output:
                    self.assertTrue(select.select([master], [], [], 10)[0], output)
                    output += os.read(master, 4096)
                self.assertIn(digest.encode(), output)
                os.write(master, b"\n")
                self.assertEqual(child.wait(timeout=10), 1)
            finally:
                if child.poll() is None:
                    child.kill()
        self.assertEqual(inventory(self.root, 4), before)
