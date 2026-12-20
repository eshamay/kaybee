"""Exercise removal of the direct client and the one-connection handoff."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import select
import socket
import subprocess
import sys
import unittest

from kaybee.local import Invalid, command, gate, policy
from tests.test_gateway_caller import Client
from tests.test_local_recovery import TARGET
from tests.test_local_store import approve
from tools import build_gateway, build_plugin


@unittest.skipUnless(TARGET, "Requires the target Mac")
class Adapter(Client, unittest.TestCase):
    def test_no_old_entry_point_or_package(self):
        for path in ("plugins/kaybee/setup_trial.py", "plugins/kaybee/run.py",
                     "plugins/kaybee/caller.py", "tools/build_trial.py", "docs/trial"):
            self.assertFalse(os.path.lexists(path))
        self.assertFalse(hasattr(command, "prepare_trial"))
        root = self.root / ".kaybee-trial"
        with self.assertRaises(Invalid):
            gate.provision(root, "Old", expires=150, operations=policy.OPERATIONS,
                           synthetic=False, clock=lambda: 100)
        self.assertFalse(root.exists())
        result = subprocess.run([sys.executable, "-B", "-m", "kaybee.local.command",
                                 "--trial", "create"], capture_output=True, timeout=10,
                                env={**os.environ, "HOME": str(self.root)})
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(result.stdout, b"")
        self.assertFalse(root.exists())
        self.assertEqual(build_plugin.verify(self.plugin.parents[1]),
                         build_gateway.build(self.root / "same inventory"))

    def test_invalid_messages_never_connect(self):
        initialize = b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}'
        ready = b'{"jsonrpc":"2.0","method":"notifications/initialized"}'
        request = (b'{"jsonrpc":"2.0","id":2,"method":"tools/call",'
                   b'"params":{"name":"request","arguments":{"op":"create"}}}')
        for data in (request, initialize + b"\n" + request,
                     b"\n".join([initialize, ready, request.replace(b'"op":', b'"op":"status","op":')]),
                     b"\n".join([initialize, ready, request.replace(b'"id":2,', b'')]),
                     b"\n".join([initialize, ready, b"x" * 16385, request])):
            proc = subprocess.run(self.server, input=data + b"\n", cwd=self.cwd,
                                  capture_output=True, timeout=10)
            self.assertEqual(proc.returncode, int(b"x" * 16385 in data))
            self.assertEqual(proc.stderr, b"")
            self.assertFalse(select.select([self.listener], [], [], 0)[0])
        self.assertFalse((self.gateway.root / "collection").exists())

    def test_wrong_owner_and_inactive_deployment(self):
        ticket, key = self.gateway.prepare("create", None, None, approve, expires=150)
        self.server[-1] = str(os.getuid() + 1)
        self.exchange({"op": "create"}, ticket, denied=True)
        self.server[-1] = str(os.getuid())
        ticket, _ = self.gateway.prepare("create", None, None, approve, expires=150)
        self.gateway.deployment = lambda: False
        self.exchange({"op": "create"}, ticket, denied=True)
        self.assertFalse((self.gateway.root / "collection").exists())
        self.assertNotIn(key, self.server)

    def test_offer_is_connection_bound(self):
        stale = None
        for i in range(3):
            ticket, key = self.gateway.prepare("create", None, None, approve, expires=150)
            with socket.socket(socket.AF_UNIX) as client, ThreadPoolExecutor(1) as executor:
                client.settimeout(5)
                client.connect(self.endpoint)
                peer, _ = self.listener.accept()
                task = executor.submit(self.gateway.offer, peer, ticket)
                with client.makefile("rb") as stream:
                    offer = stream.read(80)
                    self.assertEqual(offer[:16], b"create".ljust(16))
                    self.assertNotIn(ticket.encode(), offer)
                    self.assertNotIn(key.encode(), offer)
                    challenge = offer[16:]
                    self.assertRegex(challenge, rb"^[0-9a-f]{64}$")
                    if i == 2:
                        self.assertTrue(self.gateway.cancel(ticket))
                    client.sendall((ticket.encode(), stale, challenge)[i])
                    client.shutdown(socket.SHUT_WR)
                    self.assertFalse(json.loads(stream.read())["ok"])
                    self.assertEqual(task.result(timeout=5), 1)
                    stale = challenge
            self.assertFalse(self.gateway.cancel(ticket))
            self.assertFalse((self.gateway.root / "collection").exists())

    def test_receipt_key_stays_with_owner(self):
        ticket, key = self.gateway.prepare("create", None, None, approve, expires=150)
        created = self.exchange({"op": "create"}, ticket)
        self.assertNotIn(key, json.dumps(created))
        self.assertEqual(created, self.read("receipt", handle=key))
        self.exchange({"op": "receipt", "handle": key}, denied=True)
        self.exchange({"op": "create"}, ticket, denied=True)
        self.assertEqual(self.read()["result"]["cutoff"], 0)
