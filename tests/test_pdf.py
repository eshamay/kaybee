"""Generate a small PDF at test time. No binary fixture or account required."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from kaybee.connectors import Failure, collect
from kaybee.drive import Drive, FILES
from kaybee.pdf import PDF, Poppler
from kaybee.transport import Response
from kaybee.web import Web
from tests.test_connectors import exercise


def bulletin(day):
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [4 0 R 6 0 R 8 0 R] /Count 3 >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    for words in (b"Hall " + day, b"", b"Hall map"):
        stream = b"BT /F 14 Tf 50 200 Td (" + words + b") Tj ET\n"
        objects.extend([
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] "
            b"/Resources << /Font << /F 3 0 R >> >> /Contents %d 0 R >>" % (len(objects) + 2),
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"endstream",
        ])
    data = bytearray(b"%PDF-1.4\n%\x88\xfe\x87\xff\n")
    table = bytearray(b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1))
    for number, obj in enumerate(objects, 1):
        table.extend(b"%010d 00000 n \n" % len(data))
        data.extend(b"%d 0 obj\n" % number + obj + b"\nendobj\n")
    trailer = b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n" % (len(objects) + 1, len(data))
    return bytes(data + table + trailer + b"%%EOF\n")


class PhysicalPages(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name).resolve()
        self.paths = [folder / name for name in ("one.pdf", "two.pdf")]
        for path, day in zip(self.paths, (b"Friday", b"Sunday")):
            path.write_bytes(bulletin(day))

    def readers(self, extract, method):
        return [PDF({"notice": path}, extract, method) for path in self.paths]

    def test_contract(self):
        def supplied(data):
            return ["Hall Friday" if b"Friday" in data else "Hall Sunday", "", "Hall map"]
        readers = self.readers(supplied, "fixture/1")
        exercise(self, *readers, "notice", {"notice"}, "Hall", status="partial")
        self.check_routes(readers[0])

    def check_routes(self, reader):
        raw = self.paths[0].read_bytes()
        direct, gaps = collect(reader, "notice", {"notice"})
        self.assertIn("page 2 no extracted text", gaps)
        self.assertEqual([p[0] for p in direct[0].segments], ["page 1", "page 3"])
        self.assertIn("Hall Friday", direct[0].segments[0][1])
        self.assertIn("Hall map", direct[0].segments[1][1])
        page = "https://example.invalid/index"
        link = "https://example.invalid/notice.pdf"

        def get(url, params):
            if url == page:
                return Response(b'<a href="notice.pdf">Notice</a>', "text/html")
            if url == FILES:
                return json.dumps({"files": [dict(id="D", parents=["Box"], name="Notice",
                                                  mimeType="application/pdf", version="3")]}).encode()
            if url == FILES + "/D":
                self.assertEqual(params["supportsAllDrives"], "true")
            self.assertIn(url, (link, FILES + "/D"))
            return Response(raw, "application/pdf", "edition1")

        web = Web(get, start=page, pdf=reader.capture)
        items, gaps = collect(web, None, {page, link})
        linked = next(item for item in items if item.ref == link)
        drive = Drive(get, "Box", {}, pdf=reader.capture)
        routed = collect(drive, None, {"D"})[0][0]
        self.assertEqual(len({direct[0].identity, linked.identity, routed.identity}), 3)
        for item in (linked, routed):
            self.assertEqual(item.raw, raw)
            self.assertEqual(item.segments, direct[0].segments)

    def test_failure_and_scope(self):
        def faulty(data):
            raise TimeoutError()
        for extract, code in ((faulty, "retry"), (lambda data: [" "], "incomplete"),
                              (Poppler("relative"), "unsupported")):
            with self.assertRaises(Failure) as error:
                collect(self.readers(extract, "test/1")[0], "notice", {"notice"})
            self.assertEqual(error.exception.code, code)
        with self.assertRaises(Failure) as error:
            collect(self.readers(faulty, "test/1")[0], "another", {"another"})
        self.assertEqual(error.exception.code, "denied")

    def test_ambiguous_page_count(self):
        with patch("kaybee.pdf._run", return_value=b"Title: Log\nPages: 1\nPages: 3\n") as run:
            with self.assertRaisesRegex(Failure, "incomplete"):
                Poppler(".")(bulletin(b"Friday"))
            run.assert_called_once()

    @unittest.skipUnless(os.environ.get("KAYBEE_POPPLER_BIN"), "optional local Poppler integration")
    def test_poppler(self):
        readers = self.readers(Poppler(os.environ["KAYBEE_POPPLER_BIN"]), "poppler/test")
        self.check_routes(readers[0])
        exercise(self, *readers, "notice", {"notice"}, "Hall", status="partial")
