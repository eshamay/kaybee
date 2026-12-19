"""Build the checkout-free archive and compare every member to its source."""

from hashlib import sha256
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from tests.test_plugin import FILES, PLUGIN
from tools import build_plugin, build_trial


ARCHIVE = "kaybee-trial-0.2.0.zip"
EXAMPLES = ("ridge.md", "shuttle.txt", "shuttle-update.txt")


class TrialBundle(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="Trial bundle ")
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        self.target = self.home / "Trial delivery"

    def test_archive_in_isolated_process(self):
        command = [sys.executable, "-I", "-S", "-B", "tools/build_trial.py", str(self.target)]
        result = subprocess.run(command, capture_output=True, check=True, timeout=20)
        self.assertEqual(result.stderr, b"")
        record = json.loads(result.stdout)
        self.assertEqual({p.name for p in self.target.iterdir()},
                         {ARCHIVE, ARCHIVE + ".sha256", "QUICKSTART.md"})
        archive = self.target / ARCHIVE
        data = archive.read_bytes()
        digest = sha256(data).hexdigest()
        self.assertEqual((self.target / (ARCHIVE + ".sha256")).read_bytes(),
                         f"{digest}  {ARCHIVE}\n".encode())
        expected = {
            "QUICKSTART.md": Path("docs/trial/QUICKSTART.md").read_bytes(),
            "RELEASE.md": Path("docs/release.md").read_bytes(),
            "FEEDBACK.md": Path("docs/trial/FEEDBACK.md").read_bytes(),
            "marketplace/.agents/plugins/marketplace.json": build_plugin.catalog(),
        }
        for sample in EXAMPLES:
            name = "samples/" + sample
            expected[name] = (Path("docs/trial") / name).read_bytes()
            self.assertIn(name.encode(), expected["QUICKSTART.md"])
        for source in FILES:
            target = source if PLUGIN in source.parents else PLUGIN / "core" / source
            expected["marketplace/" + target.as_posix()] = source.read_bytes()
        self.assertEqual((self.target / "QUICKSTART.md").read_bytes(), expected["QUICKSTART.md"])
        self.assertEqual(record, {"archive": ARCHIVE, "sha256": digest, "bytes": len(data),
                                  "files": len(expected)})
        dirs = {str(p) + "/" for k in expected for p in Path(k).parents if p != Path(".")}
        with zipfile.ZipFile(archive) as bundle:
            self.assertEqual(bundle.comment, b"")
            self.assertEqual(bundle.namelist(), sorted(set(expected) | dirs))
            self.assertIsNone(bundle.testzip())
            for item in bundle.infolist():
                self.assertEqual(item.date_time, (1980, 1, 1, 0, 0, 0))
                self.assertEqual((item.extra, item.comment), (b"", b""))
                if item.is_dir():
                    self.assertEqual(item.external_attr >> 16, stat.S_IFDIR | 0o700)
                    self.assertEqual(item.file_size, 0)
                else:
                    self.assertEqual(item.external_attr >> 16, stat.S_IFREG | 0o600)
                    self.assertEqual(bundle.read(item), expected[item.filename])
            bundle.extractall(self.home / "Unpacked trial")
        for name, content in expected.items():
            self.assertEqual((self.home / "Unpacked trial" / name).read_bytes(), content)

    def test_reproducible_without_overwrite(self):
        other = self.home / "Second"
        self.assertEqual(build_trial.build(self.target), build_trial.build(other))
        first = (self.target / ARCHIVE).read_bytes()
        self.assertEqual(first, (other / ARCHIVE).read_bytes())
        with self.assertRaises(FileExistsError):
            build_trial.build(self.target)
        self.assertEqual((self.target / ARCHIVE).read_bytes(), first)

    def test_refuse_unsafe_or_incomplete_inputs(self):
        alias = self.home / "link"
        alias.symlink_to(self.home)
        for target in (Path("relative"), alias / "bundle", Path.cwd() / "release"):
            with self.assertRaises(ValueError):
                build_trial.build(target)
        with patch.object(build_plugin, "contents", side_effect=ValueError("Invalid sources")):
            with self.assertRaises(ValueError):
                build_trial.build(self.target)
        self.assertFalse(self.target.exists())


if __name__ == "__main__":
    unittest.main()
