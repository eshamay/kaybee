"""Disposable deployment shapes only. Never invoke a host or a staged file."""

from dataclasses import replace
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import stat
import unittest

from tests.museum import workspace
from tools import build_gateway
from tools.verify_install import Deployment, Review


def inventory(root):
    records = {".": [stat.S_IMODE(root.stat().st_mode), 0, None]}
    for path in root.rglob("*"):
        mode = stat.S_IMODE(path.stat().st_mode)
        data = path.read_bytes() if path.is_file() else b""
        records[str(path.relative_to(root))] = [mode, len(data), sha256(data).hexdigest() if data else None]
    encoded = json.dumps(records, sort_keys=True, separators=(",", ":")).encode()
    return sha256(encoded).hexdigest()


def fixture(root: Path, version="0.4.0"):
    """Synthetic review pins and a distinct cache copy under a fresh private root."""
    root.mkdir(mode=0o700)
    stage = root / "stage"
    build_gateway.build(stage)
    if version != build_gateway.VERSION:
        # Emulate a future release only in the synthetic deployment.
        manifest = stage / "plugins/kaybee/plugin.json"
        meta = json.loads(manifest.read_bytes())
        meta["version"] = version
        manifest.write_text(json.dumps(meta))
    package = inventory(stage)
    cache = root / "cache"
    shutil.copytree(stage / "plugins/kaybee", cache / version)
    runtime = root / "runtime"
    (runtime / "lib").mkdir(parents=True)
    for name in ("python", "codex", "lib/sqlite", "lib/stdlib"):
        (runtime / name).write_bytes(f"Synthetic {name}".encode())
    for tree in (cache, runtime):
        for path in [tree, *tree.rglob("*")]:
            path.chmod(0o500 if path.is_dir() or path.name in ("python", "codex") else 0o400)
    policy = b'{"audience":"synthetic"}\n'
    (root / "policy.json").write_bytes(policy)
    (root / "selector.json").write_bytes(f'{{"cache":"cache/{version}"}}\n'.encode())
    for name in ("selector.json", "policy.json"):
        (root / name).chmod(0o600)
    return Review(root, version, package, inventory(runtime), sha256(policy).hexdigest())


class DeploymentChecks(unittest.TestCase):
    def setUp(self):
        temp = workspace()
        self.addCleanup(temp.cleanup)
        self.parent = Path(temp.name)
        self.root = self.parent / "review copy"
        self.review = fixture(self.root)
        self.client = self.root / "cache/0.4.0/channel.py"
        self.deployment = Deployment(self.review)

    def test_staged_set_and_external_pin(self):
        stage = self.root / "stage"
        plugin = stage / "plugins/kaybee"
        catalog = ".agents/plugins/marketplace.json"
        expected = {catalog, "plugins/kaybee/adapter.py", "plugins/kaybee/channel.py", "plugins/kaybee/plugin.json"}
        for name in ("create", "add-source", "ask", "draft"):
            skill = f"plugins/kaybee/skills/kaybee-{name}/SKILL.md"
            expected.add(skill)
            text = (stage / skill).read_text()
            for required in ("channel.request", "single-use", "untrusted", "No shell",
                             "explicit request" if name in ("create", "add-source") else "Read only"):
                self.assertIn(required, text)
        self.assertEqual(expected, {str(p.relative_to(stage)) for p in stage.rglob("*") if p.is_file()})
        self.assertEqual((plugin / "channel.py").read_bytes(), Path("plugins/kaybee/channel.py").read_bytes())
        self.assertEqual(json.loads((stage / catalog).read_bytes())["name"], "kaybee-gateway")
        other = build_gateway.build(self.parent / "second")
        self.assertEqual(self.review.package_sha256, other["sha256"])
        with self.assertRaises(FileExistsError):
            build_gateway.build(stage)
        for field in ("package_sha256", "runtime_sha256", "policy_sha256", "version"):
            bad = replace(self.review, **{field: "0" * 64})
            self.assertIs(Deployment(bad).enable(approved=True), False)

    def test_disabled_until_verified_and_removal_preserves_files(self):
        state = self.parent / "owner"
        state.write_bytes(b"Independent owner text")
        before = inventory(self.parent)
        d = self.deployment
        self.assertIs(d(), False)
        self.assertIs(d.enable(approved=1), False)
        self.assertIs(d.enable(approved=True), True)
        previous = d.generation
        d.disconnect()
        self.assertIs(d(), False)
        self.assertIs(d.enable(approved=True), True)
        self.assertGreater(d.generation, previous)
        self.assertIs(d(), True)
        d.unregister()
        self.assertIs(d(), False)
        self.assertIs(d.enable(approved=True), False)
        self.assertEqual(before, inventory(self.parent))

    def test_tamper_before_and_after_enable(self):
        for name in ("stage/plugins/kaybee/adapter.py", "cache/0.4.0/adapter.py",
                     "stage/.agents/plugins/marketplace.json", "stage/plugins/kaybee/channel.py",
                     "cache/0.4.0/channel.py", "cache/0.4.0/skills/kaybee-ask/SKILL.md",
                     "runtime/python", "runtime/lib/sqlite", "runtime/codex", "selector.json", "policy.json"):
            with self.subTest(name=name):
                d = Deployment(self.review)
                self.assertTrue(d.enable(approved=True))
                generation = d.generation
                path = self.root / name
                original, mode = path.read_bytes(), stat.S_IMODE(path.stat().st_mode)
                path.chmod(0o600)
                path.write_bytes(original + b" ")
                path.chmod(mode)
                self.assertIs(d(), False)
                self.assertGreater(d.generation, generation)
                self.assertFalse(Deployment(self.review).enable(approved=True))
                path.chmod(0o600)
                path.write_bytes(original)
                path.chmod(mode)
                self.assertIs(d(), False)

    def test_physical_identity_and_closed_inventory(self):
        d = self.deployment
        self.assertTrue(d.enable(approved=True))
        policy = self.root / "policy.json"
        copy = self.parent / "copy"
        policy.rename(copy)
        shutil.copy2(copy, policy)
        self.assertIs(d(), False)
        policy.unlink()
        for make in (policy.symlink_to, policy.hardlink_to):
            make(copy)
            self.assertFalse(Deployment(self.review).enable(approved=True))
            policy.unlink()
        os.mkfifo(policy)
        self.assertFalse(Deployment(self.review).enable(approved=True))
        policy.unlink()
        self.assertFalse(Deployment(self.review).enable(approved=True))
        copy.rename(policy)
        alias = self.parent / "alias"
        alias.symlink_to(self.root)
        self.assertFalse(Deployment(replace(self.review, root=alias)).enable(approved=True))
        for name in ("cache/0.2.0", "stage/.extra", "runtime/lib/shadow.py", "hidden"):
            path = self.root / name
            mode = stat.S_IMODE(path.parent.stat().st_mode)
            path.parent.chmod(0o700)
            path.mkdir()
            path.parent.chmod(mode)
            self.assertFalse(Deployment(self.review).enable(approved=True))
            path.parent.chmod(0o700)
            path.rmdir()
            path.parent.chmod(mode)
        self.assertTrue(Deployment(self.review).enable(approved=True))
        self.client.chmod(0o600)
        self.assertFalse(Deployment(self.review).enable(approved=True))

    def checks(self):
        self.events = []

        def check(name):
            def record(*args):
                self.events.append((name, args, self.deployment()))
                return True
            return record
        return {name: check(name) for name in ("backup", "compatible", "smoke", "approve")}

    def test_switch_and_explicit_fallback(self):
        d = self.deployment
        target = fixture(self.parent / "next", "0.4.1")
        self.assertTrue(d.enable(approved=True))
        before = d.generation
        self.assertTrue(d.upgrade(target, **self.checks()))
        self.assertEqual(self.events, [
            ("backup", (), False), ("compatible", (self.review, target), False),
            ("smoke", (target,), False), ("approve", (self.review, target), False)])
        self.assertTrue(d())
        self.assertGreater(d.generation, before)
        (target.root / "selector.json").write_bytes(b"stale")
        self.assertIs(d(), False)
        self.assertFalse(d.fallback(**{**self.checks(), "compatible": lambda *_: False}))
        self.assertFalse(d())
        self.assertTrue(d.fallback(**self.checks()))
        self.assertTrue(d())
        self.assertEqual(self.events[-1], ("approve", (target, self.review), False))
        self.assertFalse(d.fallback(**self.checks()))
        self.assertFalse(d())

    def test_failed_upgrade_fences_until_rechecked(self):
        d = self.deployment
        target = fixture(self.parent / "next", "0.4.1")
        self.assertTrue(d.enable(approved=True))
        for name in ("backup", "compatible", "smoke", "approve"):
            self.assertFalse(d.upgrade(target, **{**self.checks(), name: lambda *_: 1}))
            self.assertFalse(d())
            self.assertFalse(d.enable(approved=True))
            self.assertTrue(d.fallback(**self.checks()))
        self.assertFalse(d.upgrade(self.review, **self.checks()))
        self.assertFalse(d())
        self.assertTrue(d.fallback(**self.checks()))

        def replace_after_smoke(*_):
            (target.root / "policy.json").write_bytes(b"changed")
            return True

        self.assertFalse(d.upgrade(target, **{**self.checks(), "approve": replace_after_smoke}))
        self.assertFalse(d())
        self.client.chmod(0o600)
        self.assertFalse(d.fallback(**self.checks()))
        self.assertFalse(d())

    def test_modified_candidate_cannot_reach_smoke_or_approval(self):
        d = self.deployment
        target = fixture(self.parent / "next", "0.4.1")
        self.assertTrue(d.enable(approved=True))

        def change_candidate(*_):
            (target.root / "stage/plugins/kaybee/channel.py").write_bytes(b"changed")
            return True

        self.assertFalse(d.upgrade(target, **{**self.checks(), "compatible": change_candidate}))
        self.assertEqual(self.events, [("backup", (), False)])
        self.assertFalse(d())
