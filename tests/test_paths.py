"""Explicit local paths, permissions and advisory location warnings."""

import os
from pathlib import Path
import unittest

from tests.museum import call, workspace
from kaybee import store


class LocalPaths(unittest.TestCase):
    def setUp(self):
        temp = workspace()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def test_reader_identity(self):
        root = self.folder / "kb"
        for result in (call(root, "init", "--purpose", "Notes"), call(root, "status")):
            self.assertEqual(result["version"], 1)
            self.assertEqual(result["result"]["reader_version"], store.READER_VERSION)
            self.assertEqual(result["result"]["schema"], 4)

    def test_linked_ancestor(self):
        target = self.folder / "undisclosed"
        target.mkdir()
        link = self.folder / "alias"
        link.symlink_to(target, target_is_directory=True)
        root = target / "notes"
        err = call(link / "notes", "init", "--purpose", "Notes", fail=True)
        self.assertFalse(root.exists())
        base = call(root, "init", "--purpose", "Notes")["snapshot"]
        (target / "note.txt").write_text("Only local text.", encoding="utf8")
        args = ("--key", "first", "--origin", "notes", "--base", base)
        for result in (err, call(link / "notes", "status", fail=True),
                       call(root, "receive", *args, "--input", link / "note.txt", fail=True),
                       call(root, "backup", "--destination", link / "backup", "--base", base, fail=True)):
            self.assertIn(f"component {len(link.parts)-1}", result["error"])
            self.assertNotIn(target.name, result["error"])
        self.assertFalse((target / "backup").exists())
        call(root, "receive", *args, "--input", target / "note.txt")

    def test_known_locations(self):
        sync = self.folder / "Dropbox"
        sync.mkdir()
        for result in (call(sync / "kb", "init", "--purpose", "Notes"), call(sync / "kb", "status")):
            self.assertTrue(any("unsynced" in text for text in result["warnings"]))
        self.assertTrue(store.location_warnings(Path("/net/server/kb")))
        self.assertFalse(store.location_warnings(Path("/local/netting")))

    @unittest.skipUnless(os.name == "posix", "requires POSIX mode bits")
    def test_private_files(self):
        root, backup, restored = (self.folder / n for n in ("one", "two", "three"))
        mask = os.umask(0)
        try:
            base = call(root, "init", "--purpose", "Notes")["snapshot"]
            info = call(root, "backup", "--destination", backup, "--base", base)["result"]
            call(backup, "restore", "--destination", restored, "--base", base,
                 "--digest", info["sha256"])
        finally:
            os.umask(mask)
        for path in [store.location(r) for r in (root, backup, restored)] + [backup / "manifest.json"]:
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
