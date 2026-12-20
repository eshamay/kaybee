"""Check where an interrupted fixture or backup leaves its files."""

import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

from kaybee import recovery, store
from tests.museum import ROOT, require_workspace, workspace


def interrupt(stage):
    from tests.test_recovery import Recovery

    fixture = Recovery()
    fixture.setUp()
    if stage == "fixture":
        os._exit(71)
    if stage == "backup":
        # Stop after verification, just before publishing the database.
        link = os.link

        def before_publication(src, dest):
            if Path(dest).name == store.DATABASE:
                os._exit(71)
            link(src, dest)

        with store.connection(fixture.root) as db:
            with patch.object(os, "link", before_publication):
                recovery.copy(db, fixture.root, fixture.backup)


class Workspace(unittest.TestCase):
    def test_checkout_is_never_a_fixture_parent(self):
        for parent in (ROOT, ROOT / "tests"):
            with patch("tests.museum.gettempdir", return_value=str(parent)):
                with self.assertRaisesRegex(ValueError, "outside"):
                    workspace()
        with self.assertRaises(ValueError):
            require_workspace(ROOT)

    def test_temporary_directory_alias(self):
        with workspace() as tmp:
            alias = Path(tmp) / "alias"
            alias.symlink_to(tmp, target_is_directory=True)
            with patch("tests.museum.gettempdir", return_value=str(alias)):
                with workspace() as folder:
                    self.assertEqual(Path(folder).parent, Path(tmp))
                    require_workspace(Path(folder))

    def test_abrupt_exit_leaves_only_external_files(self):
        with workspace() as tmp:
            checkout = Path(tmp) / "checkout"
            # A regression must leave residue only in this disposable copy.
            for package in ("kaybee", "tests"):
                target = checkout / package
                target.mkdir(parents=True)
                for path in (ROOT / package).glob("*.py"):
                    shutil.copyfile(path, target / path.name)

            def inventory():
                return {p: p.read_bytes() for p in checkout.rglob("*") if p.is_file()}

            before = inventory()
            for stage in ("fixture", "backup"):
                with self.subTest(stage=stage):
                    scratch = Path(tmp) / stage
                    scratch.mkdir()
                    child = subprocess.run(
                        [sys.executable, "-B", "-m", "tests.test_workspace", stage],
                        cwd=checkout, env=dict(os.environ, TMPDIR=str(scratch)), timeout=30)
                    self.assertEqual(child.returncode, 71)
                    self.assertEqual(inventory(), before)
                    folder, = scratch.iterdir()
                    self.assertTrue((folder / "input.txt").is_file())
                    if stage == "backup":
                        backup = folder / "backup"
                        copy, = backup.glob(".copy-*")
                        self.assertGreater(copy.stat().st_size, 0)
                        self.assertFalse((backup / store.DATABASE).exists())


if __name__ == "__main__":
    interrupt(sys.argv[1])
