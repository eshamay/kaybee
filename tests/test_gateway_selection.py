"""Owner selection of synthetic files with single-use local requests."""

from hashlib import sha256
import json
import unittest
from unittest.mock import patch

from kaybee.local import Invalid, check, command, gate, policy, query
from kaybee.local.format import require
from tests.test_gateway_integration import Owner
from tests.test_local_recovery import TARGET
from tests.test_local_store import approve


def write_input(path, data):
    path.write_bytes(data)
    path.chmod(0o600)
    return path


def preview(gateway, **fields):
    """Exercise the local preview helper without exposing it to the client."""
    with gateway.owner("check-draft") as session:
        session.recheck("passage", "check-citations")
        require(session.pin == fields["pin"] and session.w["hold"] is None
                and session.state["pending"] is None)
        return check.preview_draft(query.view(session.selected), **fields)


@unittest.skipUnless(TARGET, "K1 requires the pinned Mac runtime")
class Selection(Owner, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.raw = "# Café\r\nVisits begin Monday.\r\n".encode()
        self.rule = b"No pets."
        self.schedule = write_input(self.parent / "visit schedule.MD", self.raw)
        self.rules = write_input(self.parent / "access.txt", self.rule)

    def select(self, op, label, path):
        ticket, key = self.gateway.select(op, label, path, approve, expires=150)
        self.assertRegex(ticket, r"^[0-9a-f]{64}\Z")
        record = self.call(ticket)
        self.assertEqual(record["receipt"]["key"], key)
        return ticket, record

    def add_files(self):
        _, first = self.select("add", "Hours", self.schedule)
        _, second = self.select("add", "Rules", self.rules)
        pin = self.read()["pin"]
        spans = [self.read("passage", revision=record["receipt"]["revision"],
                           pin=pin, start=0, end=len(raw))
                 for record, raw in ((first, self.raw), (second, self.rule))]
        return pin, spans

    def test_originals_observe_and_replay(self):
        pin, spans = self.add_files()
        self.assertEqual([s["text"].encode() for s in spans], [self.raw, self.rule])
        self.assertEqual(spans[0]["source_sha256"], sha256(self.raw).hexdigest())
        page = self.read("search", pin=pin, words="café pets")
        self.assertEqual({h["source"] for h in page["hits"]}, {"Hours", "Rules"})
        self.assertFalse(self.read("search", pin=pin, words="visitor")["absence_proved"])
        self.assertEqual(self.read("check-citations", pin=pin, citations=spans)["uses"], 2)
        ticket, record = self.select("observe", "Hours", self.schedule)
        self.assertFalse(record["receipt"]["changed"])
        self.assertEqual(record["receipt"]["revision"], spans[0]["revision"])
        with self.assertRaises(ValueError):
            self.call(ticket)
        self.assertEqual(self.read("receipt", handle=record["receipt"]["key"]), record)
        self.assertEqual(self.read()["cutoff"], 3)
        with self.assertRaises(Invalid):
            self.read("search", pin=pin, words="pets")
        self.assertEqual(self.schedule.read_bytes(), self.raw)
        self.assertEqual(self.rules.read_bytes(), self.rule)

    def test_preview_reopens_support_for_both_drafts(self):
        pin, spans = self.add_files()
        fields = dict(pin=pin, citations=spans, draft="The café opens Monday. No pets.",
                      short="Monday. No pets.", caveats=["No pets."])
        result = preview(self.gateway, **fields)
        for key in fields:
            self.assertEqual(result[key], fields[key])
        for key in ("meaning_checked", "reader_reviewed", "delivery_checked"):
            self.assertFalse(result[key])
        for bad in (dict(short="Monday."), dict(caveats=[]), dict(short=fields["draft"]),
                    dict(short="Now.", caveats=["No"]),
                    dict(draft="A\x1bB No pets."), dict(citations=[]),
                    dict(citations=[spans[0], spans[0]]),
                    dict(citations=[dict(spans[0], text="Sunday")])):
            with self.assertRaises(Invalid):
                preview(self.gateway, **(fields | bad))
        self.select("observe", "Rules", self.rules)
        with self.assertRaises(Invalid):
            preview(self.gateway, **fields)

    def test_hold_before_file_access_and_after_rejection(self):
        pin, spans = self.add_files()

        def unreadable(*args, **kwargs):
            witness = json.loads((self.current.directory / "current").read_bytes())
            self.assertEqual(witness["state"]["hold"], ["Hours"])
            raise OSError("Unavailable")

        with patch.object(command, "read_file", side_effect=unreadable):
            with self.assertRaises(OSError):
                self.select("correct", "Hours", self.schedule)
        status = self.read()
        self.assertFalse(status["ready"])
        self.assertNotEqual(pin, status["pin"])
        with self.assertRaises(ValueError):
            self.read("search", words="visits", pin=status["pin"])
        history = self.read("search", words="visits", pin=status["pin"], cutoff=2)
        self.assertTrue(history["historical_only"])
        update = write_input(self.parent / "next.markdown", b"Visits begin Thursday.")
        ticket, correction = self.select("correct", "Hours", update)
        with self.assertRaises(ValueError):
            self.call(ticket)
        self.assertEqual(self.read("receipt", handle=correction["receipt"]["key"]), correction)
        current = self.read()
        self.assertTrue(current["ready"])
        pin = current["pin"]
        self.assertFalse(self.read("search", words="Monday", pin=pin)["hits"])
        self.assertEqual(self.read("search", words="Thursday", pin=pin)["total"], 1)
        old = self.read("passage", revision=spans[0]["revision"], start=0,
                        end=len(self.raw), pin=pin)
        self.assertEqual(old["warning"], "Superseded")
        with self.assertRaises(Invalid):
            preview(self.gateway, pin=pin, draft="Still Monday.", short="Monday.",
                    caveats=["Monday."], citations=[old])
        self.assertEqual(self.schedule.read_bytes(), self.raw)

    def test_capacity_and_correction_identity(self):
        path = write_input(self.parent / "empty seats.txt", b"Seats left. ".ljust(16384))
        _, first = self.select("add", "Seats", path)
        self.assertEqual(first["searchable"], [0, 16384])
        with self.assertRaises(Invalid):
            self.select("correct", "Seats", path)
        self.assertTrue(self.read()["correction_pending"])
        changed = write_input(self.parent / "replacement.txt", b"Sold out.")
        _, record = self.select("correct", "Seats", changed)
        pin = self.read()["pin"]
        hit = self.read("search", words="Sold", pin=pin)["hits"][0]
        self.assertEqual(hit["predecessor"], first["receipt"]["revision"])
        self.assertEqual(hit["revision"], record["receipt"]["revision"])
        self.assertNotIn(str(path), (self.root / "registry").read_text())

    def test_invalid_files_and_profile_separation(self):
        for index, data in enumerate((b"\xff", b"\x00", b" ", b"x " * 8192 + b"x",
                                      b"Password: fake")):
            path = write_input(self.parent / f"rejected{index}.txt", data)
            with self.assertRaises(Invalid):
                self.select("add", "Hours", path)
        pdf = write_input(self.parent / "other.pdf", b"Text")
        with self.assertRaises(Invalid):
            self.select("add", "Hours", pdf)
        with self.assertRaises(Invalid):
            self.read("add", path=str(self.rules))
        self.assertEqual(self.read()["cutoff"], 0)
        with self.assertRaises(Invalid):
            gate.provision(self.parent / ".kaybee-synthetic", "Garden", expires=200,
                           operations=policy.OPERATIONS, synthetic=True, clock=self.clock,
                           witness=self.current)
        with self.gateway.owner("status") as session:
            self.assertEqual(session.w["policy"]["audience"], "synthetic")
            self.assertEqual(session.w["policy"]["package"], policy.PACKAGE)
