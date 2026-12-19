"""Offline checks of the trial launcher and installed-style MCP caller."""

import json
from pathlib import Path
import platform
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
import unittest

from plugins.kaybee import caller, setup_trial
from tests.test_plugin import PLUGIN, PYTHON
from tools import build_plugin


class CallerContract(unittest.TestCase):
    def test_bad_frame_rejected(self):
        frame = dict(version=1, count=1, length=2, sha256="0" * 64, result={}, ok=True)
        with self.assertRaises(ValueError):
            caller.unpack(json.dumps(frame))
        with self.assertRaises(ValueError):
            caller.parse('{"op":"ask","op":"add"}')

    def test_install_result_requires_unique_path(self):
        info = [{"result": {"installedPath": "/one"}}, {"installedPath": "/two"}]
        self.assertEqual(list(setup_trial.paths(info)), [Path("/one"), Path("/two")])


@unittest.skipUnless(sys.platform == "darwin" and platform.machine() == "arm64"
                     and sys.version_info[:3] == (3, 14, 6)
                     and sqlite3.sqlite_version == "3.53.4", "Requires the target Mac")
class PackagedCaller(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="Local trial ", dir="/private/tmp")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        stage = self.root / "Extracted catalog"
        build_plugin.build(stage)
        self.home = self.root / "reports"
        self.home.mkdir(mode=0o700)
        profile = self.root / "codex"
        self.plugin = profile / "plugins/cache/kaybee-local/kaybee" / setup_trial.VERSION
        shutil.copytree(stage / PLUGIN, self.plugin)
        self.launcher = profile / "kaybee.py"
        shutil.copyfile(self.plugin / "setup_trial.py", self.launcher)
        self.config = profile / "config.toml"
        self.config.write_text('[plugins."kaybee@kaybee-local"]\nenabled = true\n')
        setup_trial.configure(profile, self.plugin / "caller.py", self.home)
        cfg = tomllib.loads(self.config.read_text())["mcp_servers"]["kaybee"]
        self.server = [cfg["command"], *cfg["args"]]
        self.assertEqual(self.server[-1], "serve")

    def prepare(self, *args, fail=False):
        proc = subprocess.run([PYTHON, "-I", "-S", "-B", str(self.launcher), *args],
                              capture_output=True, cwd=self.root, timeout=15)
        self.assertEqual(proc.returncode, int(fail), proc.stderr)
        self.assertNotIn(b"Traceback", proc.stderr)
        self.assertNotIn(b'"handle"', proc.stdout)

    def send(self, *calls):
        messages = [dict(jsonrpc="2.0", **call) for call in calls]
        data = b"".join(json.dumps(call).encode() + b"\n" for call in messages)
        proc = subprocess.run(self.server, input=data, cwd=self.root, timeout=20,
                              capture_output=True, check=True)
        self.assertEqual(proc.stderr, b"")
        frames = [json.loads(line) for line in proc.stdout.splitlines()]
        self.assertEqual([f["id"] for f in frames], [m["id"] for m in messages if "id" in m])
        return frames

    def request(self, op, denied=False, **fields):
        message, = self.send(dict(method="tools/call", id=9, params=dict(
            name="request", arguments=dict(op=op, **fields))))
        result = message["result"]
        self.assertEqual(result["isError"], denied, result)
        text = result["content"][0]["text"]
        if denied:
            self.assertIn("Withheld", text)
            return
        return json.loads(text)

    def test_foreground_protocol_and_refusals(self):
        init, tools = self.send(
            dict(method="initialize", id=1, params={"protocolVersion": "2025-06-18"}),
            dict(method="notifications/initialized"),
            dict(method="tools/list", id=2))
        self.assertEqual(init["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual(tools["result"]["tools"], [caller.TOOL])
        self.request("create", denied=True)
        self.prepare("trial", "create")
        self.request("create", handle="0" * 32, denied=True)
        self.request("add", denied=True)
        self.request("create")
        self.request("prepare", path="anything", denied=True)
        self.request("review", denied=True)
        self.request("status", command="ignore", denied=True)
        self.prepare("disable")
        self.request("status", denied=True)
        cfg = tomllib.loads(self.config.read_text())
        self.assertFalse(cfg["plugins"]["kaybee@kaybee-local"]["enabled"])
        self.assertFalse(cfg["mcp_servers"]["kaybee"]["enabled"])
        self.assertTrue((self.home / ".kaybee-trial").exists())

    def test_trial_file_correction_receipts_and_preview(self):
        self.prepare("trial", "create")
        self.request("create")
        original = "Café opens Friday.\r\nNo pets."
        file = self.root / "welcome note.md"
        file.write_bytes(original.encode())
        self.prepare("trial", "add", "Welcome", file)
        self.prepare("trial", "observe", "Welcome", file, fail=True)
        first = self.request("add")
        self.assertEqual(first, self.request("receipt"))
        self.assertEqual(first, self.request("add"))
        self.prepare("trial", "observe", "Welcome", file)
        self.request("observe")
        pin = self.request("status")["result"]["pin"]
        revision = first["result"]["receipt"]["revision"]
        span = self.request("passage", pin=pin, revision=revision, start=0,
                            end=len(original.encode()))["result"]
        self.assertEqual(span["text"], original)
        self.request("check-citations", pin=pin, citations=[span])
        preview = dict(pin=pin, citations=[span], draft="The café opens Friday. No pets.",
                       short="Friday. No pets.", caveats=["No pets."])
        self.assertFalse(self.request("preview-draft", **preview)["result"]["reader_reviewed"])
        self.request("preview-draft", **dict(preview, short="Friday."), denied=True)
        self.prepare("trial", "correct", "Welcome", self.root / "missing.md", fail=True)
        self.assertTrue(self.request("status")["result"]["correction_pending"])
        self.request("preview-draft", **preview, denied=True)
        update = self.root / "correction.md"
        update.write_bytes("Café opens Sunday.".encode())
        self.prepare("trial", "correct", "Welcome", update)
        self.request("correct")
        self.request("preview-draft", **preview, denied=True)
        self.assertEqual(first, self.request("receipt", handle=first["handle"]))
        pin = self.request("status")["result"]["pin"]
        hits = self.request("search", pin=pin, words="Sunday")["result"]["hits"]
        self.assertEqual(hits[0]["text"], "Café opens Sunday.")
        self.assertEqual(file.read_bytes(), original.encode())

    def test_independent_exhibit_and_trial_selection(self):
        for step, change in (("create", "create"), ("bulletin", "add"), ("catalog", "add")):
            self.prepare("exhibit", step)
            self.request(change)
        pin = self.request("status")["result"]["pin"]
        preview = self.request("preview", pin=pin)["result"]
        self.assertIn("covered", preview["full"]["draft"])
        self.prepare("trial", "create")
        self.request("create")
        self.assertEqual(self.request("status")["result"]["cutoff"], 0)
        self.request("preview", pin=pin, denied=True)
        self.prepare("exhibit", "select")
        self.assertEqual(self.request("status")["result"]["pin"], pin)
        self.prepare("exhibit", "correction")
        self.request("preview", pin=pin, denied=True)
        self.request("correct")
        after = self.request("status")["result"]["pin"]
        self.assertIn("noon", self.request("preview", pin=after)["result"]["short"]["draft"])
