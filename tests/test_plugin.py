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
    PLUGIN / "plugin.json", PLUGIN / "run.py", PLUGIN / "caller.py", PLUGIN / "setup_trial.py",
    *(PLUGIN / "skills" / name / "SKILL.md" for name in SKILLS),
    *(Path("kaybee") / name for name in ("__init__.py", "validation.py", "evidence.py")),
    *(Path("kaybee/local") / name for name in (
        "__init__.py", "format.py", "store.py", "query.py",
        "gate.py", "policy.py", "command.py", "check.py")),
}


class Plugin(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="plugin checks ")
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name).resolve()
        self.output = self.work / "local catalog"
        self.plugin = self.output / PLUGIN
        self.script = self.plugin / "run.py"

    def test_inventory_and_reproduction(self):
        first = build_plugin.build(self.output)
        expected = {}
        for source in FILES:
            target = source if source.is_relative_to(PLUGIN) else PLUGIN / "core" / source
            self.assertEqual((self.output / target).read_bytes(), source.read_bytes())
            expected[target] = source.read_bytes()
        catalog = Path(".agents/plugins/marketplace.json")
        expected[catalog] = (self.output / catalog).read_bytes()
        self.assertEqual(json.loads(expected[catalog]), {
            "name": "kaybee-local", "interface": {"displayName": "Kaybee Local"},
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
        self.assertEqual((manifest["name"], manifest["version"]), ("kaybee", "0.2.0"))
        self.assertEqual(manifest["extensions"], {"com.openai": {"interface": {"displayName": "Kaybee"}}})
        for name, operation in zip(SKILLS, ("create", "correct", "check-citations", "preview-draft")):
            body = (self.plugin / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
            self.assertTrue(body.startswith(f"---\nname: {name}\ndescription: "))
            self.assertIn("explicit request" if name in SKILLS[:2] else "Read only", body)
            for phrase in (PYTHON, "run.py", "untrusted", operation, "No shell", "request"):
                self.assertIn(phrase, body)

    def test_source_list_and_aliases(self):
        checkout = self.work / "source"
        listing = checkout / "tools/plugin-files.txt"
        listing.parent.mkdir(parents=True)
        for path in FILES:
            (checkout / path).parent.mkdir(parents=True, exist_ok=True)
            (checkout / path).write_bytes(path.read_bytes())
        exact = "".join(name + "\n" for name in sorted(map(str, FILES)))
        with patch.object(build_plugin, "ROOT", checkout):
            for extra in ("kaybee/store.py", "kaybee/local/check.py", "../other", "Kaybee/query.py"):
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
            original = checkout / "kaybee/local/query.py"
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
        return subprocess.run([PYTHON, *flags, str(script or self.script)],
                              cwd=self.work, env=env, capture_output=True, timeout=15,
                              input=b'{"version":1,"op":"status"}\n')

    def test_packaged_command_from_unrelated_directory(self):
        record = build_plugin.build(self.output)
        for name in ("kaybee", "sqlite3", "json", "sitecustomize"):
            (self.work / (name + ".py")).write_text("raise SystemExit(42)\n", encoding="utf-8")
        result = self.launch()
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertEqual(result.stderr, b"")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        response = json.loads(result.stdout)
        self.assertEqual(set(response), {"version", "ok", "error"})
        self.assertEqual(response["version"], 1)
        self.assertIs(response["ok"], False)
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
        alias = self.work / "run.py"
        alias.symlink_to(self.script)
        refused(self.launch(script=alias))
        manifest = self.plugin / "plugin.json"
        original = manifest.read_bytes()
        manifest.write_bytes(original.replace(b"0.2.0", b"0.1.0"))
        refused(self.launch())
        manifest.write_bytes(original)
        local = self.plugin / "core/kaybee/local"
        cache = local / "__pycache__"
        cache.mkdir()
        refused(self.launch())
        cache.rmdir()
        module = local / "command.py"
        substitute = self.work / "command.py"
        module.rename(substitute)
        module.symlink_to(substitute)
        refused(self.launch())


if __name__ == "__main__":
    unittest.main()
