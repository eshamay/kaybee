"""One request per local connection, using synthetic owner and client data."""

from contextlib import closing, redirect_stderr, redirect_stdout
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path
import platform
import socket
import sqlite3
import sys
import unittest
from unittest.mock import patch

from kaybee.local import Invalid, access, command, gate, policy, recovery, store, witness
from tests.museum import workspace
from tests.test_local_store import approve, request


REPORT = "Café shutters stay closed.\r\n".encode()
LABEL = "West wing"


@unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64"
                     and sys.version_info[:3] == (3, 14, 6)
                     and sqlite3.sqlite_version == "3.53.4", "K1 requires the pinned Mac runtime")
class LocalAccess(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(self.listener.close)
        self.endpoint = str(self.folder / "s")
        self.listener.bind(self.endpoint)
        self.listener.listen(1)
        self.listener.settimeout(3)
        self.now = 100
        self.enabled = True
        self.root = self.folder / ".kaybee-owner"
        self.gateway = self.profile(self.root, os.getuid())
        create, self.first_key = self.gateway.prepare("create", None, None, approve, expires=150)
        self.assertEqual(self.call(create)["key"], self.first_key)

    def profile(self, root, uid):
        current = witness.Witness.new(root.parent / "authority")
        copies = root.parent / "snapshots"
        copies.mkdir(mode=0o700)

        def clock():
            return self.now

        gate.provision(root, "Visitors", expires=200, operations=policy.OPERATIONS,
                       synthetic=True, clock=clock, witness=current, peer_uid=uid)
        return access.Gateway(root, current, recovery.Vault(copies), uid,
                              lambda: self.enabled, clock=clock)

    def exchange(self, data, gateway=None):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(3)
            client.connect(self.endpoint)
            peer, _ = self.listener.accept()
            with peer:
                client.sendall(data)
                client.shutdown(socket.SHUT_WR)
                log = StringIO()
                with redirect_stdout(log), redirect_stderr(log):
                    (gateway or self.gateway).serve(peer)
                self.assertEqual(log.getvalue(), "")
            with client.makefile("rb") as stream:
                return stream.read()

    def call(self, handle):
        self.assertRegex(handle, r"^[0-9a-f]{64}\Z")
        wire = self.exchange(handle.encode())
        self.assertEqual(wire.count(b"\n"), 1)
        frame = json.loads(wire.decode("ascii"))
        self.assertIs(frame["ok"], True)
        self.assertEqual((frame["version"], frame["count"]), (1, 1))
        result = frame["result"]
        raw = json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        self.assertEqual(frame["length"], len(raw))
        self.assertEqual(frame["sha256"], sha256(raw).hexdigest())
        return result

    def denied(self, data, gateway=None):
        wire = self.exchange(data.encode() if isinstance(data, str) else data, gateway)
        self.assertEqual(json.loads(wire), {
            "version": 1, "ok": False, "error": "Withheld. Ask the owner to check access and state."})

    def read(self, op="status", **args):
        return self.gateway.authorize(dict(version=1, op=op, **args), expires=180)

    def add(self):
        fields = request(source=LABEL, raw=REPORT)
        return self.gateway.prepare("add", LABEL, fields, approve, expires=150)

    def effects(self):
        path = self.root / "collection" / "local.sqlite3"
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            events = db.execute("SELECT sequence,key FROM events ORDER BY sequence").fetchall()
            originals = db.execute("SELECT raw FROM originals ORDER BY rowid").fetchall()
        return events, originals

    def test_protocol_has_no_alternate_commands_or_approval(self):
        handle, key = self.add()
        before = (self.root / "registry").read_bytes()
        with patch.object(gate, "_load", side_effect=AssertionError) as load:
            for data in (b"", handle[:-1], handle + "\n", handle + handle, b"A" * 64,
                         b"\xff" * 64, b"0" * 64, key, b"approved", b"backup", b"restore",
                         b"../registry", b'{"op":"status","op":"create","approved":true}'):
                with self.subTest(length=len(data)):
                    self.denied(data)
            load.assert_not_called()
        for op in ("freeze", "restore", "resolve_unidentified", "reconcile", "add", "create"):
            with self.subTest(op=op), self.assertRaises(Invalid):
                self.read(op, handle=key)
        data = json.dumps(dict(version=1, op="add", handle=key)).encode()
        out = []
        self.assertEqual(command.serve(self.root, data, out.append, clock=lambda: self.now), 1)
        self.assertIs(json.loads(out[0])["ok"], False)
        with self.assertRaises(Invalid), gate.locked(self.root, "add", clock=lambda: self.now):
            self.fail("An owner profile opened without its external witness")
        with self.gateway.owner("add") as session, self.assertRaises(Invalid):
            session.submit(key)
        self.assertEqual((self.root / "registry").read_bytes(), before)
        self.assertEqual(self.effects(), ([], []))

    def test_kernel_peer_mismatch(self):
        other = self.folder / "second"
        other.mkdir(mode=0o700)
        root = other / ".kaybee-owner"
        gateway = self.profile(root, os.getuid() + 1)
        handle, _ = gateway.prepare("create", None, None, approve, expires=150)
        with patch.object(gate, "_load", side_effect=AssertionError) as load:
            self.denied(handle, gateway)
            load.assert_not_called()
        self.assertFalse((root / "collection").exists())

    def test_strict_consent_and_no_retained_rejection(self):
        fields = request(source=LABEL, raw=REPORT)
        before = (self.root / "registry").read_bytes()
        hidden = "unreleased%20pass%77ord%3Dsample"
        for pairs, consent in ((fields, lambda _: 1), (fields, lambda _: "approved"),
                               (fields + (("raw", b"Changed"),), approve),
                               (fields + (("location", "elsewhere"),), approve),
                               (request(source=LABEL, limitations=(hidden,)), approve)):
            with self.assertRaises(Invalid):
                self.gateway.prepare("add", LABEL, pairs, consent, expires=150)
        self.assertEqual((self.root / "registry").read_bytes(), before)
        for path in self.folder.rglob("*"):
            if path.is_file():
                self.assertNotIn(hidden.encode(), path.read_bytes())
        self.assertEqual(self.effects(), ([], []))

    def test_changed_staged_report_refused(self):
        handle, _ = self.add()
        registry = self.root / "registry"
        staged = registry.read_bytes()
        self.assertEqual(staged.count(b"closed"), 1)
        registry.write_bytes(staged.replace(b"closed", b"opened"))
        with patch.object(store, "apply") as write:
            self.denied(handle)
            write.assert_not_called()
        self.assertEqual(self.effects(), ([], []))

    def test_consent_crossing_deadline_cannot_stage_content(self):
        before = (self.root / "registry").read_bytes()

        def expire(_):
            self.now = 150
            return True

        fields = request(source=LABEL, raw=REPORT)
        with self.assertRaises(Invalid):
            self.gateway.prepare("add", LABEL, fields, expire, expires=150)
        self.assertEqual(self.now, 150)
        self.assertEqual((self.root / "registry").read_bytes(), before)
        self.assertEqual(self.effects(), ([], []))

    def test_disconnect_during_consent_cannot_stage_content(self):
        before = (self.root / "registry").read_bytes()
        selected = self.folder / "availability.txt"
        selected.write_bytes(REPORT)
        selected.chmod(0o600)
        approvals = []

        def disconnect(digest):
            approvals.append(digest)
            self.gateway.disconnect()
            return True

        with self.assertRaises(Invalid):
            self.gateway.select("add", LABEL, selected, disconnect, expires=150)
        self.assertEqual(len(approvals), 1)
        self.assertEqual((self.root / "registry").read_bytes(), before)
        self.assertEqual(self.effects(), ([], []))

    def test_one_effect_and_separate_receipt_authority(self):
        handle, key = self.add()
        answer = self.call(handle)
        self.assertEqual(answer["receipt"]["key"], key)
        self.denied(handle)
        self.denied(key)
        lookup = self.read("receipt", handle=key)
        self.assertEqual(self.call(lookup), answer)
        self.denied(lookup)
        self.assertEqual(self.effects(), ([(1, key)], [(REPORT,)]))

    def test_read_cannot_be_redirected_or_cross_a_change(self):
        pin = self.call(self.read())["pin"]
        stale = self.read("search", words="shutters", pin=pin)
        self.call(self.add()[0])
        self.denied(stale)
        query = dict(version=1, op="search", words="absent", pin=self.call(self.read())["pin"])
        read = self.gateway.authorize(query, expires=150)
        query["words"] = "shutters"
        self.assertEqual(self.call(read)["hits"], [])
        page = self.call(self.read("search", pin=query["pin"], words="shutters"))
        self.assertEqual(page["hits"][0]["text"].encode(), REPORT)

    def test_notice_precedes_acquisition_and_invalidates_outstanding_handles(self):
        self.call(self.add()[0])
        pin = self.call(self.read())["pin"]
        search = self.read("search", words="shutters", pin=pin)
        lookup = self.read("receipt", handle=self.first_key)
        before = (self.root / "registry").read_bytes()
        holds = []

        def interrupted():
            current = json.loads((self.folder / "authority" / "current").read_bytes())
            holds.append(current["state"]["hold"])
            raise OSError("Replacement withheld")

        with self.assertRaises(OSError):
            self.gateway.prepare("correct", LABEL, interrupted, approve, expires=150)
        self.assertEqual(holds, [[LABEL]])
        self.assertEqual((self.root / "registry").read_bytes(), before)
        self.denied(search)
        self.denied(lookup)
        status = self.call(self.read())
        self.assertTrue(status["correction_pending"])
        self.assertNotEqual(status["pin"], pin)
        self.denied(self.read("search", words="shutters", pin=status["pin"]))
        history = self.call(self.read("search", words="shutters", pin=status["pin"], cutoff=1))
        self.assertIs(history["historical_only"], True)
        self.assertIn("Correction pending", history["warning"])
        self.assertEqual(history["as_recorded"]["hits"][0]["text"].encode(), REPORT)

    def test_disconnect_drops_grants(self):
        write, _ = self.add()
        read = self.read()
        self.gateway.disconnect()
        self.denied(write)
        self.denied(read)
        self.assertEqual(self.effects(), ([], []))

    def test_freeze_cancels_writes_reads_and_receipt_replay(self):
        write, _ = self.add()
        read = self.read()
        lookup = self.read("receipt", handle=self.first_key)
        self.gateway.freeze()
        with patch.object(store, "reading") as read_store:
            for handle in (write, read, lookup):
                self.denied(handle)
            with self.assertRaises(Invalid):
                self.read()
            current = self.gateway.witness
            restarted = access.Gateway(self.root, witness.Witness(current.directory, current.pin),
                                       self.gateway.vault, os.getuid(), lambda: True,
                                       clock=lambda: self.now)
            with self.assertRaises(Invalid):
                restarted.authorize(dict(version=1, op="receipt", handle=self.first_key), expires=180)
            read_store.assert_not_called()
        self.assertEqual(self.effects(), ([], []))

    def test_deadline_and_clock_reversal(self):
        write, _ = self.add()
        read = self.read()
        self.now = 150
        self.denied(write)
        self.now = 149
        self.denied(read)
        self.assertEqual(self.effects(), ([], []))

    def test_unverified_deployment_stops_before_profile(self):
        handle, _ = self.add()
        self.enabled = 1
        with patch.object(gate, "_load", side_effect=AssertionError) as load:
            self.denied(handle)
            load.assert_not_called()
        self.assertEqual(self.effects(), ([], []))

    def test_deadline_after_insert_aborts_commit(self):
        handle, _ = self.add()
        insert = store._insert

        def expire(*args):
            insert(*args)
            self.now = 150

        with patch.object(store, "_insert", expire):
            self.denied(handle)
        self.assertEqual(self.now, 150)
        self.assertEqual(self.effects(), ([], []))
        with self.gateway.owner("receipt") as session:
            self.assertEqual(session.reconcile(), "absent")
        self.denied(handle)
        self.assertEqual(self.call(self.read())["cutoff"], 0)

    def test_withdrawal_at_final_guard(self):
        handle, _ = self.add()
        apply = store.apply

        def withdraw(*args, guard):
            def check(request_digest):
                self.enabled = False
                return guard(request_digest)
            return apply(*args, guard=check)

        with patch.object(store, "apply", withdraw):
            self.denied(handle)
        self.assertIs(self.enabled, False)
        self.assertEqual(self.effects(), ([], []))

    def test_expiry_at_commit_accounts_without_disclosure(self):
        handle, key = self.add()
        commit = store._commit

        def expire(db):
            commit(db)
            self.now = 150

        with patch.object(store, "_commit", expire):
            self.denied(handle)
        self.assertEqual(self.now, 150)
        self.assertEqual(self.effects(), ([(1, key)], [(REPORT,)]))
        state = json.loads((self.root / "registry").read_bytes())
        self.assertIsNone(state["pending"])
        self.assertEqual(set(state["receipts"]), {self.first_key, key})
        result = self.call(self.read("receipt", handle=key))
        self.assertEqual(result, state["receipts"][key])
        self.denied(handle)
        self.assertEqual(self.effects(), ([(1, key)], [(REPORT,)]))

    def test_deployment_revoked_after_commit(self):
        handle, key = self.add()
        commit = store._commit

        def withdraw(db):
            commit(db)
            self.enabled = False

        with patch.object(store, "_commit", withdraw):
            self.denied(handle)
        self.assertIs(self.enabled, False)
        self.assertEqual(self.effects(), ([(1, key)], [(REPORT,)]))
        state = json.loads((self.root / "registry").read_bytes())
        self.assertIsNone(state["pending"])
        self.assertEqual(state["receipts"][key]["receipt"]["sequence"], 1)
        self.enabled = True
        with self.assertRaises(Invalid):
            self.read("receipt", handle=key)

    def test_receipt_revoked_during_framing(self):
        handle, key = self.add()
        self.call(handle)
        lookup = self.read("receipt", handle=key)
        frame = command._frame

        def withdraw(result):
            data = frame(result)
            self.enabled = False
            return data

        with patch.object(command, "_frame", withdraw):
            self.denied(lookup)
        self.assertIs(self.enabled, False)
        self.assertEqual(self.effects(), ([(1, key)], [(REPORT,)]))

    def test_internal_error_does_not_disclose_content(self):
        self.call(self.add()[0])
        search = self.read("search", words="shutters", pin=self.call(self.read())["pin"])
        error = RuntimeError(LABEL, REPORT, str(self.root))
        with patch.object(command, "_frame", side_effect=error) as frame:
            self.denied(search)
            frame.assert_called_once()
        self.denied(search)
