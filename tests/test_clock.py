"""A restored history can be ahead of the destination clock."""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from kaybee import actions, recovery, store
from kaybee.evidence import Invalid
from tests.museum import call, workspace
from tests.test_compatibility import inventory


def draft(db, key, base):
    changes = [dict(type="subject", id=key, name=key, scope="map", aliases=[], description="Bay")]
    digest = actions.propose(db, key, base, changes)["digest"]
    return actions.apply(db, key, base, changes, digest)


def receipt(db, key, base):
    return store.receive(db, b"Shoreline.", "Atlas", key, base)


class Clock(unittest.TestCase):
    def check_restore(self, latest, first, second):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        active, backup, restored = (Path(tmp.name) / name for name in ("one", "two", "three"))
        store.initialize(active, "Clock")
        future = datetime.now(timezone.utc) + timedelta(days=30)
        with store.connection(active, write=True) as db, patch("kaybee.actions.datetime") as event, \
                patch("kaybee.store.datetime") as source:
            event.now.return_value = source.now.return_value = future - timedelta(days=1)
            first(db, "one", store.metadata(db)["snapshot"])
            event.now.return_value = source.now.return_value = future
            second(db, "two", store.metadata(db)["snapshot"])
            base = store.metadata(db)["snapshot"]
        before = inventory(active, 4)
        saved = call(active, "backup", "--base", base, "--destination", backup)
        manifest = json.loads((backup / "manifest.json").read_bytes())
        self.assertEqual(saved["result"], manifest)
        self.assertEqual(set(manifest), {"schema", "kb_id", "snapshot", "through",
                                         "inventory", "received", "sha256"})
        opened = call(backup, "restore", "--base", base, "--destination", restored,
                      "--digest", manifest["sha256"])
        token = opened["result"]["restored_snapshot"]
        self.assertNotEqual(token, base)
        original = inventory(restored, 4)
        for table in ("sources", "actions", "dependencies"):
            self.assertEqual(original[table], before[table])
        errors = []
        for append in (receipt, draft):
            with self.assertRaises(Invalid) as error:
                with store.connection(restored, write=True) as db:
                    append(db, "three", token)
            errors.append(str(error.exception))
            self.assertEqual(inventory(restored, 4), original)
        for result in (saved, opened, call(restored, "status")):
            errors.append(" ".join(result["warnings"]))
        for text in errors:
            self.assertIn("clock", text)
            self.assertIn("wait", text)
            self.assertIn(latest, text)
            self.assertIn(future.isoformat(), text)
        with store.connection(restored, write=True) as db, patch("kaybee.actions.datetime") as event, \
                patch("kaybee.store.datetime") as source, patch("kaybee.recovery.datetime") as clock:
            event.now.return_value = source.now.return_value = clock.now.return_value = future
            self.assertEqual(recovery.clock_warnings(db), [])
            first(db, "three", token)
        self.assertNotEqual(inventory(restored, 4)["kb"][0]["snapshot"], token)
        self.assertEqual(inventory(backup, 4), before)
        self.assertEqual(inventory(active, 4), before)

    def test_future_action_then_retry_receipt(self):
        self.check_restore("action", receipt, draft)

    def test_future_receipt_then_retry_action(self):
        self.check_restore("receipt", draft, receipt)
