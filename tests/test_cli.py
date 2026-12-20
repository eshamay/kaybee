"""Command-line diagnostics and output delivery on disposable inputs."""

from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import unittest
from unittest.mock import patch

from kaybee import __main__ as cli, integrity, store
from kaybee.evidence import Invalid
from tests.museum import call, ROOT, workspace


class CommandLine(unittest.TestCase):
    def setUp(self):
        folder = workspace()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "data"

    def invoke(self, *args, failed=False, ascii_only=False):
        env = os.environ.copy()
        if ascii_only:
            env["PYTHONIOENCODING"] = "ascii"
        p = subprocess.run([sys.executable, "-B", "-m", "kaybee", *args], cwd=ROOT,
                           env=env, capture_output=True)
        self.assertEqual(p.returncode, int(failed), p.stderr)
        self.assertEqual(p.stdout if failed else p.stderr, b"")
        raw = (p.stderr if failed else p.stdout).decode("utf-8")
        self.assertFalse(any(c in raw for c in "\x85\u202e\u2066"))
        obj = json.loads(raw)
        self.assertEqual(obj["version"], 1)
        return obj

    def test_runtime(self):
        err = io.StringIO()
        with (patch.object(sqlite3, "SQLITE_BUSY", None), patch.object(sqlite3, "SQLITE_LOCKED", None),
              patch.object(sys, "version_info", (3, 9)), redirect_stderr(err),
              patch.object(sys, "argv", ["kaybee", "init", "--kb", str(self.root), "--purpose", "test"])):
            self.assertEqual(cli.main(), 1)
        self.assertIn("3.11", json.loads(err.getvalue())["error"])
        self.assertFalse(self.root.exists())

    def test_parse_failure_and_nesting(self):
        err = self.invoke("status", "--kb", self.root, "--private-switch", failed=True)
        self.assertNotIn("private-switch", err["error"])
        self.assertFalse(err["retryable"])
        base = call(self.root, "init", "--purpose", "test")["snapshot"]
        path = self.root.parent / "answer"
        path.write_bytes(b"[" * 3000 + b"]" * 3000)
        err = call(self.root, "verify-citations", "--base", base, "--input", path, fail=True)
        # Some Python builds can parse this depth and then reject the map.
        self.assertRegex(err["error"], "nesting|citation map")
        self.assertIn("nesting", cli._error(RecursionError())[0])

    def test_output_and_lost_delivery(self):
        text = "Rivière \x85\u202e\u2066"
        note = self.root.parent / "letter.txt"
        note.write_text(text, encoding="utf-8")
        base = call(self.root, "init", "--purpose", "notes")["snapshot"]
        cmd = ["receive", "--kb", str(self.root), "--base", base, "--origin", text,
               "--input", str(note), "--key", "one"]
        with (patch.object(sys, "argv", ["kaybee", *cmd]), redirect_stderr(io.StringIO()) as err,
              redirect_stdout(io.StringIO()) as sink, patch.object(sink, "write", side_effect=BrokenPipeError)):
            self.assertEqual(cli.main(), 1)
        self.assertIn("receipt", json.loads(err.getvalue())["error"])
        found = self.invoke("receipt", "--kb", self.root, "--key", "one", ascii_only=True)
        replay = self.invoke(*cmd, ascii_only=True)
        self.assertEqual(replay["result"]["revision"], found["result"]["revision"])
        self.assertEqual(replay["coverage"]["sources"], 1)
        result = self.invoke("passage", "--kb", self.root, "--revision", found["result"]["revision"],
                             "--bytes", f"0:{len(text.encode())}", ascii_only=True)["result"]
        self.assertEqual(result["citation"]["text"], text)

    def test_missing_module_is_not_rebuild_advice(self):
        call(self.root, "init", "--purpose", "test")
        with store.connection(self.root) as db:
            with patch.object(integrity, "fingerprint", side_effect=sqlite3.OperationalError("no such module: fts5")):
                with self.assertRaisesRegex(Invalid, "FTS5"):
                    integrity.index_health(db)
            with (patch.object(integrity, "fingerprint", side_effect=sqlite3.OperationalError("missing index")),
                  patch.object(integrity, "probe", side_effect=Invalid("SQLite FTS5 is required"))):
                with self.assertRaisesRegex(Invalid, "FTS5"):
                    integrity.index_health(db)
            for code in (5, 6, 8, 10, 13, 14):
                failure = sqlite3.OperationalError("temporary")
                failure.sqlite_errorcode = code
                with patch.object(integrity, "fingerprint", side_effect=failure):
                    with self.assertRaises(sqlite3.OperationalError):
                        integrity.index_health(db)
        with closing(sqlite3.connect(store.location(self.root))) as db:
            db.execute("DROP TABLE search_index")
        self.assertIn("rebuild", " ".join(call(self.root, "status")["warnings"]))

    def test_wal_mismatch_does_not_create_sidecars(self):
        call(self.root, "init", "--purpose", "test")
        with closing(sqlite3.connect(store.location(self.root))) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone()[0], "wal")
            db.execute("PRAGMA user_version=3")
        before = {p.name: p.read_bytes() for p in self.root.iterdir()}
        err = call(self.root, "status", fail=True)
        self.assertIn("schema 3", err["error"])
        self.assertEqual(before, {p.name: p.read_bytes() for p in self.root.iterdir()})
