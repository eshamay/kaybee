"""Offline reader routing and permanent failures at resource boundaries."""

import json
from contextlib import redirect_stderr
from io import StringIO
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from kaybee import store
from kaybee.connectors import Failure, Page, collect
from kaybee.drive import Drive, FILES
from kaybee.ingest import ingest
from kaybee.pdf import PDF, Poppler
from kaybee.slack import Slack
from kaybee.transport import Response
from kaybee.web import Web
from tests.museum import workspace
from tests.test_connectors import Paged
from tests.test_drive import entry
from tests.test_extractor import executable
from tests.test_slack import Host, PARENT, ROOT as PARENT_TS, page
from tests.test_web import FILE, START, Site


class ReaderLimits(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.root = self.folder / "kb"
        store.initialize(self.root, "Reader limits")

    def refuse(self, reader, ref, allowed, status, code):
        with store.connection(self.root) as db:
            info = store.metadata(db)
        result = ingest(self.root, reader, ref, allowed=allowed, key="sample",
                        base=info["snapshot"], kb_id=info["id"])
        self.assertEqual(result["status"], status)
        self.assertEqual(result["code"], code)
        self.assertFalse(result["retryable"])
        self.assertEqual(result["effect"], "none")
        with store.connection(self.root) as db:
            self.assertEqual(store.metadata(db)["snapshot"], info["snapshot"])
        return result

    def test_pdf_routing_uses_the_media_type(self):
        pdf = PDF({}, lambda raw: ["Map"], "fixture/1")
        document = Response(b"%PDF-example", " Application/PdF ; version=1.4")
        listing = json.dumps({"files": [entry(mime=" APPLICATION/pdf ")]}).encode()
        host = Site({FILES: listing, FILES + "/D": document, FILE: document})
        drive = Drive(host, "Box", {}, pdf=pdf.capture)
        web = Web(host, pdf=pdf.capture)
        for reader, ref, allowed in ((drive, None, {"D"}), (web, FILE, {FILE})):
            with self.subTest(reader=type(reader).__name__):
                (item,), gaps = collect(reader, ref, allowed)
                self.assertEqual(gaps, ())
                self.assertEqual(item.raw, document.body)
                self.assertEqual(item.segments, (("page 1", "Map"),))
        host.pages[FILES + "/D"] = Response(document.body, "text/plain")
        with self.assertRaisesRegex(Failure, "invalid"):
            collect(drive, None, {"D"})

    def test_large_link_set_stops_before_following_a_link(self):
        urls = [START + str(n) for n in range(2400)]
        text = "".join(f'<a href="{url}">Link</a>' for url in urls)
        site = Site({START: Response(text.encode(), "text/html")})
        reader = Web(site, start=START)
        allowed = {START, *urls}
        with patch("kaybee.web.json.dumps") as encode, self.assertRaises(Failure) as error:
            reader.read(None, None, allowed)
        encode.assert_not_called()
        self.assertEqual(error.exception.limit, 8192)
        site.calls.clear()
        result = self.refuse(reader, None, allowed, "invalid_cursor", "cursor_capacity")
        self.assertEqual(result["limit"], 8192)
        self.assertEqual(site.calls, [(START, {})])

    def test_collector_cursor_limit_is_inclusive(self):
        long = "a" * 8192
        reply = Paged({None: Page(cursor=long), long: Page()})
        self.assertEqual(collect(reply, None, set()), ((), ()))
        reader = Paged({None: Page(cursor=long + "b")})
        result = self.refuse(reader, None, set(), "invalid_cursor", "cursor_capacity")
        self.assertEqual(result["limit"], len(long))

    def test_slack_cursor_capacity_during_discovery_and_intake(self):
        cursor = "a" * 8192
        host = Host(page(cursor=cursor), page(PARENT))
        reader = Slack(host, "T1", "C1", PARENT_TS)
        ref = reader.ref(PARENT_TS)
        self.assertEqual(reader.discover()[0], (ref,))
        host = Host(page(PARENT, cursor=cursor + "b"))
        reader = Slack(host, "T1", "C1", PARENT_TS)
        with self.assertRaises(Failure) as error:
            reader.discover()
        self.assertEqual(error.exception.detail, "cursor_capacity")
        self.assertEqual(error.exception.limit, len(cursor))
        result = self.refuse(reader, None, {ref}, "invalid_cursor", "cursor_capacity")
        self.assertEqual(result["limit"], len(cursor))
        self.assertNotIn(cursor, repr(result))
        self.assertEqual(len(host.requests), 2)

    def test_unknown_slack_error_is_not_transient(self):
        reader = Slack(Host(b'{"ok":false,"error":"unknown_failure"}'), "T1", "C1")
        result = self.refuse(reader, None, {reader.ref(PARENT_TS)}, "retry", "provider")
        self.assertNotIn("unknown_failure", repr(result))

    def test_pdf_page_limits_depend_on_the_extractor(self):
        pages = ["Map"] * 4096
        pdf = PDF({}, lambda data: pages, "sample/1")
        raw = b"%PDF-example"
        item = pdf.capture("sample", raw, "Map")
        self.assertEqual(item.segments[-1][0], "page 4096")
        pages.append("Index")
        with self.assertRaisesRegex(Failure, "incomplete"):
            pdf.capture("sample", raw, "Map")
        with patch("kaybee.pdf._run", return_value=b"Pages: 501\n") as run:
            with self.assertRaisesRegex(Failure, "incomplete"):
                Poppler(self.folder)(raw)
            run.assert_called_once()

    @unittest.skipUnless(os.name == "posix", "POSIX extractor fixture")
    def test_successful_extractor_with_diagnostics(self):
        path = self.folder / "sample.pdf"
        path.write_bytes(b"%PDF-example")
        executable(self.folder / "pdfinfo", "printf 'Pages: 1\\n'\nprintf 'private diagnostic' >&2")
        pdf = PDF({"sample": path}, Poppler(self.folder), "sample/1")
        errors = StringIO()
        with redirect_stderr(errors):
            result = self.refuse(pdf, "sample", {"sample"}, "incomplete", "extractor_diagnostic")
        self.assertNotIn("private diagnostic", repr(result) + errors.getvalue())
