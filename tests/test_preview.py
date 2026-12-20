"""Isolated reads from an unrelated working directory."""

from contextlib import closing, redirect_stderr
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from kaybee import store
from kaybee.evidence import Invalid, display_json
from tests.museum import ROOT, call, workspace
from tests.test_compatibility import files


class Preview(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.root = self.folder / "collection"
        store.initialize(self.root, "Exhibits")
        (self.folder / "kaybee.py").write_text("raise ImportError('wrong directory')\n")

    def launch(self, *args, fail=False):
        proc = subprocess.run(
            [sys.executable, "-I", "-B", ROOT / "kaybee" / "launcher.py", *args],
            cwd=self.folder, capture_output=True, timeout=30,
            env=dict(os.environ, PYTHONPATH=str(self.folder)))
        self.assertEqual(proc.returncode, int(fail), proc.stderr)
        self.assertEqual(proc.stdout if fail else proc.stderr, b"")
        return proc.stderr if fail else proc.stdout

    def read(self, op, *args, fail=False, cap=None, root=None):
        extra = ["--preview-bytes", str(cap)] if cap is not None else []
        raw = self.launch(op, "--kb", root or self.root, *args, *extra, fail=fail)
        self.assertLessEqual(len(raw), cap or 8192)
        reply = json.loads(raw)
        self.assertEqual(reply["version"], 1)
        self.assertEqual(raw, (display_json(reply) + "\n").encode())
        return reply, len(raw)

    def pins(self, root=None):
        page, _ = self.read("status", root=root)
        return "--kb-id", page["kb_id"], "--base", page["snapshot"]

    def receive(self, base, key):
        path = self.folder / "exhibit.txt"
        path.write_text("ticket \u202e\x85🌷坂é " * 30 + key, encoding="utf-8")
        return call(self.root, "receive", "--base", base, "--input", path,
                    "--origin", key, "--key", key)["snapshot"]

    def test_help_and_isolation(self):
        from kaybee import inquiry, launcher

        help_text = self.launch("--help").decode()
        self.assertEqual(set(launcher.READS),
                         {"status", "receipt", "lookup", "validate", "search", "passage",
                          "verify-citations", "action", *inquiry.COMMANDS})
        for op in launcher.READS:
            self.assertIn(op, help_text)
        self.assertIn("--preview-bytes", help_text)
        version = self.launch("--version").decode()
        self.assertIn(store.READER_VERSION, version)
        self.assertIn(f"schema {store.SCHEMA}", version)
        self.assertIn("CLI v1", version)
        before = files(self.root)
        status, _ = self.read("status")
        self.assertEqual(status, call(self.root, "status"))
        self.assertEqual(files(self.root), before)
        self.assertFalse((self.folder / "__pycache__").exists())
        self.read("search", "--he", cap=512, fail=True)

    def test_no_dispatch_outside_allowlist(self):
        from kaybee import __main__ as cli, launcher

        fresh = self.folder / "fresh"
        with patch.object(cli, "run") as run:
            for op in ("init", "receive", "apply", "owner", "propose", "backup", "restore",
                       "rebuild", "recover", "unknown"):
                with redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(launcher.main([op, "--kb", str(fresh)]), 1)
                self.assertIn("read-only", json.loads(err.getvalue())["error"])
            run.assert_not_called()
        self.assertFalse(fresh.exists())

    def test_preflight_before_open(self):
        from kaybee import launcher

        fresh = self.folder / "absent"
        args = ["status", "--kb", str(fresh)]
        with patch.object(store, "connection") as opened:
            for simulated, expected in [
                    (patch.object(sys, "version_info", (3, 9, 0)), "3.11"),
                    (patch.object(store, "probe", side_effect=Invalid("SQLite FTS5 is required")), "FTS5")]:
                with simulated, redirect_stderr(io.StringIO()) as err:
                    self.assertEqual(launcher.main(args), 1)
                self.assertIn(expected, json.loads(err.getvalue())["error"])
            with patch.object(store, "probe") as probe:
                for cap in ("511", "65537", "x"):
                    with redirect_stderr(io.StringIO()) as err:
                        self.assertEqual(launcher.main([*args, "--preview-bytes", cap]), 1)
                    self.assertIn("--preview-bytes", json.loads(err.getvalue())["error"])
                probe.assert_not_called()
            opened.assert_not_called()
        self.assertFalse(fresh.exists())
        with (patch.object(store, "probe", side_effect=Invalid("🌷" * 500)),
              redirect_stderr(io.StringIO()) as err):
            self.assertEqual(launcher.main([*args, "--preview-bytes", "512"]), 1)
        self.assertLessEqual(len(err.getvalue().encode()), 512)
        self.assertIn("CAPACITY_LIMIT", json.loads(err.getvalue())["error"])

    def test_wal_does_not_gain_sidecars(self):
        with closing(sqlite3.connect(store.location(self.root))) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
        before = files(self.root)
        error, _ = self.read("status", fail=True)
        self.assertIn("journal mode", error["error"])
        self.assertEqual(files(self.root), before)

    def test_pins_and_single_collection(self):
        other = self.folder / "other"
        store.initialize(other, "Exhibits")
        pins = self.pins()
        for incomplete in ((), pins[:2], pins[2:]):
            error, _ = self.read("validate", *incomplete, fail=True)
            self.assertIn("--kb-id", error["error"])
            self.assertIn("--base", error["error"])
        self.read("status", "--kb", other, fail=True)
        self.read("validate", "--kb-i", "stale", *pins, fail=True)
        self.read("validate", "--bas", "stale", *pins, fail=True)
        self.read("status", root="collection", fail=True)
        error, _ = self.read("validate", *pins, root=other, fail=True)
        self.assertIn("identity", error["error"])
        self.receive(pins[-1], "new")
        error, _ = self.read("search", *pins, "--query", "ticket", fail=True)
        self.assertIn("Snapshot changed", error["error"])

    def test_encoded_page_and_exact_continuation(self):
        base = self.pins()[-1]
        for key in ("north", "south", "east", "west"):
            base = self.receive(base, key)
        before = files(self.root)
        args = [*self.pins(), "--query", "ticket"]
        full, size = self.read("search", *args, cap=65536)
        self.assertEqual(full, call(self.root, "search", *args))
        self.assertEqual(self.read("search", *args, cap=size), (full, size))
        page, _ = self.read("search", *args, cap=size-1)
        self.assertTrue(page["truncated"])
        self.assertEqual(page["warnings"][:len(full["warnings"])], full["warnings"])
        self.assertEqual(page["result"]["omitted_hits"], page["result"]["remaining"])
        self.assertEqual(page["result"]["next_offset"], len(page["result"]["hits"]))
        self.assertGreater(page["result"]["omitted_hits"], 0)
        rest, _ = self.read("search", *args, "--offset", str(page["result"]["next_offset"]))
        self.assertIsNone(rest["result"]["next_offset"])
        self.assertEqual(rest["result"]["remaining"], 0)
        ordinary = call(self.root, "search", *args, "--offset", str(page["result"]["next_offset"]))
        self.assertTrue(ordinary["truncated"])
        self.assertEqual(ordinary["result"], rest["result"])
        self.assertFalse(rest["truncated"])
        self.assertEqual(page["result"]["hits"] + rest["result"]["hits"], full["result"]["hits"])
        error, _ = self.read("search", *args, cap=512, fail=True)
        self.assertIn("CAPACITY_LIMIT", error["error"])
        self.assertIn("--preview-bytes", error["error"])
        self.assertEqual(files(self.root), before)

    def test_issue_preview_preserves_pairs_and_continuation(self):
        from tests.test_paging import build, claim

        root = self.folder / "map"
        build(root, [claim(i, single=True, value=str(i)) for i in range(3)])
        args = [*self.pins(root), "--scope", "map", "--limit", "1"]
        full, size = self.read("issues", *args, root=root)
        page, _ = self.read("issues", *args, root=root, cap=size-1)
        current = page["result"]
        self.assertEqual(current["items"], full["result"]["items"])
        self.assertEqual(current["next_cursor"], full["result"]["next_cursor"])
        self.assertEqual(current["comparison"], full["result"]["comparison"])
        self.assertEqual(current["omitted_references"], 1)
        self.assertNotIn("references", current)
        self.assertTrue(page["truncated"])
        self.assertIn("record", page["warnings"][-1])

    def test_duplicates_describe_visible_hits(self):
        with store.connection(self.root, write=True) as db:
            for key in ("one", "two", "three"):
                store.receive(db, b"Gallery.", key, key, store.metadata(db)["snapshot"])
        args = [*self.pins(), "--query", "Gallery"]
        full, size = self.read("search", *args)
        page, _ = self.read("search", *args, cap=size-1)
        hits = page["result"]["hits"]
        self.assertLess(len(hits), len(full["result"]["hits"]))
        visible = {h["citation"]["revision"] for h in hits}
        for hit in hits:
            self.assertEqual(set(hit.get("duplicate_of", [])), visible - {hit["citation"]["revision"]})
