"""Exercise the staged caller and runner in an unrelated synthetic home."""
from pathlib import Path
import sqlite3
import unittest

from tests import test_trial_caller as fixture


@unittest.skipIf(fixture.PackagedCaller.__unittest_skip__ if hasattr(
    fixture.PackagedCaller, "__unittest_skip__") else False, "Requires the target Mac")
class PackagedSearch(unittest.TestCase):
    def test_page_and_damage(self):
        caller = fixture.PackagedCaller()
        caller.setUp()
        self.addCleanup(caller.doCleanups)
        self.assertEqual((caller.plugin / "core/kaybee/evidence.py").read_bytes(),
                         Path("kaybee/evidence.py").read_bytes())
        caller.prepare("trial", "create")
        caller.request("create")
        file = caller.root / "reports.md"
        file.write_bytes(b"x" * 16385)
        caller.prepare("trial", "add", "Garden", file, fail=True)
        file.write_bytes(b"Rose.\n\n" * 13)
        caller.prepare("trial", "add", "Garden", file)
        caller.request("add")
        pin = caller.request("status")["result"]["pin"]
        self.assertFalse(caller.request("search", words="mint", pin=pin)["result"]["hits"])
        page = caller.request("search", words="rose", pin=pin)["result"]
        self.assertEqual([h["start"] for h in page["hits"]], list(range(0, 84, 7)))
        caller.request("search", words="mint", pin=pin, cursor=page["cursor"], denied=True)
        last = caller.request("search", words="rose", pin=pin, cursor=page["cursor"])["result"]
        self.assertEqual([h["start"] for h in last["hits"]], [84])
        self.assertFalse(last["truncated"])
        path, = caller.home.rglob("local.sqlite3")
        db = sqlite3.connect(path)
        try:
            self.assertEqual(db.execute("DELETE FROM positions WHERE ordinal=1").rowcount, 1)
            db.commit()
        finally:
            db.close()
        caller.request("search", words="rose", pin=pin, denied=True)
