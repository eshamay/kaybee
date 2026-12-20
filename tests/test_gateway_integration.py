"""Disposable owner, client and recovery integration. No installed profile."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import unittest
from unittest.mock import patch

from kaybee.local import Invalid, access, gate, policy, query, recovery, viewer, witness
from plugins.kaybee import channel
from tests.museum import workspace
from tests.test_local_check import quotation
from tests.test_local_recovery import TARGET
from tests.test_local_store import approve, request
from tests.test_verify_install import fixture
from tools.verify_install import Deployment


class Owner:
    def setUp(self):
        temp = workspace()
        self.addCleanup(temp.cleanup)
        self.parent = Path(temp.name)
        self.root = self.parent / ".kaybee-owner"
        self.endpoint = str(self.parent / "s")
        self.listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.listener.close)
        self.listener.bind(self.endpoint)
        self.listener.listen(1)
        self.listener.settimeout(5)
        self.now = 100
        self.current = witness.Witness.new(self.parent / "current authority")
        gate.provision(self.root, "Garden", operations=policy.OPERATIONS, expires=200,
                       clock=self.clock, synthetic=True, witness=self.current)
        copies = self.parent / "copies"
        copies.mkdir(mode=0o700)
        self.vault = recovery.Vault(copies)
        self.deployment = lambda: True
        self.restart()
        create, self.created = self.gateway.prepare("create", None, None, approve, expires=150)
        self.initial = self.call(create)

    def clock(self):
        return self.now

    def restart(self):
        self.current = witness.Witness(self.current.directory, self.current.pin)
        self.gateway = access.Gateway(self.root, self.current, self.vault, os.getuid(),
                                      self.deployment, clock=self.clock)

    def call(self, handle):
        with socket.socket(socket.AF_UNIX) as client, ThreadPoolExecutor(1) as executor:
            client.connect(self.endpoint)
            peer, _ = self.listener.accept()
            served = executor.submit(self.gateway.serve, peer)
            result = channel.request(client, os.getuid(), handle)
            self.assertEqual(served.result(), 0)
            return result["result"]

    def read(self, op="status", **args):
        ticket = self.gateway.authorize(dict(version=1, op=op, **args), expires=180)
        return self.call(ticket)

    def prepare(self, **args):
        pairs = request(**args)
        fields = dict(pairs)
        return self.gateway.prepare(fields["operation"], fields["source"], pairs, approve,
                                    expires=150)


@unittest.skipUnless(TARGET, "K1 requires the pinned Mac runtime")
class Integrated(Owner, unittest.TestCase):
    def test_another_process_only_receives_the_approved_result(self):
        handle = self.gateway.authorize(dict(version=1, op="status"), expires=150)
        with subprocess.Popen([sys.executable, "-B", "-m", "tests.test_gateway_integration",
                               self.endpoint], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE) as client:
            try:
                peer, _ = self.listener.accept()
                self.assertEqual(access._peer(peer), (os.getuid(), client.pid))
                client.stdin.write(handle.encode())
                client.stdin.flush()
                self.assertEqual(self.gateway.serve(peer), 0)
                out, err = client.communicate(timeout=10)
                self.assertEqual((client.returncode, err), (0, b""))
                self.assertEqual(json.loads(out), self.read())
            finally:
                if client.poll() is None:
                    client.kill()

    def test_client_checks_peer_before_disclosing_handle(self):
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(self.endpoint)
            peer, _ = self.listener.accept()
            with peer, self.assertRaises(ValueError):
                try:
                    channel.request(client, os.getuid() + 1, "f" * 64)
                finally:
                    self.assertEqual(peer.recv(65), b"")

    def test_bad_reply_never_triggers_a_retry(self):
        for data in (b"{}", b'{"ok":true,"ok":false}\n', b"{}\n{}\n",
                     b'{"version":1,"count":1,"ok":true,"result":{},"length":2,"sha256":"a"}\n'):
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(self.endpoint)
                peer, _ = self.listener.accept()
                with peer:
                    peer.sendall(data)
                    peer.shutdown(socket.SHUT_WR)
                    with self.assertRaises(ValueError):
                        channel.request(client, os.getuid(), "f" * 64)
                    self.assertEqual(peer.recv(65), b"f" * 64)
                    self.assertEqual(peer.recv(1), b"")

    def test_expiry_between_partial_writes_withholds_remainder(self):
        class ShortWrite(socket.socket):
            def send(stream, data):
                sent = super().send(data[:8])
                self.now = 150
                return sent

        ticket = self.gateway.authorize(dict(version=1, op="status"), expires=150)
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(self.endpoint)
            peer, _ = self.listener.accept()
            client.sendall(ticket.encode())
            client.shutdown(socket.SHUT_WR)
            self.assertEqual(self.gateway.serve(ShortWrite(fileno=peer.detach())), 1)
            with client.makefile("rb") as stream:
                self.assertEqual(stream.read(), b'{"versio')
        self.assertEqual(self.read()["cutoff"], 0)

    def test_selected_bytes_viewer_and_input_refusals(self):
        path = self.parent / "Notice.md"
        original = "Café is closed.\r\n".encode()
        path.write_bytes(original)
        path.chmod(0o600)
        alias = self.parent / "alias.md"
        for link in (alias.symlink_to, alias.hardlink_to):
            link(path)
            with self.assertRaises(Invalid):
                self.gateway.select("add", "notice", alias, approve, expires=150)
            alias.unlink()
        def inspect(review):
            self.assertEqual(review["fields"]["raw"], original)
            self.assertEqual(review["fields"]["source"], "notice")
            self.assertEqual(review["instance"], self.initial["instance"])
            review["fields"]["raw"] = b"Substituted"
            return True

        handle, key = self.gateway.select("add", "notice", path, inspect, expires=150)
        path.write_bytes(b"Changed after selection")
        answer = self.call(handle)
        self.assertEqual(answer, self.read("receipt", handle=key))
        span = self.read("passage", pin=self.read()["pin"], start=0, end=len(original),
                         revision=answer["receipt"]["revision"])
        self.assertEqual(span["text"].encode(), original)
        self.assertEqual(span["sha256"], sha256(original).hexdigest())
        with self.gateway.owner("check-draft") as session:
            packet, draft, mapping = quotation(query.view(session.selected), session.pin, span)
            screen = viewer.Viewer(session, packet, lambda *_: True)
            output = BytesIO()
            checked = screen.deliver(session, "visitor", draft, mapping, output)
            self.assertEqual(output.getvalue(), original)
            self.assertTrue(checked["delivery_checked"])
            self.assertFalse(checked["meaning_checked"])

    def test_lost_correction_reply_restore_and_child_write(self):
        old = self.call(self.prepare(raw=b"Gate closed.")[0])["receipt"]["revision"]
        handle, key = self.prepare(operation="correct", predecessor=old, raw=b"Gate at noon.")
        with patch.object(access.command, "_frame", side_effect=OSError), self.assertRaises(ValueError):
            self.call(handle)
        self.restart()
        self.assertEqual(self.read()["last_verified_cutoff"], 2)
        with self.gateway.owner("status") as session:
            child = self.vault.restore(session, approve)
        self.restart()
        receipt = self.read("receipt", handle=key)
        self.assertEqual(receipt["receipt"]["sequence"], 2)
        status = self.read()
        self.assertEqual(status["instance"], child.instance)
        self.assertNotEqual(status["instance"], self.initial["instance"])
        self.assertEqual(self.read("search", pin=status["pin"], words="noon")["total"], 1)
        historical = self.read("passage", pin=status["pin"], cutoff=1, revision=old,
                               start=0, end=12)
        self.assertEqual((historical["text"], historical["warning"]), ("Gate closed.", "Superseded"))
        self.assertEqual(historical["instance"], self.initial["instance"])
        self.call(self.prepare(source="b", origin="b", raw=b"New child.")[0])
        self.restart()
        with self.gateway.owner("status") as session:
            self.vault.restore(session, approve)
        self.assertEqual(self.read("receipt", handle=key), receipt)
        self.assertEqual(self.read()["cutoff"], 3)
        with self.assertRaises(ValueError):
            self.call(handle)

    def test_failed_backup_holds_further_writes(self):
        handle, key = self.prepare()
        with patch.object(self.vault, "read", side_effect=PermissionError):
            result = self.call(handle)
        self.assertEqual(result, self.read("receipt", handle=key))
        status = self.read()
        self.assertTrue(status["backup_pending"])
        self.assertEqual(status["last_verified_cutoff"], 0)
        with self.assertRaises(Invalid):
            self.prepare(source="b", origin="b")
        with self.gateway.owner("status") as session:
            self.assertFalse(self.vault.backup(session)["encrypted"])
        self.assertTrue(self.read()["ready"])

    def test_cancel_and_contention_consume_only_the_presented_ticket(self):
        cancelled, _ = self.prepare()
        other, _ = self.prepare()
        self.assertTrue(self.gateway.cancel(cancelled))
        self.assertFalse(self.gateway.cancel(cancelled))
        with self.assertRaises(ValueError):
            self.call(cancelled)
        with self.gateway.owner("status"), self.assertRaises(ValueError):
            self.call(other)
        with self.assertRaises(ValueError):
            self.call(other)
        self.assertEqual(self.read()["cutoff"], 0)
        ticket, _ = self.prepare()
        self.assertEqual(self.call(ticket)["receipt"]["sequence"], 1)
        self.assertFalse(self.gateway.cancel(ticket))

    def test_cache_and_upgrade_generation_disconnect(self):
        root = self.parent / "deployment"
        deployment = self.deployment = Deployment(fixture(root))
        self.assertTrue(deployment.enable(approved=True))
        self.restart()
        ticket, _ = self.prepare()
        deployment.disconnect()
        self.assertTrue(deployment.enable(approved=True))
        with self.assertRaises(ValueError):
            self.call(ticket)
        self.restart()
        self.assertEqual(self.read()["cutoff"], 0)
        ticket, _ = self.prepare()
        target = fixture(self.parent / "new build", "0.3.1")
        with self.gateway.owner("status") as session:
            def backup():
                latest = self.vault.backup(session)
                return latest["tip"] == session.selected.tip and latest["cutoff"] == 0

            self.assertTrue(deployment.upgrade(target, backup=backup, compatible=lambda *_: True,
                                               smoke=lambda *_: True, approve=lambda *_: True))
        with self.assertRaises(ValueError):
            self.call(ticket)
        self.restart()
        ticket, _ = self.prepare()
        client = target.root / "cache/0.3.1/channel.py"
        client.chmod(0o600)
        client.write_bytes(b"tampered")
        with self.assertRaises(ValueError):
            self.call(ticket)
        self.assertFalse(deployment())
        deployment.unregister()
        with self.gateway.owner("status") as session:
            self.assertEqual(len(session.state["receipts"]), 1)
            self.assertEqual(len(gate._checked_events(session.selected)), 0)


if __name__ == "__main__":
    with socket.socket(socket.AF_UNIX) as stream:
        stream.connect(sys.argv[1])
        ticket = sys.stdin.buffer.read(64).decode()
        print(json.dumps(channel.request(stream, os.getuid(), ticket)["result"]))
