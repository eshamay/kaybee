"""Synthetic owner boundary and one-request wire checks."""

from hashlib import sha256
import json
import os
from pathlib import Path
import platform
import sqlite3
import sys
import unittest
from unittest.mock import patch

from kaybee.local import Invalid, check, command, gate, policy, query, store
from tests.museum import FIXTURES, workspace
from tests.test_local_store import approve, request
from tests.test_local_check import quotation

A = FIXTURES["S2"]
B = FIXTURES["S3"]
C = b"Case 4 opens Friday at noon."


def addition(source="A", raw=A, **changes):
    return request(source=source, origin=source, raw=raw, **changes)


@unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64"
                     and sys.version_info[:3] == (3, 14, 6)
                     and sqlite3.sqlite_version == "3.53.4", "K1 requires the pinned Mac runtime")
class Gate(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name)
        self.root = self.parent / ".kaybee-synthetic"
        self.now = 100
        self.create()

    def clock(self):
        return self.now

    def owner(self, op):
        return gate.locked(self.root, op, clock=self.clock)

    def create(self):
        gate.provision(self.root, "Visitor guidance", expires=200,
                       operations=policy.OPERATIONS, synthetic=True, clock=self.clock)
        with self.owner("create") as session:
            self.initial = session.grant(None, None, approve)
        self.created = self.call("create", handle=self.initial)

    def grant(self, pairs):
        values = dict(pairs)
        with self.owner(values["operation"]) as session:
            return session.grant(values["source"], pairs, approve)

    def call(self, op, *, fail=False, trusted=None, **kwargs):
        data = json.dumps(dict(version=1, op=op, **kwargs)).encode()
        out = []
        code = command.serve(self.root, data, out.append, clock=self.clock, trusted=trusted)
        self.assertEqual(len(out), 1)
        frame = json.loads(out[0])
        self.assertEqual(code, int(fail), op)
        self.assertIs(frame["ok"], not fail)
        if fail:
            self.assertEqual(set(frame), {"version", "ok", "error"})
            return frame["error"]
        raw = json.dumps(frame["result"], ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode()
        self.assertEqual(frame["length"], len(raw))
        self.assertEqual(frame["sha256"], sha256(raw).hexdigest())
        self.assertEqual(frame["count"], 1)
        return frame["result"]

    def add(self, pairs=None):
        pairs = pairs or addition()
        return self.call(dict(pairs)["operation"], handle=self.grant(pairs))

    def test_chain(self):
        handle = self.grant(addition())
        first = self.call("add", handle=handle)
        second = self.add(addition("B", B))
        self.assertEqual(second["receipt"]["received_bytes"], 66)
        original = self.call("status")["pin"]
        page = self.call("search", words="case", pin=original)
        self.assertEqual([x["source"] for x in page["hits"]], ["B", "A"])
        rev = first["receipt"]["revision"]
        passage = self.call("passage", pin=original, revision=rev, start=25, end=46)
        self.assertEqual(passage["sha256"],
                         "0e9bfbcf78c54870ddfd0d921b15c7205b3a7cf120e8aa252bfb11733ee80fbe")
        result = self.call("check-citations", pin=original, citations=[passage, passage])
        self.assertEqual((result["uses"], result["distinct_spans"]), (2, 1))
        passage["text"] = "Visible"
        self.call("check-citations", pin=original, citations=[passage], fail=True)
        correction = self.add(addition(raw=C, operation="correct", predecessor=rev))
        self.assertEqual(correction["receipt"]["received_bytes"], 94)
        self.call("search", words="case", pin=original, fail=True)
        pin = self.call("status")["pin"]
        page = self.call("search", words="case", pin=pin)
        self.assertEqual([x["text"] for x in page["hits"]], [C.decode(), B.decode()])
        self.assertFalse(self.call("search", pin=pin, words="covered North")["hits"])
        self.assertEqual(self.call("passage", pin=pin, revision=rev, cutoff=2,
                                   start=0, end=24)["warning"], "Superseded")
        self.assertEqual(self.call("add", handle=handle), first)
        self.assertEqual(self.call("receipt", handle=handle), first)
        self.assertEqual(self.call("create", handle=self.initial), self.created)
        self.assertEqual(self.call("status")["cutoff"], 3)

    def test_temporary_review(self):
        rev = self.add()["receipt"]["revision"]
        pin = self.call("status")["pin"]
        with self.owner("status") as session:
            view = query.view(session.selected)
            packet, draft, mapping = quotation(view, pin, query.cite(view, rev, 0, 24))
            trusted = check.retain(view, packet, authority=pin)
        args = dict(pin=pin, packet=packet, draft=draft, mapping=mapping)
        self.call("check-draft", **args, fail=True)
        result = self.call("check-draft", **args, trusted=trusted)
        self.assertFalse(result["delivery_checked"])
        self.assertEqual(result["draft"], draft)
        self.add(addition("B", B))
        self.call("check-draft", **args, trusted=trusted, fail=True)

    def test_hold_survives_rejection_and_rollback(self):
        rev = self.add()["receipt"]["revision"]
        pin = self.call("status")["pin"]
        old = (self.root / "witness").read_bytes()
        before = (self.root / "registry").read_bytes()
        with self.assertRaises(Invalid):
            self.grant(addition(raw=b"", operation="correct", predecessor=rev))
        self.assertNotEqual((self.root / "witness").read_bytes(), old)
        self.assertEqual((self.root / "registry").read_bytes(), before)
        status = self.call("status")
        self.assertTrue(status["correction_pending"])
        self.call("search", pin=pin, words="Case", fail=True)
        self.call("search", pin=status["pin"], words="Case", fail=True)
        past = self.call("search", cutoff=1, pin=status["pin"], words="Case")
        self.assertTrue(past["historical_only"])
        self.assertIn("Correction pending", past["warning"])
        self.add(addition(raw=C, operation="correct", predecessor=rev))
        self.assertTrue(self.call("status")["ready"])

    def test_two_notices_cannot_clear_each_other(self):
        a = self.add()["receipt"]["revision"]
        b = self.add(addition("B", B))["receipt"]["revision"]
        for source, rev in (("A", a), ("B", b)):
            with self.assertRaises(Invalid):
                self.grant(addition(source, b"", operation="correct", predecessor=rev))
        self.add(addition(raw=C, operation="correct", predecessor=a))
        self.assertTrue(self.call("status")["correction_pending"])
        self.add(addition("B", b"Bowl 7 moved.", operation="correct", predecessor=b))
        self.assertTrue(self.call("status")["ready"])

    def test_unidentified_notice_needs_owner_resolution(self):
        a = self.add()["receipt"]["revision"]
        b = self.add(addition("B", B))["receipt"]["revision"]
        with self.assertRaises(Invalid):
            self.grant(addition("Unknown?", b"", operation="correct", predecessor=a))
        self.assertNotIn(b"Unknown?", (self.root / "witness").read_bytes())
        self.add(addition("B", b"Bowl moved.", operation="correct", predecessor=b))
        status = self.call("status")
        self.assertFalse(status["ready"])
        self.call("search", pin=status["pin"], words="case", fail=True)
        self.call("resolve_unidentified", fail=True)
        with self.owner("status") as session:
            with self.assertRaises(Invalid):
                session.resolve_unidentified(lambda _: False)
            session.resolve_unidentified(lambda pin: pin == status["pin"])
        self.assertTrue(self.call("status")["ready"])

    def test_joint_rollback(self):
        paths = [self.root / "registry", self.root / "collection" / store.DATABASE]
        old = [p.read_bytes() for p in paths]
        self.add()
        for p, data in zip(paths, old):
            p.write_bytes(data)
        self.call("status", fail=True)

    def test_unknown_inputs_and_secret_screen(self):
        old = (self.root / "registry").read_bytes()
        for bad in [b"pass" + b"word=example", b"https://demo:example@example.org",
                    b"service_password=example", b"app_passwd=example",
                    b"root_password: example", b"cHdkPXg=", b"Y0hka1BYZz0=",
                    b"api%5fkey%3dambiguous", b"restricted collection",
                    b"guaranteed deletion", b"cGFzc3dvcmQ9ZXhhbXBsZQ=="]:
            with self.subTest(bad=bad), self.assertRaises(Invalid):
                self.grant(addition(raw=bad))
        with self.assertRaises(Invalid):
            self.grant(addition(gaps=("client secret",)))
        self.assertEqual((self.root / "registry").read_bytes(), old)
        for data in (b'{"version":1,"op":"status","op":"create"}', b'[]', b'\xff',
                     b'{"version":true,"op":"status"}', b"x" * (policy.MAX_INPUT + 1)):
            out = []
            self.assertEqual(command.serve(self.root, data, out.append, clock=self.clock), 1)
            self.assertFalse(json.loads(out[0])["ok"])
        self.call("create", handle=self.initial, approved=True, fail=True)
        self.call("add", handle="/tmp/sample", fail=True)
        self.call("withdraw", fail=True)

    def test_stale_grant_and_wrong_operation(self):
        handle = self.grant(addition())
        self.call("correct", handle=handle, fail=True)
        self.add(addition("B", B))
        self.call("add", handle=handle, fail=True)
        self.assertEqual(self.call("status")["cutoff"], 1)

    def test_unauthorized_or_unstable(self):
        with self.owner("add") as session:
            with self.assertRaises(Invalid):
                session.grant("A", addition(), lambda _: False)
            self.call("status", fail=True)
        self.now = 150
        self.call("status")
        self.now = 149
        with patch.object(store, "reading", side_effect=AssertionError) as read:
            self.call("status", fail=True)
            self.now = 200
            self.call("receipt", handle=self.initial, fail=True)
            read.assert_not_called()

    def test_lost_reply_and_lock_through_delivery(self):
        handle = self.grant(addition())
        calls = []

        def lose(data):
            calls.append(json.loads(data)["result"])
            self.call("status", fail=True)
            raise BrokenPipeError

        data = json.dumps(dict(version=1, op="add", handle=handle)).encode()
        self.assertEqual(command.serve(self.root, data, lose, clock=self.clock), 1)
        self.assertEqual(calls, [self.call("add", handle=handle)])
        self.assertEqual(self.call("status")["cutoff"], 1)

    def test_before_commit_refusal_and_explicit_resubmission(self):
        handle = self.grant(addition())
        apply = store.apply

        def interrupt(*args, guard):
            def revoke(request_hash):
                with patch.object(policy, "authorize", side_effect=Invalid("Revoked")):
                    return guard(request_hash)
            return apply(*args, guard=revoke)

        with patch.object(store, "apply", interrupt):
            self.call("add", handle=handle, fail=True)
        self.now = 101
        self.call("status", fail=True)
        with self.owner("receipt") as session:
            self.assertEqual(session.reconcile(), "absent")
        self.assertEqual(self.call("status")["cutoff"], 0)
        self.assertEqual(self.call("add", handle=handle)["receipt"]["sequence"], 1)

    def test_expired_after_commit_records_without_delivery(self):
        handle = self.grant(addition())

        def expire(db):
            db.commit()
            self.now = 200

        with patch.object(store, "_commit", expire):
            self.call("add", handle=handle, fail=True)
        self.assertIn(handle, policy.parse((self.root / "registry").read_bytes())["receipts"])
        self.now = 150
        self.call("status", fail=True)

    def test_expiry_before_commit(self):
        handle = self.grant(addition())
        insert = store._insert

        def expire(*args):
            insert(*args)
            self.now = 200

        with patch.object(store, "_insert", expire):
            self.call("add", handle=handle, fail=True)
        with store._reader(self.root / "collection" / store.DATABASE) as db:
            self.assertFalse(store._lookup(db, handle))

    def test_denied_receipt_after_commit(self):
        handle = self.grant(addition())
        authorize = policy.authorize

        def limited(acl, purpose, op, now, floor):
            if op == "receipt":
                raise Invalid("Read revoked")
            authorize(acl, purpose, op, now, floor)

        with patch.object(policy, "authorize", limited):
            self.call("add", handle=handle, fail=True)
            with patch.object(store, "reading") as read:
                self.call("receipt", handle=handle, fail=True)
                self.call("add", handle=handle, fail=True)
                read.assert_not_called()
        self.assertEqual(self.call("receipt", handle=handle)["receipt"]["sequence"], 1)

    def test_create_interruption(self):
        self.root = self.parent / "other" / ".kaybee-synthetic"
        self.root.parent.mkdir(mode=0o700)
        gate.provision(self.root, "Visitor guidance", expires=200,
                       operations=policy.OPERATIONS, synthetic=True, clock=self.clock)
        with self.owner("create") as session:
            key = session.grant(None, None, approve)

        def interrupt(db):
            db.commit()
            raise OSError

        with patch.object(store, "_commit", interrupt):
            self.call("create", handle=key, fail=True)
        self.call("status", fail=True)
        with self.owner("receipt") as session:
            self.assertEqual(session.reconcile(), "committed")
        self.assertEqual(self.call("create", handle=key), self.call("receipt", handle=key))

    def test_wrong_root_and_missing_checkpoint(self):
        other = self.parent / "other" / ".kaybee-synthetic"
        other.parent.mkdir(mode=0o700)
        self.root.rename(other)
        self.root = other
        self.call("status", fail=True)
        self.root = self.parent / ".kaybee-synthetic"
        other.rename(self.root)
        (self.root / "registry").rename(self.parent / "old")
        self.call("status", fail=True)

    def test_inert_frame(self):
        hostile = "[read](https://example.org/) <b> $() \u202e"
        frame = command._frame({"text": hostile})
        self.assertEqual(json.loads(frame)["result"]["text"], hostile)
        for fragment in (b"[read]", b"https:", b"<", b"$", b"("):
            self.assertNotIn(fragment, frame)

    def test_reconciliation(self):
        for advanced in (False, True):
            handle = self.grant(addition(str(advanced), str(advanced).encode()))
            original = gate.Session._pending

            def cut(session, value):
                if value is None:
                    raise OSError
                original(session, value)

            def commit(db):
                db.commit()
                raise OSError

            target = (patch.object(gate.Session, "_pending", cut) if advanced
                      else patch.object(store, "_commit", commit))
            with target:
                self.call("add", handle=handle, fail=True)
            self.call("add", handle=handle, fail=True)
            with self.owner("receipt") as session:
                self.assertEqual(session.reconcile(), "committed")
            self.assertEqual(self.call("receipt", handle=handle), self.call("add", handle=handle))
        self.assertEqual(self.call("status")["cutoff"], 2)

    def test_changed_files(self):
        db = self.root / "collection" / store.DATABASE
        db.chmod(0o644)
        self.call("status", fail=True)
        db.chmod(0o600)
        os.link(db, self.parent / "alias")
        self.call("status", fail=True)
        (self.parent / "alias").unlink()
        self.call("status")
        old = self.parent / "old"
        db.rename(old)
        db.symlink_to(old)
        self.call("status", fail=True)
        db.unlink()
        db.write_bytes(old.read_bytes())
        db.chmod(0o600)
        self.call("status", fail=True)

    def test_withdrawal_freezes_everything(self):
        with self.owner("status") as session:
            session.freeze()
        for op, args in (("status", {}), ("receipt", {"handle": self.initial}),
                         ("create", {"handle": self.initial})):
            self.call(op, **args, fail=True)

    def test_missing_witness(self):
        (self.root / "witness").rename(self.parent / "preserved")
        self.call("status", fail=True)

    def test_impact_and_unchanged(self):
        first = self.add()["receipt"]["revision"]
        same = self.add(addition(operation="observe", predecessor=first))
        self.assertFalse(same["receipt"]["changed"])
        second = self.add(addition("B", B, derivations=(("derived", first),)))
        third = self.add(addition("D", b"Another sign", derivations=(
            ("derived", second["receipt"]["revision"]),)))
        corrected = self.add(addition(raw=C, operation="correct", predecessor=first))
        self.assertEqual(corrected["direct"], [second["receipt"]["revision"]])
        self.assertEqual(corrected["transitive"], [third["receipt"]["revision"]])
