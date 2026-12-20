"""Exercise real local pipes and process cleanup with disposable tools."""

from contextlib import redirect_stderr
from io import StringIO
import os
from pathlib import Path
from time import monotonic
import unittest
from unittest.mock import patch

from kaybee import pdf, store
from kaybee.connectors import Failure
from kaybee.ingest import ingest
from tests.museum import workspace
from tests.test_pdf import bulletin


def executable(path, body):
    with open(path, "x", encoding="utf-8",
              opener=lambda name, flags: os.open(name, flags, 0o700)) as script:
        script.write("#!/bin/sh\n" + body + "\n")


@unittest.skipUnless(os.name == "posix", "POSIX extractor fixtures")
class Extractor(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.root = self.folder / "library"
        store.initialize(self.root, "Local pages")
        self.document = self.folder / "map.pdf"
        self.document.write_bytes(bulletin(b"Friday"))
        self.tools = self.folder / "programs"
        self.tools.mkdir(mode=0o700)
        self.info = self.tools / "pdfinfo"
        self.text = self.tools / "pdftotext"

    def submit(self, directory):
        reader = pdf.PDF({"map": self.document}, pdf.Poppler(directory), "local/1")
        with store.connection(self.root) as db:
            meta = store.metadata(db)
        return ingest(self.root, reader, "map", allowed={"map"}, key="map",
                      base=meta["snapshot"], kb_id=meta["id"])

    def refusal(self, status, *, directory=None, deadline=3):
        before = {p.relative_to(self.folder) for p in self.folder.rglob("*")}
        data = store.location(self.root).read_bytes()
        errors = StringIO()
        start = monotonic()
        with patch.object(pdf, "TIMEOUT", deadline), redirect_stderr(errors):
            result = self.submit(directory or self.tools)
        self.assertLess(monotonic() - start, 1.5)
        self.assertEqual(result["status"], status)
        self.assertFalse(result["retryable"])
        self.assertEqual(result["receipts"], [])
        self.assertEqual(result["effect"], "none")
        self.assertNotIn("diagnostic", errors.getvalue())
        self.assertNotIn("example-sensitive", repr(result) + errors.getvalue())
        self.assertEqual(store.location(self.root).read_bytes(), data)
        self.assertEqual({p.relative_to(self.folder) for p in self.folder.rglob("*")}, before)
        return result

    def test_noisy_stderr_stops_before_tool_exit(self):
        executable(self.info, "printf 'example-sensitive diagnostic%20000s' '' >&2\n/bin/sleep 2")
        result = self.refusal("incomplete")
        self.assertEqual(result["code"], "extractor_diagnostic")

    def test_stdout_exceeds_byte_budget(self):
        executable(self.info, "printf '%70000s' ''\n/bin/sleep 2")
        self.refusal("incomplete")

    def test_later_page_overflow_discards_the_whole_document(self):
        executable(self.info, "printf 'Pages: 2\\n'")
        executable(self.text, 'case "$4" in 1) printf "Hall";; 2) printf "Map";; esac')
        with patch.object(pdf, "MAX_BYTES", self.document.stat().st_size + 6):
            self.assertEqual(self.refusal("incomplete")["code"], "capture_bytes")

    def test_file_delivery_and_empty_text_failures(self):
        reader = pdf.PDF({"map": self.document}, lambda raw: [" "], "sample/1")
        with patch.object(pdf, "MAX_BYTES", 6):
            for operation in (lambda: reader.read("map", None, {"map"}),
                              lambda: reader.capture("map", self.document.read_bytes(), "Map")):
                with self.assertRaises(Failure) as caught:
                    operation()
                self.assertEqual(caught.exception.code, "incomplete")
                self.assertEqual(caught.exception.detail, "capture_bytes")
        with self.assertRaises(Failure) as caught:
            reader.capture("map", self.document.read_bytes(), "Map")
        self.assertEqual(caught.exception.detail, "no_searchable_text")

    def test_timeout_includes_descendant_holding_pipes(self):
        executable(self.info, "/bin/sleep 2 &\nwait")
        self.refusal("incomplete", deadline=0.2)

    def test_closed_streams_do_not_cancel_deadline(self):
        executable(self.info, "exec 1>&- 2>&-\nexec /bin/sleep 2")
        self.refusal("incomplete", deadline=0.2)

    def test_untrusted_locations_refused_before_launch(self):
        executable(self.info, "exit 3")
        link = self.folder / "linked"
        link.symlink_to(self.tools, target_is_directory=True)
        self.refusal("unsupported", directory=link)
        self.info.rename(self.tools / "other")
        self.info.symlink_to("other")
        self.refusal("unsupported")

    def test_writable_tool_or_directory_refused(self):
        executable(self.info, "exit 3")
        self.info.chmod(0o722)
        self.refusal("unsupported")
        self.info.chmod(0o700)
        self.tools.chmod(0o770)
        self.refusal("unsupported")

    def test_page_numbers_survive_an_empty_page(self):
        executable(self.info, "printf 'Pages: 3\\n'")
        executable(self.text, 'case "$4" in 1) printf "Hall";; 3) printf "Map";; esac')
        response = self.submit(self.tools)
        self.assertEqual(response["status"], "partial")
        self.assertEqual(response["omissions"], ["page 2 no extracted text"])
        with store.connection(self.root) as db:
            hits = store.search(db, "Map", 1, 0)["hits"]
            self.assertEqual(hits[0]["citation"]["locator"], "page 3")
            self.assertEqual(store.original(db, hits[0]["citation"]["revision"]),
                             self.document.read_bytes())
