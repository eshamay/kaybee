"""Offline checks of a disposable marketplace and a synthetic, empty home."""

from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from tools import build_plugin


PYTHON = ("/opt/homebrew/Cellar/python@3.14/3.14.6/Frameworks/"
          "Python.framework/Versions/3.14/bin/python3.14")
PLUGIN = Path("plugins/kaybee")
SKILLS = ("kaybee-create", "kaybee-add-source", "kaybee-ask", "kaybee-draft")
FILES = {
    PLUGIN / "plugin.json", PLUGIN / "adapter.py", PLUGIN / "channel.py",
    *(PLUGIN / "skills" / name / "SKILL.md" for name in SKILLS),
}


class Plugin(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="plugin checks ", dir="/private/tmp")
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.output = self.work / "local catalog"
        self.plugin = self.output / PLUGIN
        self.script = self.plugin / "adapter.py"

    def test_inventory_and_reproduction(self):
        first = build_plugin.build(self.output)
        expected = {}
        for source in FILES:
            self.assertEqual((self.output / source).read_bytes(), source.read_bytes())
            expected[source] = source.read_bytes()
        catalog = Path(".agents/plugins/marketplace.json")
        expected[catalog] = (self.output / catalog).read_bytes()
        self.assertEqual(json.loads(expected[catalog]), {
            "name": "kaybee-gateway", "interface": {"displayName": "Kaybee Gateway"},
            "plugins": [{
                "name": "kaybee", "category": "Productivity",
                "source": {"source": "local", "path": "./plugins/kaybee"},
                "policy": {"installation": "AVAILABLE", "authentication": "ON_INSTALL"},
            }],
        })
        entries = {str(p): [384, len(data), sha256(data).hexdigest()]
                   for p, data in expected.items()}
        entries.update({str(d): [448, 0, None] for p in expected for d in p.parents})
        self.assertEqual({str(p.relative_to(self.output)) for p in self.output.rglob("*")} | {"."},
                         set(entries))
        for name, (mode, _, _) in entries.items():
            self.assertEqual(stat.S_IMODE((self.output / name).lstat().st_mode), mode)
        digest = sha256(json.dumps(entries, separators=(",", ":"), sort_keys=True).encode())
        self.assertEqual(first, {"inventory": entries, "sha256": digest.hexdigest()})
        self.assertEqual(first, build_plugin.build(self.work / "another"))
        with self.assertRaises(FileExistsError):
            build_plugin.build(self.output)
        self.assertEqual(first, build_plugin.verify(self.output))

    def test_offline_routes(self):
        build_plugin.build(self.output)
        manifest = json.loads((self.plugin / "plugin.json").read_bytes())
        self.assertEqual(set(manifest), {"$schema", "name", "description", "version", "extensions"})
        self.assertEqual(manifest["$schema"], "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json")
        self.assertEqual((manifest["name"], manifest["version"]), ("kaybee", "0.4.0"))
        self.assertEqual(manifest["extensions"],
                         {"com.openai": {"interface": {"displayName": "Kaybee Gateway"}}})
        for name in SKILLS:
            body = (self.plugin / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            self.assertTrue(body.startswith(f"---\nname: {name}\ndescription: "))
            self.assertIn("explicit request" if name in SKILLS[:2] else "Read only", body)
            for phrase in ("channel.request", "single-use", "untrusted", "No shell", "request"):
                self.assertIn(phrase, body)
            for retired in ("caller.py", "run.py", "setup_trial.py", "preview-draft", "kaybee-local"):
                self.assertNotIn(retired, body)
        for retired in ("caller.py", "run.py", "setup_trial.py", "core"):
            self.assertFalse(os.path.lexists(PLUGIN / retired))

    def test_source_list_and_aliases(self):
        checkout = self.work / "source"
        listing = checkout / "tools/plugin-files.txt"
        listing.parent.mkdir(parents=True)
        for path in FILES:
            (checkout / path).parent.mkdir(parents=True, exist_ok=True)
            (checkout / path).write_bytes(path.read_bytes())
        exact = "".join(name + "\n" for name in sorted(map(str, FILES)))
        with patch.object(build_plugin, "ROOT", checkout):
            for extra in ("kaybee/store.py", "kaybee/local/check.py", "../other",
                          "plugins/kaybee/Channel.py", "plugins/kaybee/run.py"):
                listing.write_bytes((exact + extra + "\n").encode())
                with self.assertRaises(ValueError):
                    build_plugin.build(self.output)
                self.assertFalse(self.output.exists())
            listing.write_bytes(exact.encode())
            manifest = checkout / PLUGIN / "plugin.json"
            previous = manifest.read_bytes()
            manifest.write_bytes(previous.replace(b"{", b'{"name":"other",', 1))
            with self.assertRaises(ValueError):
                build_plugin.build(self.output)
            self.assertFalse(self.output.exists())
            manifest.write_bytes(previous)
            original = checkout / PLUGIN / "channel.py"
            moved = checkout / "elsewhere"
            original.rename(moved)
            original.symlink_to(moved)
            with self.assertRaises(ValueError):
                build_plugin.build(self.output)
            original.unlink()
            original.hardlink_to(moved)
            with self.assertRaises(ValueError):
                build_plugin.build(self.output)
            self.assertFalse(self.output.exists())

    def test_private_destination(self):
        alias = self.work / "alias"
        alias.symlink_to(self.work)
        public = self.work / "public"
        public.mkdir()
        public.chmod(0o755)
        for path in (Path("relative"), alias / "new", public / "new",
                     self.work / ".." / self.work.name / "new"):
            with self.assertRaises(ValueError):
                build_plugin.build(path)

    def test_changed_stage(self):
        build_plugin.build(self.output)
        extra = self.output / ".unexpected"
        extra.mkdir()
        with self.assertRaises(ValueError):
            build_plugin.verify(self.output)
        extra.rmdir()
        self.script.chmod(0o640)
        with self.assertRaises(ValueError):
            build_plugin.verify(self.output)
        self.script.chmod(0o600)
        copy = self.work / "copy"
        copy.hardlink_to(self.script)
        with self.assertRaises(ValueError):
            build_plugin.verify(self.output)
        copy.unlink()
        self.script.write_bytes(self.script.read_bytes() + b"\n")
        with self.assertRaises(ValueError):
            build_plugin.verify(self.output)
        self.script.unlink()
        with self.assertRaises(ValueError):
            build_plugin.verify(self.output)

    def launch(self, flags=("-I", "-S", "-B"), script=None):
        home = self.work / "home"
        home.mkdir(exist_ok=True)
        env = {"HOME": str(home), "PATH": str(self.work), "PYTHONPATH": str(self.work)}
        messages = (
            dict(method="initialize", id=1, params={"protocolVersion": "2025-06-18"}),
            dict(method="notifications/initialized"),
            dict(method="tools/list", id=2),
            dict(method="tools/call", id=3, params=dict(name="request", arguments={"op": "status"})),
        )
        data = b"".join(json.dumps(dict(jsonrpc="2.0", **msg)).encode() + b"\n" for msg in messages)
        command = [PYTHON, *flags, str(script or self.script), str(self.work / "absent.sock"), str(os.getuid())]
        return subprocess.run(command, cwd=self.work, env=env, capture_output=True, timeout=15, input=data)

    def test_packaged_command_from_unrelated_directory(self):
        record = build_plugin.build(self.output)
        for name in ("kaybee", "channel", "sqlite3", "socket", "json", "sitecustomize"):
            (self.work / (name + ".py")).write_text("raise SystemExit(42)\n", encoding="utf-8")
        result = self.launch()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, b"")
        frames = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertEqual([(f["jsonrpc"], f["id"]) for f in frames], [("2.0", i) for i in (1, 2, 3)])
        init, tools, response = (f["result"] for f in frames)
        self.assertEqual(init["protocolVersion"], "2025-06-18")
        self.assertEqual([tool["name"] for tool in tools["tools"]], ["request"])
        self.assertIs(response["isError"], True)
        self.assertNotIn(b"absent.sock", result.stdout)
        self.assertNotIn(str(self.work).encode(), result.stdout)
        self.assertEqual(list((self.work / "home").iterdir()), [])
        self.assertEqual(build_plugin.verify(self.output), record)

    def test_runner_refuses_wrong_options_stale_build_and_import_alias(self):
        build_plugin.build(self.output)
        def refused(result):
            self.assertEqual(result.returncode, 2)
            self.assertEqual(result.stdout, b"")
            self.assertEqual(result.stderr, b"Kaybee unavailable. Check the package and interpreter.\n")

        refused(self.launch(("-I", "-S")))
        alias = self.work / "adapter.py"
        alias.symlink_to(self.script)
        refused(self.launch(script=alias))
        manifest = self.plugin / "plugin.json"
        original = manifest.read_bytes()
        manifest.write_bytes(original.replace(b"0.4.0", b"0.3.0"))
        refused(self.launch())
        manifest.write_bytes(original)
        cache = self.plugin / "__pycache__"
        cache.mkdir()
        refused(self.launch())
        cache.rmdir()
        module = self.plugin / "channel.py"
        substitute = self.work / "channel.py"
        module.rename(substitute)
        module.symlink_to(substitute)
        refused(self.launch())


if __name__ == "__main__":
    unittest.main()
