"""Exercise search through the staged adapter and a separate owner profile."""

from contextlib import closing
from pathlib import Path
import sqlite3
import unittest

from kaybee.local import Invalid
from tests.test_gateway_caller import Client
from tests.test_gateway_selection import write_input
from tests.test_local_recovery import TARGET


@unittest.skipUnless(TARGET, "Requires the target Mac")
class PackagedSearch(Client, unittest.TestCase):
    def test_page_and_damage(self):
        self.assertFalse((self.plugin / "core").exists())
        for module in ("adapter.py", "channel.py"):
            self.assertEqual((self.plugin / module).read_bytes(),
                             (Path("plugins/kaybee") / module).read_bytes())
        self.create()
        file = write_input(self.root / "reports.md", b"x" * 16385)
        with self.assertRaises(Invalid):
            self.prepare("add", "Garden", file)
        write_input(file, b"Rose.\n\n" * 13)
        ticket, _ = self.prepare("add", "Garden", file)
        self.exchange({"op": "add"}, ticket)
        pin = self.read()["result"]["pin"]
        self.assertFalse(self.read("search", words="mint", pin=pin)["result"]["hits"])
        page = self.read("search", words="rose", pin=pin)["result"]
        self.assertEqual([h["start"] for h in page["hits"]], list(range(0, 84, 7)))
        self.read("search", words="mint", pin=pin, cursor=page["cursor"], denied=True)
        last = self.read("search", words="rose", pin=pin, cursor=page["cursor"])["result"]
        self.assertEqual([h["start"] for h in last["hits"]], [84])
        self.assertFalse(last["truncated"])
        path = self.gateway.root / "collection/local.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("DELETE FROM positions WHERE ordinal=1").rowcount, 1)
            db.commit()
        self.read("search", words="rose", pin=pin, denied=True)
