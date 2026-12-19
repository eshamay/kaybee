"""Trial mode on disposable local files, without a model or hosted session."""

from hashlib import sha256
import json
from pathlib import Path
import platform
import sqlite3
import sys
import unittest
from unittest.mock import patch

from kaybee.local import command, gate, Invalid
from tests.museum import workspace


@unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64"
                     and sys.version_info[:3] == (3, 14, 6)
                     and sqlite3.sqlite_version == "3.53.4", "K1 requires the pinned Mac runtime")
class Trial(unittest.TestCase):
    def setUp(self):
        temp = workspace()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / ".kaybee-trial"
        self.schedule = self.home / "trial schedule.MD"
        self.rules = self.home / "access.txt"
        self.raw = "# Café\r\nVisits begin Monday.\r\n".encode()
        self.rule = b"No pets."
        self.schedule.write_bytes(self.raw)
        self.rules.write_bytes(self.rule)
        self.create = command.prepare_trial(self.root, "create")
        self.submit(self.create)

    def submit(self, request, *, denied=False):
        out = []
        code = command.serve(self.root, json.dumps(request).encode(), out.append)
        self.assertEqual(code, int(denied), request["op"])
        self.assertEqual(len(out), 1)
        envelope = json.loads(out[0])
        self.assertEqual(envelope["ok"], not denied)
        if not denied:
            payload = json.dumps(envelope["result"], ensure_ascii=False,
                                 sort_keys=True, separators=(",", ":")).encode()
            self.assertEqual(sha256(payload).hexdigest(), envelope["sha256"])
            self.assertEqual(len(payload), envelope["length"])
            return envelope["result"]

    def call(self, op, *, denied=False, **fields):
        return self.submit(dict(version=1, op=op, **fields), denied=denied)

    def select(self, op, label, path):
        request = command.prepare_trial(self.root, op, label, path)
        self.assertEqual(set(request), {"version", "op", "handle"})
        return request, self.submit(request)

    def add_files(self):
        _, first = self.select("add", "Hours", self.schedule)
        _, second = self.select("add", "Rules", self.rules)
        pin = self.call("status")["pin"]
        spans = [self.call("passage", revision=record["receipt"]["revision"],
                           pin=pin, start=0, end=len(raw))
                 for record, raw in ((first, self.raw), (second, self.rule))]
        return pin, spans

    def test_originals_observe_and_replay(self):
        pin, spans = self.add_files()
        self.assertEqual([s["text"].encode() for s in spans], [self.raw, self.rule])
        self.assertEqual(spans[0]["source_sha256"], sha256(self.raw).hexdigest())
        page = self.call("search", pin=pin, words="café pets")
        self.assertEqual({h["source"] for h in page["hits"]}, {"Hours", "Rules"})
        self.assertFalse(self.call("search", pin=pin, words="visitor")["absence_proved"])
        self.assertEqual(self.call("check-citations", pin=pin, citations=spans)["uses"], 2)
        request, record = self.select("observe", "Hours", self.schedule)
        self.assertFalse(record["receipt"]["changed"])
        self.assertEqual(record["receipt"]["revision"], spans[0]["revision"])
        self.assertEqual(self.submit(request), record)
        self.assertEqual(self.call("receipt", handle=request["handle"]), record)
        self.assertEqual(self.call("status")["cutoff"], 3)
        self.call("search", pin=pin, words="pets", denied=True)
        self.assertEqual(self.schedule.read_bytes(), self.raw)
        self.assertEqual(self.rules.read_bytes(), self.rule)

    def test_preview_reopens_support_for_both_drafts(self):
        pin, spans = self.add_files()
        fields = dict(pin=pin, citations=spans, draft="The café opens Monday. No pets.",
                      short="Monday. No pets.", caveats=["No pets."])
        result = self.call("preview-draft", **fields)
        for key in fields:
            self.assertEqual(result[key], fields[key])
        for key in ("meaning_checked", "reader_reviewed", "delivery_checked"):
            self.assertFalse(result[key])
        for bad in (dict(short="Monday."), dict(caveats=[]), dict(short=fields["draft"]),
                    dict(short="Now.", caveats=["No"]),
                    dict(draft="A\x1bB No pets."), dict(citations=[]),
                    dict(citations=[spans[0], spans[0]]),
                    dict(citations=[dict(spans[0], text="Sunday")])):
            self.call("preview-draft", **(fields | bad), denied=True)
        self.select("observe", "Rules", self.rules)
        self.call("preview-draft", **fields, denied=True)

    def test_hold_before_file_access_and_after_rejection(self):
        pin, spans = self.add_files()

        def unreadable(*args, **kwargs):
            witness = json.loads((self.root / "witness").read_bytes())
            self.assertEqual(witness["hold"], ["Hours"])
            raise OSError("Unavailable")

        with patch.object(command, "read_file", side_effect=unreadable):
            with self.assertRaises(OSError):
                command.prepare_trial(self.root, "correct", "Hours", self.schedule)
        status = self.call("status")
        self.assertFalse(status["ready"])
        self.assertNotEqual(pin, status["pin"])
        self.call("search", words="visits", pin=status["pin"], denied=True)
        history = self.call("search", words="visits", pin=status["pin"], cutoff=2)
        self.assertTrue(history["historical_only"])
        update = self.home / "next.markdown"
        update.write_bytes(b"Visits begin Thursday.")
        request, correction = self.select("correct", "Hours", update)
        self.assertEqual(self.submit(request), correction)
        current = self.call("status")
        self.assertTrue(current["ready"])
        pin = current["pin"]
        self.assertFalse(self.call("search", words="Monday", pin=pin)["hits"])
        self.assertEqual(self.call("search", words="Thursday", pin=pin)["total"], 1)
        old = self.call("passage", revision=spans[0]["revision"], start=0,
                        end=len(self.raw), pin=pin)
        self.assertEqual(old["warning"], "Superseded")
        self.call("preview-draft", pin=pin, draft="Still Monday.", short="Monday.",
                  caveats=["Monday."], citations=[old], denied=True)
        self.assertEqual(self.schedule.read_bytes(), self.raw)

    def test_capacity_and_correction_identity(self):
        path = self.home / "empty seats.txt"
        path.write_bytes(b"Seats left. " + b" " * (16384 - len(b"Seats left. ")))
        _, first = self.select("add", "Seats", path)
        self.assertEqual(first["searchable"], [0, 16384])
        with self.assertRaises(Invalid):
            command.prepare_trial(self.root, "correct", "Seats", path)
        self.assertTrue(self.call("status")["correction_pending"])
        changed = self.home / "replacement.txt"
        changed.write_bytes(b"Sold out.")
        _, record = self.select("correct", "Seats", changed)
        pin = self.call("status")["pin"]
        hit = self.call("search", words="Sold", pin=pin)["hits"][0]
        self.assertEqual(hit["predecessor"], first["receipt"]["revision"])
        self.assertEqual(hit["revision"], record["receipt"]["revision"])
        self.assertNotIn(str(path), (self.root / "registry").read_text())

    def test_invalid_files_and_profile_separation(self):
        for index, data in enumerate((b"\xff", b"\x00", b" ", b"x " * 8192 + b"x",
                                      b"Password: fake")):
            path = self.home / f"rejected{index}.txt"
            path.write_bytes(data)
            with self.assertRaises(Invalid):
                command.prepare_trial(self.root, "add", "Hours", path)
        with self.assertRaises(Invalid):
            command.prepare_trial(self.root, "add", "Hours", self.home / "other.pdf")
        self.call("add", path=str(self.rules), denied=True)
        self.assertEqual(self.call("status")["cutoff"], 0)
        with self.assertRaises(Invalid):
            command.prepare_trial(self.home / ".kaybee-synthetic", "create")
        with gate.locked(self.root, "status") as session:
            self.assertEqual(session.w["policy"]["audience"], "trial")
            self.assertEqual(session.w["policy"]["package"], "0.2.0")
