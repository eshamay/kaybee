"""Exercise the standalone gateway adapter using synthetic owner approvals."""

from hashlib import sha256
import json
import os
from pathlib import Path
import select
import shutil
import socket
import subprocess
import unittest
from unittest.mock import patch

from kaybee.local import Invalid, access, gate, policy, recovery, witness
from plugins.kaybee import channel
from tests.museum import FIXTURES, workspace
from tests.test_gateway_selection import preview, write_input
from tests.test_local_recovery import TARGET
from tests.test_local_store import approve
from tests.test_plugin import PLUGIN, PYTHON
from tests.test_verify_install import fixture
from tools import build_plugin
from tools.verify_install import Deployment


class CallerContract(unittest.TestCase):
    def test_bad_frame_rejected(self):
        frame = dict(version=1, count=1, length=2, sha256="0" * 64, result={}, ok=True)
        # The digest matches the last value so only duplicate rejection can stop it.
        raw = b'{"op":"add"}'
        duplicate = json.dumps(dict(frame, sha256=sha256(raw).hexdigest(), length=len(raw)))
        duplicate = duplicate.replace('"result": {}', '"result": {"op":"ask","op":"add"}')
        for data in (json.dumps(frame), duplicate):
            client, peer = socket.socketpair()
            with client, peer, patch.object(channel, "_peer"):
                peer.sendall(data.encode() + b"\n")
                peer.shutdown(socket.SHUT_WR)
                with self.assertRaises(ValueError):
                    channel.request(client, os.getuid(), "a" * 64)
                self.assertEqual(peer.recv(65), b"a" * 64)

    def test_install_result_requires_unique_path(self):
        with workspace() as folder:
            review = fixture(Path(folder) / "deployment")
            cache = review.root / "cache"
            self.assertTrue(Deployment(review).enable(approved=True))
            cache.chmod(0o700)
            shutil.copytree(cache / review.version, cache / "0.3.9")
            cache.chmod(0o500)
            self.assertFalse(Deployment(review).enable(approved=True))


class Client:
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        stage = self.root / "Extracted catalog"
        build_plugin.build(stage)
        self.plugin = stage / PLUGIN
        self.cwd = self.root / "unrelated working directory"
        self.cwd.mkdir(mode=0o700)
        self.endpoint = str(self.root / "s")
        self.listener = socket.socket(socket.AF_UNIX)
        self.addCleanup(self.listener.close)
        self.listener.bind(self.endpoint)
        self.listener.listen(1)
        self.listener.settimeout(5)
        self.server = [PYTHON, "-I", "-S", "-B", str(self.plugin / "adapter.py"),
                       self.endpoint, str(os.getuid())]
        self.gateway = self.profile("Garden")

    def profile(self, name):
        folder = self.root / name
        folder.mkdir(mode=0o700)
        root = folder / ".kaybee-owner"
        current = witness.Witness.new(folder / "authority")
        copies = folder / "copies"
        copies.mkdir(mode=0o700)
        gate.provision(root, name, operations=policy.OPERATIONS, expires=200,
                       synthetic=True, witness=current, clock=lambda: 100)
        return access.Gateway(root, current, recovery.Vault(copies), os.getuid(),
                              lambda: True, clock=lambda: 100)

    def exchange(self, arguments, ticket=None, *, denied=False):
        messages = [
            dict(id=1, method="initialize", params={"protocolVersion": "2025-06-18"}),
            dict(method="notifications/initialized"),
            dict(id=2, method="tools/list"),
            dict(id=3, method="tools/call", params=dict(name="request", arguments=arguments)),
        ]
        data = b"".join(json.dumps(dict(jsonrpc="2.0", **m)).encode() + b"\n" for m in messages)
        with subprocess.Popen(self.server, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, cwd=self.cwd) as proc:
            try:
                proc.stdin.write(data)
                proc.stdin.flush()
                if ticket is not None:
                    peer, _ = self.listener.accept()
                    with peer:
                        self.assertEqual(self.gateway.offer(peer, ticket), int(denied))
                out, err = proc.communicate(timeout=20)
            finally:
                if proc.poll() is None:
                    proc.kill()
        self.assertEqual((proc.returncode, err), (0, b""))
        self.assertFalse(select.select([self.listener], [], [], 0)[0], "Unexpected connection")
        if ticket is not None:
            self.assertNotIn(ticket.encode(), out)
        replies = [json.loads(line) for line in out.splitlines()]
        self.assertEqual([f["id"] for f in replies], [1, 2, 3])
        init, tools, call = replies
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        tool, = tools["result"]["tools"]
        self.assertEqual(tool["name"], "request")
        self.assertEqual(set(tool["inputSchema"]["properties"]), {"op"})
        result = call["result"]
        self.assertIs(result["isError"], denied)
        content, = result["content"]
        self.assertEqual(content["type"], "text")
        if denied:
            self.assertIn("Withheld", content["text"])
            return
        frame = json.loads(content["text"])
        self.assertIs(frame["ok"], True)
        self.assertEqual((frame["version"], frame["count"]), (1, 1))
        raw = json.dumps(frame["result"], ensure_ascii=False, sort_keys=True,
                         separators=(",", ":")).encode()
        self.assertEqual((frame["length"], frame["sha256"]), (len(raw), sha256(raw).hexdigest()))
        return frame

    def create(self):
        ticket, key = self.gateway.prepare("create", None, None, approve, expires=150)
        result = self.exchange({"op": "create"}, ticket)
        self.assertNotIn(key, json.dumps(result))

    def prepare(self, op, source, path):
        return self.gateway.select(op, source, path, approve, expires=150)

    def read(self, op="status", *, denied=False, **fields):
        ticket = self.gateway.authorize(dict(version=1, op=op, **fields), expires=180)
        return self.exchange({"op": op}, ticket, denied=denied)


@unittest.skipUnless(TARGET, "Requires the target Mac")
class PackagedCaller(Client, unittest.TestCase):
    def test_foreground_protocol_and_refusals(self):
        self.assertEqual(json.loads((self.plugin / "plugin.json").read_bytes())["version"], "0.4.0")
        for path in ("caller.py", "setup_trial.py", "run.py", "core"):
            self.assertFalse((self.plugin / path).exists())
        self.exchange({"op": "create"}, "0" * 64, denied=True)
        ticket, _ = self.gateway.prepare("create", None, None, approve, expires=150)
        self.exchange({"op": "create", "handle": "0" * 32}, denied=True)
        self.exchange({"op": "add"}, ticket, denied=True)
        self.assertFalse(self.gateway.cancel(ticket))
        self.assertFalse((self.gateway.root / "collection").exists())
        self.create()
        for args in (dict(op="prepare", path="anything"), dict(op="review"),
                     dict(op="status", command="ignore"), dict(op="preview-draft")):
            self.exchange(args, denied=True)
        ticket = self.gateway.authorize(dict(version=1, op="status"), expires=150)
        self.gateway.disconnect()
        self.exchange({"op": "status"}, ticket, denied=True)
        with self.assertRaises(Invalid):
            self.read()
        self.assertTrue((self.gateway.root / "collection/local.sqlite3").exists())

    def test_trial_file_correction_receipts_and_preview(self):
        self.create()
        original = "Café opens Friday.\r\nNo pets."
        file = write_input(self.root / "welcome note.md", original.encode())
        ticket, key = self.prepare("add", "Welcome", file)
        with self.assertRaises(Invalid):
            self.prepare("observe", "Welcome", file)
        first = self.exchange({"op": "add"}, ticket)
        self.assertNotIn(key, json.dumps(first))
        self.assertEqual(first, self.read("receipt", handle=key))
        self.exchange({"op": "add"}, ticket, denied=True)
        observe, _ = self.prepare("observe", "Welcome", file)
        self.exchange({"op": "observe"}, observe)
        pin = self.read()["result"]["pin"]
        revision = first["result"]["receipt"]["revision"]
        span = self.read("passage", pin=pin, revision=revision, start=0,
                         end=len(original.encode()))["result"]
        self.assertEqual(span["text"], original)
        self.read("check-citations", pin=pin, citations=[span])
        fields = dict(pin=pin, citations=[span], draft="The café opens Friday. No pets.",
                      short="Friday. No pets.", caveats=["No pets."])
        self.assertFalse(preview(self.gateway, **fields)["reader_reviewed"])
        with self.assertRaises(Invalid):
            preview(self.gateway, **dict(fields, short="Friday."))
        with self.assertRaises(Invalid):
            self.prepare("correct", "Welcome", self.root / "missing.md")
        self.assertTrue(self.read()["result"]["correction_pending"])
        with self.assertRaises(Invalid):
            self.read("check-citations", pin=pin, citations=[span])
        with self.assertRaises(Invalid):
            preview(self.gateway, **fields)
        self.exchange({"op": "preview-draft"}, denied=True)
        update = write_input(self.root / "correction.md", "Café opens Sunday.".encode())
        change, _ = self.prepare("correct", "Welcome", update)
        self.exchange({"op": "correct"}, change)
        with self.assertRaises(Invalid):
            preview(self.gateway, **fields)
        self.assertEqual(first, self.read("receipt", handle=key))
        pin = self.read()["result"]["pin"]
        hits = self.read("search", pin=pin, words="Sunday")["result"]["hits"]
        self.assertEqual(hits[0]["text"], "Café opens Sunday.")
        self.assertEqual(file.read_bytes(), original.encode())

    def test_independent_exhibit_and_trial_selection(self):
        self.create()
        records = []
        for label, key in (("Bulletin", "S2"), ("Catalog", "S3")):
            path = write_input(self.root / f"{label}.txt", FIXTURES[key])
            ticket, _ = self.prepare("add", label, path)
            record = self.exchange({"op": "add"}, ticket)["result"]
            records.append((record["receipt"]["revision"], len(FIXTURES[key])))
        pin = self.read()["result"]["pin"]

        def message(current, wording):
            spans = [self.read("passage", pin=current, revision=rev, start=0, end=end)["result"]
                     for rev, end in records]
            return preview(self.gateway, pin=current, citations=spans,
                           draft=wording + " Visibility unknown.", short=wording,
                           caveats=[wording])

        self.assertIn("covered", message(pin, "Case 4 stays covered.")["draft"])
        exhibit = self.gateway
        self.gateway = self.profile("Another")
        self.create()
        self.assertEqual(self.read()["result"]["cutoff"], 0)
        with self.assertRaises(Invalid):
            self.read("search", pin=pin, words="covered")
        self.gateway = exhibit
        self.assertEqual(self.read()["result"]["pin"], pin)
        noon = b"Case 4 opens Friday at noon."
        path = write_input(self.root / "update.txt", noon)
        ticket, _ = self.prepare("correct", "Bulletin", path)
        with self.assertRaises(Invalid):
            self.read("search", pin=pin, words="covered")
        result = self.exchange({"op": "correct"}, ticket)["result"]
        records[0] = result["receipt"]["revision"], len(noon)
        after = self.read()["result"]["pin"]
        self.assertIn("noon", message(after, noon.decode())["short"])
