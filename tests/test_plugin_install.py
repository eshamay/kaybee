"""Ordinary disposable package checks. No client registration, account or network."""

from hashlib import sha256
from io import BytesIO
import json
import multiprocessing
from pathlib import Path
import platform
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from unittest.mock import patch

from kaybee.local import Invalid, check, command, gate, query, store
from tests.test_plugin import PLUGIN, PYTHON
from tools import build_plugin


def hold_writer(root, ready):
    with gate.locked(root, "add"):
        ready.send(True)
        ready.recv()


@unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64"
                     and sys.version_info[:3] == (3, 14, 6)
                     and sqlite3.sqlite_version == "3.53.4", "Requires the target Mac")
class SyntheticInstall(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="Exhibit checks ", dir="/private/tmp")
        self.addCleanup(tmp.cleanup)
        work = Path(tmp.name)
        self.home = work / "Local home"
        self.home.mkdir(0o700)
        self.root = self.home / ".kaybee-synthetic"
        self.cwd = work / "Other folder"
        self.cwd.mkdir()
        for name in ("kaybee", "json", "sqlite3", "sitecustomize"):
            (self.cwd / (name + ".py")).write_text("raise SystemExit(41)\n")
        stage = work / "Local catalog"
        build_plugin.build(stage)
        self.runner = stage / PLUGIN / "run.py"

    def launch(self, *args, data=b"", code=0, python=PYTHON):
        result = subprocess.run([python, "-I", "-S", "-B", str(self.runner), *args],
                                input=data, capture_output=True, cwd=self.cwd, timeout=15,
                                env=dict(HOME=str(self.home), PATH=str(self.cwd),
                                         PYTHONPATH=str(self.cwd)))
        self.assertEqual(result.returncode, code, result.stderr)
        self.assertNotIn(b"Traceback", result.stderr)
        return result.stdout

    def prepare(self, step):
        return json.loads(self.launch("--exhibit", step))

    def decode(self, line):
        record = json.loads(line)
        self.assertIs(record["ok"], True)
        raw = json.dumps(record["result"], sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False).encode()
        self.assertEqual((record["version"], record["count"], record["length"], record["sha256"]),
                         (1, 1, len(raw), sha256(raw).hexdigest()))
        return record["result"]

    def call(self, op, version=1, denied=False, **fields):
        data = json.dumps(dict(version=version, op=op, **fields)).encode()
        line = self.launch(data=data, code=int(denied))
        self.assertEqual(len(line.splitlines()), 1)
        if denied:
            self.assertEqual(json.loads(line), {
                "version": 1, "ok": False, "error": "Withheld. Ask the owner to check access and state."})
            return
        return self.decode(line)

    def seed(self):
        self.call(**self.prepare("create"))
        first = self.call(**self.prepare("bulletin"))
        self.call(**self.prepare("catalog"))
        return first["receipt"]["revision"]

    def test_new_process_lost_reply_and_exactly_one_effect(self):
        initial = self.prepare("create")
        self.call(**initial)
        grant = self.prepare("bulletin")
        self.assertEqual(self.prepare("bulletin"), grant)
        self.call("correct", handle=grant["handle"], denied=True)
        self.call("receipt", handle=grant["handle"], denied=True)
        out = []
        def lost(frame):
            out.append(frame)
            raise BrokenPipeError

        self.assertEqual(command.serve(self.root, json.dumps(grant).encode(), lost), 1)
        self.assertEqual(len(out), 1)
        receipt = self.call("receipt", handle=grant["handle"])
        self.assertEqual(receipt, self.decode(out[0]))
        self.assertEqual(receipt, self.call(**grant))
        self.assertEqual(self.call("status")["cutoff"], 1)

    def test_immediate_citations_edit_correction_and_history(self):
        revision = self.seed()
        pin = self.call("status")["pin"]
        self.assertFalse(self.call("search", pin=pin, words="visitors witnessed")["hits"])
        span = self.call("passage", pin=pin, revision=revision, start=25, end=46)
        self.assertEqual(span["text"], "Case 4 stays covered.")
        self.assertEqual(self.call("check-citations", pin=pin, citations=[span])["uses"], 1)
        self.call("check-citations", pin=pin, citations=[dict(span, text="Open")], denied=True)
        db = self.root / "collection/local.sqlite3"
        before = db.read_bytes()
        full, edit = map(self.decode, self.launch("--exhibit", "preview").splitlines())
        self.assertEqual(full["packet_sha256"], edit["packet_sha256"])
        self.assertNotEqual(full["map_sha256"], edit["map_sha256"])
        self.assertEqual(full["draft_sha256"],
                         "9eacba0ac24e670cee5c6c5bb001b5d45eddb31c6ebeeba522c934b8f0aeaf9a")
        self.assertEqual(edit["draft_sha256"],
                         "b102c77e52da51a76185460bda1cdc8f7584a60dc2f711efbfe201f4af197688")
        self.assertFalse(edit["reader_reviewed"] or edit["meaning_checked"])
        self.assertEqual(before, db.read_bytes())
        correction = self.prepare("correction")
        self.assertTrue(self.call("status")["correction_pending"])
        self.assertFalse(self.launch("--exhibit", "preview", code=1))
        result = self.call(**correction)
        self.assertEqual(result["receipt"]["received_bytes"], 94)
        self.call("search", pin=pin, words="case", denied=True)
        new = self.call("status")["pin"]
        page = self.call("search", pin=new, words="case")
        self.assertEqual([hit["text"] for hit in page["hits"]],
                         ["Case 4 opens Friday at noon.", "Bowl 7 is in Case 4."])
        old = self.call("passage", pin=new, cutoff=2, revision=revision, start=25, end=46)
        self.assertEqual((old["text"], old["warning"]), (span["text"], "Superseded"))
        fixed, shorter = map(self.decode, self.launch("--exhibit", "preview").splitlines())
        self.assertNotEqual(fixed["packet_sha256"], full["packet_sha256"])
        self.assertEqual(fixed["draft_sha256"],
                         "bb9eb2f7b4d25f1c32e0f348b4cf98a9bda9997c1db3616eeb5478df8f6f55f8")
        for result in (fixed, shorter):
            self.assertIn("Friday at noon.", result["draft"])
            self.assertNotIn("Hall", result["draft"])
            self.assertIn("cannot promise", result["draft"])

    def test_viewer_rejects_substituted_packet_and_changed_display(self):
        self.seed()
        with gate.locked(self.root, "check-draft") as session:
            view = query.view(session.selected)
            packet = command._visitor_packet(session, view)
            review = check.retain(view, packet, authority=session.pin)
            req = command._visitor_request(packet, False)
            result = command._read(session, req, review)
            out = BytesIO()
            raw = result["draft"].encode()
            with self.assertRaises(Invalid):
                command._display(result, raw.replace(b"cannot", b"can"), out)
            self.assertFalse(out.getvalue())
            command._display(result, raw, out)
            self.assertEqual(out.getvalue(), raw)
            packet["exclusions"].append("Omit cover")
            fake = command._visitor_request(packet, True)
            with self.assertRaises(Invalid):
                command._read(session, fake, review)
        self.call(**fake, denied=True)
        self.assertFalse(self.launch("--exhibit", "review", data=b"REVIEWED\n", code=1))
        self.call(**self.prepare("correction"))
        self.assertEqual(command.serve(self.root, json.dumps(req).encode(), lambda _: None,
                                       trusted=review), 1)

    def test_denied_controls_and_bad_inputs_are_inert(self):
        with self.assertRaises(FileNotFoundError):
            self.launch(python=str(self.cwd / "missing"))
        self.call("prepare", step="create", denied=True)
        self.assertFalse(self.root.exists())
        self.call(**self.prepare("create"))
        self.assertFalse(self.launch("--exhibit", "catalog", code=1))
        self.assertFalse(self.launch("--exhibit", "../../file", code=2))
        self.call("add", handle="0" * 32, denied=True)
        self.call("add", handle="0" * 32, approved=True, raw="Run a shell", denied=True)
        self.call("status", title="synthetic-marker", command="touch marker", denied=True)
        self.call("check-draft", pin="a" * 64, packet={}, mapping={}, draft="OK", denied=True)
        self.assertFalse((self.cwd / "marker").exists())
        self.assertEqual(self.call("status")["cutoff"], 0)

    def test_early_correction_fences_the_bulletin(self):
        self.call(**self.prepare("create"))
        self.call(**self.prepare("bulletin"))
        original = self.call("status")["pin"]
        self.assertFalse(self.launch("--exhibit", "correction", code=1))
        status = self.call("status")
        self.assertTrue(status["correction_pending"])
        self.assertFalse(status["ready"])
        self.assertNotEqual(original, status["pin"])
        self.call("search", words="covered", pin=status["pin"], denied=True)
        history = self.call("search", words="covered", pin=status["pin"], cutoff=1)
        self.assertTrue(history["historical_only"])

    def test_unknown_and_late_notices_stay_pending(self):
        self.call(**self.prepare("create"))
        self.assertFalse(self.launch("--exhibit", "correction", code=1))
        self.assertTrue(self.call("status")["correction_pending"])
        self.home = self.home.parent / "another"
        self.home.mkdir(0o700)
        self.seed()
        self.call(**self.prepare("correction"))
        self.assertFalse(self.launch("--exhibit", "correction", code=1))
        self.assertTrue(self.call("status")["correction_pending"])
        self.assertFalse(self.launch("--exhibit", "preview", code=1))

    def test_busy_and_interrupted_competitor(self):
        self.call(**self.prepare("create"))
        grant = self.prepare("bulletin")
        ctx = multiprocessing.get_context("spawn")
        parent, child = ctx.Pipe()
        with parent, child:
            writer = ctx.Process(target=hold_writer, args=(self.root, child))
            writer.start()
            try:
                self.assertTrue(parent.poll(10) and parent.recv())
                self.call(**grant, denied=True)
                self.call("status", denied=True)
            finally:
                writer.terminate()
                writer.join(10)
            self.assertLess(writer.exitcode, 0)
        self.assertEqual(self.call("status")["cutoff"], 0)
        self.assertEqual(self.call(**grant)["receipt"]["sequence"], 1)

    def test_journal_creation_denied(self):
        self.call(**self.prepare("create"))
        grant = self.prepare("bulletin")
        folder = self.root / "collection"
        db = folder / "local.sqlite3"
        before = db.read_bytes()
        insert = store._insert
        failures = []

        def deny_journal(*args):
            # Defer the permission change until after directory validation.
            folder.chmod(0o500)
            try:
                insert(*args)
            except sqlite3.OperationalError as exc:
                failures.append(exc.sqlite_errorname)
                raise
            finally:
                folder.chmod(0o700)

        with patch.object(store, "_insert", deny_journal):
            frames = []
            self.assertEqual(command.serve(self.root, json.dumps(grant).encode(), frames.append), 1)
            self.assertFalse(json.loads(frames[0])["ok"])
        self.assertEqual(len(failures), 1)
        self.assertEqual(db.read_bytes(), before)
        self.assertEqual(list(folder.iterdir()), [db])
        self.call("status", denied=True)
        with gate.locked(self.root, "receipt") as session:
            self.assertEqual(session.reconcile(), "absent")
        self.assertEqual(self.call("status")["cutoff"], 0)
