"""Black-box examples independent of the storage representation."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


class Protocol(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.kb = ["--kb", self.root / "garden"]
        self.note = self.root / "one.md"
        self.note.write_bytes("Rose café.\r\n".encode())

    def call(self, *args, fail=False, version="1"):
        proc = subprocess.run([sys.executable, "-B", "-m", "kaybee", "--protocol",
                               version, *args], capture_output=True)
        self.assertEqual(proc.returncode, int(fail), proc.stderr)
        self.assertFalse(proc.stdout if fail else proc.stderr)
        data = proc.stderr if fail else proc.stdout
        self.assertTrue(data.endswith(b"\n") and data.count(b"\n") == 1)
        reply = json.loads(data)
        self.assertEqual(reply["version"], 1)
        if fail:
            self.assertIs(type(reply["retryable"]), bool)
            return reply["error"]
        self.assertEqual(reply["operation"], args[0])
        return reply

    def test_contract(self):
        self.assertIn("catalog", self.call("capabilities")["result"]["operations"])
        self.call("init", *self.kb, "--purpose", "Garden", version="2", fail=True)
        self.call("init", *self.kb, "--purpose", "Garden", "--purpose", "Other", fail=True)
        first = self.call("init", *self.kb, "--purpose", "Garden")
        where = [*self.kb, "--kb-id", first["kb_id"]]
        base = first["snapshot"]
        rows = []
        for i in range(2):
            args = [*where, "--key", str(i), "--input", self.note, "--origin", "Owner"]
            ack = self.call("receive", *args, "--base", base)
            self.assertFalse(ack["result"]["replayed"])
            self.assertNotEqual(base, ack["snapshot"])
            base = ack["snapshot"]
            rows.append(dict(sequence=i+1, key=str(i), bytes=13, passages=1,
                             source_sha256=hashlib.sha256(self.note.read_bytes()).hexdigest()))
        pinned = [*where, "--base", base]
        self.assertEqual(self.call("status", *where)["snapshot"], base)
        self.assertEqual(self.call("catalog", *pinned)["result"]["rows"], rows)
        self.assertEqual(self.call("catalog", *pinned, "--limit", "1")["result"]["next_offset"], 1)
        self.assertEqual(self.call("catalog", *pinned, "--offset", "1")["result"]["rows"], rows[1:])
        self.call("catalog", *where, "--base", first["snapshot"], fail=True)
        self.call("search", *pinned, "--query", "rose", "--limit", "13", fail=True)
        self.assertFalse(self.call("search", *pinned, "--query", "mint")["result"]["hits"])
        for i in range(2):
            page = self.call("search", *pinned, "--query", "rose", "--offset", str(i), "--limit", "1")
            hit, = page["result"]["hits"]
            self.assertEqual(hit["sequence"], i+1)
            self.assertEqual(hit["citation"]["text"].encode(), self.note.read_bytes())
            self.assertEqual(page["result"]["next_offset"], None if i else 1)
            self.assertTrue(page["truncated"])
        replay = [*where, "--base", first["snapshot"], "--input", self.note,
                  "--key", "0", "--origin", "Owner"]
        receipt = self.call("receipt", *pinned, "--key", "0")["result"]
        self.assertEqual(self.call("receive", *replay)["result"], dict(receipt, replayed=True))
        self.note.write_bytes(b"Changed")
        self.assertIn("different", self.call("receive", *replay, fail=True))
        self.assertEqual(self.call("status", *where)["snapshot"], base)
