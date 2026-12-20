"""Rollback of both replaceable files. The independent pin is simulated."""

import json
import os
import unittest
from unittest.mock import patch

from kaybee.local import Invalid, gate, store, witness
from tests.test_gateway_integration import Owner
from tests.test_local_recovery import TARGET
from tests.test_local_store import approve


@unittest.skipUnless(TARGET, "K1 requires the pinned Mac runtime")
class CurrentWitness(Owner, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.registry = self.root / "registry"
        self.database = self.root / "collection/local.sqlite3"
        self.external = self.current.directory / "current"
        self.old = self.call(self.prepare(raw=b"Gate closed.")[0])["receipt"]["revision"]
        self.original = self.registry.read_bytes(), self.database.read_bytes()

    def state(self):
        record = json.loads(self.external.read_bytes())
        self.assertEqual(record["serial"], self.current.pin.serial)
        return record["state"]

    def rollback(self):
        self.registry.write_bytes(self.original[0])
        self.database.write_bytes(self.original[1])
        self.restart()

    def correct(self, raw):
        return self.prepare(operation="correct", predecessor=self.old, raw=raw)

    def held(self):
        self.assertEqual(self.state()["hold"], ["rose"])
        status = self.read()
        self.assertTrue(status["correction_pending"])
        self.assertFalse(status["ready"])
        with self.assertRaises(ValueError):
            self.read("search", pin=status["pin"], words="closed")
        old = self.read("passage", pin=status["pin"], cutoff=1,
                        revision=self.old, start=0, end=12)
        self.assertTrue(old["historical_only"])
        self.assertEqual(old["as_recorded"]["text"], "Gate closed.")
        with self.gateway.owner("status") as session:
            self.assertEqual(self.vault.backup(session)["cutoff"], 1)

    def test_rejected_notice_survives_joint_rollback(self):
        stale = self.gateway.authorize(dict(version=1, op="status"), expires=180)
        prior = self.state()
        marker = b"password=do-not-retain"
        with self.assertRaises(Invalid):
            self.correct(marker)
        self.assertGreater(self.state()["policy"]["epoch"], prior["policy"]["epoch"])
        self.assertEqual(self.original, (self.registry.read_bytes(), self.database.read_bytes()))
        self.assertNotIn(marker, self.external.read_bytes())
        with self.assertRaises(ValueError):
            self.call(stale)
        self.rollback()
        self.held()
        self.call(self.correct(b"Open Sunday.")[0])
        self.assertIsNone(self.state()["hold"])
        self.assertEqual(self.read()["cutoff"], 2)

    def test_over_limit_notice_survives_joint_rollback(self):
        with self.assertRaises(Invalid):
            self.correct(b"x" * 16_385)
        self.rollback()
        self.held()

    def test_interrupted_input_after_notice(self):
        def interruption():
            self.assertEqual(self.state()["hold"], ["rose"])
            raise InterruptedError

        with self.assertRaises(InterruptedError):
            self.gateway.prepare("correct", "rose", interruption, approve, expires=150)
        self.rollback()
        self.held()

    def test_committed_checkpoint_fences_old_registry_and_database(self):
        # Preserve the original inode too, so refusal cannot rely on path
        # replacement alone. Capture it during the next atomic publication.
        saved = self.parent / "old registry"
        replace = os.replace

        def preserve(src, dest):
            if dest == self.registry and not saved.exists():
                replace(dest, saved)
            replace(src, dest)

        with patch.object(gate.os, "replace", preserve):
            self.call(self.correct(b"Open Sunday.")[0])
        state = self.state()
        self.assertEqual(state["checkpoint"]["receipts"], 3)
        self.assertEqual(state["checkpoint"]["selection"]["tip"], self.read()["tip"])
        replace(saved, self.registry)
        self.rollback()
        self.assertEqual(self.original, (self.registry.read_bytes(), self.database.read_bytes()))
        with self.assertRaises(Invalid):
            self.read()
        self.assertEqual(self.state(), state)

    def test_intent_synced_before_commit_restart_and_exact_resolution(self):
        handle, key = self.correct(b"Open Sunday.")
        original = store._commit
        observed = []

        def cut(db):
            observed.append(self.state()["checkpoint"]["pending"])
            original(db)
            raise OSError("Lost return")

        with patch.object(store, "_commit", cut), self.assertRaises(ValueError):
            self.call(handle)
        self.assertEqual(len(observed), 1)
        self.assertEqual((observed[0]["key"], observed[0]["sequence"]), (key, 2))
        self.restart()
        self.assertEqual(self.state()["checkpoint"]["pending"], observed[0])
        with self.assertRaises(Invalid):
            self.read()
        with self.gateway.owner("receipt") as session:
            self.assertEqual(session.reconcile(), "committed")
        self.assertIsNone(self.state()["checkpoint"]["pending"])
        self.assertEqual(self.read("receipt", handle=key)["receipt"]["sequence"], 2)
        self.assertTrue(self.read()["ready"])

    def test_missing_swapped_or_stale_authority_refuses(self):
        old_pin = self.current.pin
        old = self.external.read_bytes()
        with self.assertRaises(Invalid):
            self.correct(b"")
        current_pin = self.current.pin
        self.assertGreater(current_pin.serial, old_pin.serial)
        with self.assertRaises(Invalid):
            witness.Witness(self.current.directory, old_pin).read(self.root)
        self.external.write_bytes(old)
        with self.assertRaises(Invalid):
            self.read()
        saved = self.parent / "removed"
        self.external.rename(saved)
        with self.assertRaises(Invalid):
            self.read()
        self.external.symlink_to(saved)
        with self.assertRaises(Invalid):
            self.read()

    def test_conflicting_or_frozen_authority_never_resumes(self):
        extra = self.root / "witness"
        extra.write_bytes(self.external.read_bytes())
        with self.assertRaises(Invalid):
            self.read()
        extra.unlink()
        self.gateway.freeze()
        self.rollback()
        self.assertTrue(self.state()["policy"]["frozen"])
        with self.assertRaises(Invalid):
            self.read()

    def test_uncertain_witness_sync_disables_object_before_effect(self):
        handle, _ = self.correct(b"Open Sunday.")
        sync = gate._sync

        def fail(path):
            if path == self.current.directory:
                raise OSError("Simulated directory sync failure")
            sync(path)

        with patch.object(gate, "_sync", fail), self.assertRaises(ValueError):
            self.call(handle)
        self.assertIsNone(self.current.pin)
        self.assertEqual(self.database.read_bytes(), self.original[1])
        with self.assertRaises(Invalid):
            self.read()
