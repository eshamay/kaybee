"""Resource limits apply before a new large file is read, and never shorten evidence."""

from pathlib import Path
import unittest
from unittest.mock import patch

from kaybee import __main__ as cli, store
from kaybee.evidence import Invalid
from tests.museum import workspace


class Admission(unittest.TestCase):
    def test_oversized_replay_only(self):
        with workspace() as folder:
            root = Path(folder) / "book"
            path = Path(folder) / "file.txt"
            path.write_bytes(b"Take this whole record.")
            store.initialize(root, "Sizes")
            with store.connection(root) as db:
                base = store.metadata(db)["snapshot"]

            def receive(key):
                return cli.run(cli.parser().parse_args([
                    "receive", "--kb", str(root), "--base", base,
                    "--input", str(path), "--key", key, "--origin", "Record"]))

            first = receive("one")
            with patch.object(store, "MAX_BYTES", 16):
                self.assertTrue(receive("one")["result"]["replayed"])
                with patch("builtins.open", side_effect=AssertionError("Oversize file opened")):
                    with self.assertRaisesRegex(Invalid, "16 bytes"):
                        receive("two")
                path.write_bytes(b"take this whole record.")
                with self.assertRaises(Invalid):
                    receive("one")
            with store.connection(root) as db:
                self.assertEqual(store.metadata(db)["snapshot"], first["snapshot"])
