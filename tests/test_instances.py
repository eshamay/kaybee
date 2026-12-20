"""Synthetic owner workspaces. Never create a host configuration."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from kaybee.local import Invalid, gate, store
from kaybee.local.instance import Instance
from plugins.kaybee import channel
from tests.museum import workspace
from tests.test_local_recovery import TARGET
from tests.test_local_store import approve, request
from tests.test_plugin import PLUGIN, PYTHON
from tools import build_plugin


def options():
    return dict(peer_uid=os.getuid(), deployment=lambda: True, clock=lambda: 100)


def contents(root):
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


@unittest.skipUnless(TARGET, "Requires the target Mac")
class Instances(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.parent = Path(tmp.name)
        self.path = self.parent / "first KB"
        self.first = Instance.create(self.path, "Garden", expires=200, **options())

    def open(self, path=None, **overrides):
        return Instance(path or self.path, **(options() | overrides))

    def send(self, instance, op, ticket):
        with instance.listener() as server, ThreadPoolExecutor(1) as pool:
            server.settimeout(5)
            result = pool.submit(channel.consume, server.getsockname(), os.getuid(), op)
            peer, _ = server.accept()
            code = instance.gateway.offer(peer, ticket)
            frame = result.result(timeout=10)
            self.assertEqual(code, 0)
            return frame["result"]

    def create(self, instance):
        ticket, key = instance.gateway.prepare("create", None, None, approve, expires=150)
        result = self.send(instance, "create", ticket)
        self.assertNotIn(key, json.dumps(result))
        return result

    def add(self, path, raw):
        instance = self.open(path)
        ticket, key = instance.gateway.prepare("add", "rose", request(raw=raw), approve, expires=150)
        return self.send(instance, "add", ticket), key

    def test_two_instances_reopen_and_restore(self):
        self.assertEqual(self.first.describe()["state"], "empty")
        self.assertEqual(set(os.listdir(self.path)),
                         {".kaybee-owner", ".witness", ".witness-pin", "backups"})
        self.assertEqual(set(os.listdir(self.path / ".witness")), {"current"})
        second = Instance.create(self.parent / "B", "Garden", expires=200, **options())
        self.assertNotEqual(self.first.identity, second.identity)
        first_kb = self.create(self.first)
        self.assertEqual(self.open().describe()["last_verified_cutoff"], 0)
        self.assertNotEqual(self.create(second)["kb"], first_kb["kb"])
        before = contents(second.folder)
        result, key = self.add(self.path, b"Red flowers.")
        self.assertEqual(before, contents(second.folder))
        before = contents(self.path)
        self.add(second.folder, b"Blue flowers.")
        self.assertEqual(before, contents(self.path))
        before = contents(second.folder)
        instance = self.open()
        self.assertEqual(instance.describe()["last_verified_cutoff"], 1)
        self.assertEqual(instance.backup()["cutoff"], 1)
        for p in (self.path / "backups").rglob("*"):
            self.assertTrue(p.is_dir() or p.name == store.DATABASE or p.suffix == ".json")
        child = instance.restore(approve)
        self.assertEqual(child.root.parent, self.path)
        self.assertNotEqual(child.instance, first_kb["instance"])
        instance = self.open()
        self.assertEqual(instance.identity, self.first.identity)
        self.assertEqual(instance.describe()["instance"], child.instance)
        ticket = instance.gateway.authorize(dict(version=1, op="receipt", handle=key), expires=150)
        self.assertEqual(self.send(instance, "receipt", ticket), result)
        instance = self.open()
        fields = request(source="new", origin="Postcard", raw=b"Next.")
        ticket, _ = instance.gateway.prepare("add", "new", fields,
                                             approve, expires=150)
        self.assertEqual(self.send(instance, "add", ticket)["receipt"]["sequence"], 2)
        self.assertEqual(self.open().describe()["last_verified_cutoff"], 2)
        self.assertEqual(before, contents(second.folder))
        self.assertNotIn(b"Blue flowers.", b"".join(contents(self.path).values()))

    def test_new_owner_process_and_staged_adapter(self):
        self.create(self.first)
        self.add(self.path, b"Morning hours.")
        child = subprocess.run([sys.executable, "-B", "-m", "tests.test_instances", str(self.path)],
                               capture_output=True, check=True, timeout=15)
        self.assertEqual(json.loads(child.stdout), self.open().describe())
        stage = self.parent / "adapter"
        build_plugin.build(stage)
        messages = [
            dict(method="initialize", id=1, params={"protocolVersion": "2025-06-18"}),
            dict(method="notifications/initialized"),
            dict(method="tools/call", id=2, params=dict(name="request", arguments={"op": "search"})),
        ]
        data = b"".join(json.dumps(dict(jsonrpc="2.0", **m)).encode() + b"\n" for m in messages)
        owner = self.open()
        ticket = owner.gateway.authorize(dict(version=1, op="search", words="morning",
                                              pin=owner.describe()["pin"]), expires=150)
        with owner.listener() as server, ThreadPoolExecutor(1) as pool:
            args = [PYTHON, "-I", "-S", "-B", str(stage / PLUGIN / "adapter.py"),
                    server.getsockname(), str(os.getuid())]
            server.settimeout(5)
            client = pool.submit(subprocess.run, args, input=data, capture_output=True,
                                 cwd=self.parent, timeout=10, check=True)
            peer, _ = server.accept()
            self.assertEqual(owner.gateway.offer(peer, ticket), 0)
            output = client.result()
        self.assertEqual(output.stderr, b"")
        reply = json.loads(output.stdout.splitlines()[1])["result"]
        answer = json.loads(reply["content"][0]["text"])["result"]
        self.assertEqual(answer["hits"][0]["text"], "Morning hours.")
        self.assertFalse((self.path / "gateway.sock").exists())

    def test_reuse_alias_nesting_and_wrong_peer(self):
        other = self.parent / "alias"
        other.symlink_to(self.path)
        before = contents(self.path)
        for path in (other, self.path, self.path / "nested", self.path / ".." / "escape"):
            with self.assertRaises((OSError, Invalid)):
                Instance.create(path, "Garden", expires=200, **options())
        self.assertFalse((self.parent / "escape").exists())
        with self.assertRaises(Invalid):
            self.open(other)
        with self.assertRaises(Invalid):
            self.open(peer_uid=os.getuid() + 1)
        with self.assertRaises(Invalid):
            self.open(deployment=lambda: False)
        self.assertEqual(before, contents(self.path))

    def test_lost_commit_return_needs_owner_reconciliation(self):
        self.create(self.first)
        commit = store._commit

        def interrupted(db):
            commit(db)
            raise OSError("Interrupted")

        with patch.object(store, "_commit", interrupted), self.assertRaises(ValueError):
            self.add(self.path, b"One effect.")
        instance = self.open()
        self.assertEqual(instance.describe()["state"], "pending")
        with self.assertRaises(Invalid):
            instance.gateway.authorize(dict(version=1, op="status"), expires=150)
        self.assertEqual(instance.reconcile(), "committed")
        self.assertEqual(self.open().describe()["last_verified_cutoff"], 1)
        with self.assertRaises(Invalid):
            self.open().reconcile()

    def test_hold_and_stale_data_after_restart(self):
        self.create(self.first)
        first, _ = self.add(self.path, b"Old wording.")
        folder = self.path / ".kaybee-owner"
        registry = folder / "registry"
        db = folder / "collection" / store.DATABASE
        old = registry.read_bytes(), db.read_bytes()
        with self.assertRaises(Invalid):
            self.open().gateway.prepare("correct", "rose", None, approve, expires=150)
        registry.write_bytes(old[0])
        db.write_bytes(old[1])
        self.assertTrue(self.open().describe()["correction_pending"])
        instance = self.open()
        instance.restore(approve)
        instance = self.open()
        self.assertTrue(instance.describe()["correction_pending"])
        fields = request(operation="correct", predecessor=first["receipt"]["revision"],
                         raw=b"Corrected wording.")
        ticket, _ = instance.gateway.prepare("correct", "rose", fields, approve, expires=150)
        self.send(instance, "correct", ticket)
        self.assertTrue(self.open().describe()["ready"])
        registry.write_bytes(old[0])
        db.write_bytes(old[1])
        with self.assertRaises(Invalid):
            self.open()

    def test_missing_or_swapped_state(self):
        other = Instance.create(self.parent / "B", "Garden", expires=200, **options())
        for name in (".witness", ".witness/current", ".witness-pin", "backups", ".kaybee-owner"):
            path, replacement, saved = self.path / name, other.folder / name, self.parent / "saved"
            path.rename(saved)
            with self.assertRaises((OSError, Invalid)):
                self.open()
            replacement.rename(path)
            with self.assertRaises((OSError, Invalid)):
                self.open()
            path.rename(replacement)
            saved.rename(path)
        self.assertEqual(self.open().identity, self.first.identity)

    def test_clock_advances_on_disk_and_refuses_stale_session(self):
        before = self.first.gateway.witness.pin.serial
        current = self.open(clock=lambda: 101)
        self.assertGreater(current.gateway.witness.pin.serial, before)
        with self.assertRaises(Invalid):
            self.first.describe()
        with self.assertRaises(Invalid):
            self.open()
        with self.assertRaises(Invalid):
            self.open(clock=lambda: 200)

    def test_control_and_profile_aliases_refused(self):
        for name in (".witness-pin", ".witness/current", ".kaybee-owner/registry"):
            path, saved = self.path / name, self.parent / "held"
            path.rename(saved)
            path.symlink_to(saved)
            with self.assertRaises(Invalid):
                self.open()
            path.unlink()
            path.hardlink_to(saved)
            with self.assertRaises(Invalid):
                self.open()
            path.unlink()
            saved.rename(path)

    def test_restore_requires_verified_copy_and_consent(self):
        self.create(self.first)
        status = self.open().describe()
        with self.assertRaises(Invalid):
            self.open().restore(lambda _: False)
        self.assertEqual(self.open().describe(), status)
        active = self.open()
        manifest, = (self.path / "backups").glob("*.json")
        manifest.write_bytes(b"{}")
        with self.assertRaises(Invalid):
            active.restore(approve)
        self.assertTrue(self.open().describe()["backup_pending"])
        with self.assertRaises(Invalid):
            self.add(self.path, b"Blocked.")
        self.open().backup()
        self.assertFalse(self.open().describe()["backup_pending"])

    def test_restart_fences_missing_last_snapshot(self):
        self.create(self.first)
        manifest, = (self.path / "backups").glob("*.json")
        manifest.rename(self.parent / "missing")
        with self.assertRaises((Invalid, OSError)):
            self.open()
        self.assertTrue(self.open().describe()["backup_pending"])
        with self.assertRaises(Invalid):
            self.add(self.path, b"Missing snapshot.")

    def test_sync_error_after_pin_replace_leaves_fence(self):
        sync = gate._sync
        seen = []

        def failed(path):
            if path == self.path and not (path / ".witness-updating").exists() and not seen:
                seen.append(path)
                raise OSError("Directory sync failed")
            sync(path)

        with patch.object(gate, "_sync", failed), self.assertRaises(OSError):
            self.open(clock=lambda: 101)
        self.assertEqual(seen, [self.path])
        self.assertTrue((self.path / ".witness-updating").exists())
        with self.assertRaises(Invalid):
            self.open(clock=lambda: 102)

    def test_interrupted_restart_pin_update_stops_use(self):
        save = gate._save

        def interrupt(root, name, data):
            if name == ".witness-pin":
                raise OSError("Unable to publish pin")
            return save(root, name, data)

        with patch.object(gate, "_save", interrupt), self.assertRaises(OSError):
            self.open(clock=lambda: 101)
        self.assertTrue((self.path / ".witness-updating").exists())
        with self.assertRaises(Invalid):
            self.open()
        with self.assertRaises(Invalid):
            self.first.describe()


if __name__ == "__main__":
    print(json.dumps(Instance(Path(sys.argv[1]), **options()).describe()))
