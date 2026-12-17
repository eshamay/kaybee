"""Synthetic HTTPS responses. No socket, browser or document service."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from kaybee import store
from kaybee.connectors import Failure, collect
from kaybee.ingest import ingest
from kaybee.pdf import PDF
from kaybee.transport import Response
from kaybee.web import Web
from tests.test_connectors import exercise


START = "https://example.invalid/news/"
ARTICLE = START + "notice"
FILE = START + "notes.pdf"


class Site:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def __call__(self, url, params):
        self.calls.append((url, params))
        reply = self.pages[url]
        if isinstance(reply, Exception):
            raise reply
        return reply


class WebReader(unittest.TestCase):
    def test_revisions_and_restore(self):
        def article(day):
            page = f"<h1>Visiting hours</h1><p>The museum opens {day}.</p>"
            return Web(Site({ARTICLE: Response(page.encode(), "text/html", day)}))

        exercise(self, article("Friday"), article("Saturday"), ARTICLE, {ARTICLE}, "museum")

    def test_static_sections_and_gaps(self):
        raw = ('<h1>A &amp; B</h1><p>Café at noon.</p>\r\n'
               '<h2>Update</h2><p>Closed.</p><img src="photo">'
               '<script>fetch("unselected")</script><style>hidden</style>'
               '<a href="notice">Link</a>').encode()
        site = Site({START: Response(raw, 'text/html; charset="UTF-8"', "weak")})
        items, gaps = collect(Web(site), START, {START, ARTICLE})
        self.assertEqual(site.calls, [(START, {})])
        self.assertCountEqual(gaps, ("non-text", "dynamic-or-embedded", "links-skipped"))
        item, = items
        self.assertEqual((item.origin, item.raw, item.version), (START, raw, "weak"))
        self.assertEqual(item.segments[0][0], "line 1 column 0 A & B")
        self.assertEqual(item.segments[1][0], "line 2 column 0 Update")
        self.assertIn("Café at noon.", item.segments[0][1])
        self.assertNotIn("Closed", item.segments[0][1])
        self.assertIn("Closed", item.segments[1][1])
        self.assertNotIn("fetch", str(item.segments))
        self.assertNotIn("hidden", str(item.segments))

    def test_scope_cycles_and_linked_pdf(self):
        html = (b'<h1>Index</h1><a href="notice#hours">Hours</a><a href="notice">Again</a>'
                b'<a href="//outside.invalid/">Other</a><a href="file:///no">Skip</a>')
        next_page = b'<a href="./">Back</a><a href="./notes.pdf#page=2">Notes</a>'
        raw = b"%PDF-synthetic\x00\xff"
        site = Site({START: Response(html, "text/html"),
                     ARTICLE: Response(next_page, "text/html"),
                     FILE: Response(raw, "application/pdf", "v2")})
        pdf = PDF({}, lambda data: ("", "Notes from Friday."), "fixture/1")
        reader = Web(site, start=START, pdf=pdf.capture)
        items, gaps = collect(reader, None, {START, ARTICLE, FILE})
        self.assertEqual(site.calls, [(START, {}), (ARTICLE, {}), (FILE, {})])
        self.assertCountEqual(gaps, ("links-skipped", "page 1 no extracted text"))
        item = next(i for i in items if i.ref == FILE)
        self.assertEqual((item.raw, item.origin, item.version), (raw, FILE, "v2"))
        self.assertEqual(item.segments, (("page 2", "Notes from Friday."),))
        local = pdf.capture("local", raw, "Local", namespace="local")
        self.assertNotEqual(item.identity, local.identity)
        self.assertEqual(item.raw, local.raw)

    def test_interrupt_deny_retry_and_citation(self):
        page = b'<h1>Index</h1><a href="notice">Bulletin</a>'
        site = Site({START: Response(page, "text/html")})
        reader = Web(site, start=START)
        with TemporaryDirectory() as tmp:
            root = Path(tmp).resolve() / "kb"
            store.initialize(root, "Selected pages")
            with store.connection(root) as db:
                initial = store.metadata(db)

            def submit(**options):
                return ingest(root, reader, None, allowed={START, ARTICLE}, key="press",
                              base=initial["snapshot"], kb_id=initial["id"], **options)

            self.assertEqual(submit(max_pages=1)["status"], "incomplete")
            self.assertEqual(site.calls, [(START, {})])
            for code in ("denied", "retry", "rate_limited"):
                delay = 15 if code == "rate_limited" else None
                site.pages[ARTICLE] = Failure(code, delay)
                failed = submit()
                self.assertEqual((failed["status"], failed["retry_after"]), (code, delay))
                with store.connection(root) as db:
                    self.assertEqual(store.metadata(db)["snapshot"], initial["snapshot"])
                    self.assertEqual(db.execute("SELECT count(*) FROM captures").fetchone()[0], 0)
            original = b"Bulletin\r\nDoors open at noon."
            site.pages[ARTICLE] = Response(original, "text/plain", "edition-1")
            success = submit()
            self.assertEqual(success["status"], "complete")
            self.assertEqual(len(success["receipts"]), 2)
            self.assertTrue(all(r["replayed"] for r in submit()["receipts"]))
            with store.connection(root) as db:
                hit, = store.search(db, "Doors", 12, 0)["hits"]
                cite = hit["citation"]
                self.assertEqual(hit["origin"], ARTICLE)
                self.assertEqual(cite["locator"], "line 1")
                self.assertEqual(cite["version"], "edition-1")
                self.assertTrue(cite["captured"])
                self.assertEqual(store.original(db, cite["revision"]), original)

    def test_invalid_urls_and_unsupported_representations(self):
        site = Site({})
        for url in ("http://example.invalid", START + "#section", "https://name@example.invalid",
                    "https://example.invalid:bad/", "https://a\\b/", "https:///missing"):
            with self.subTest(url=url), self.assertRaises(Failure):
                collect(Web(site), url, {url})
        with self.assertRaises(Failure):
            collect(Web(site, start=START), None, {ARTICLE})
        self.assertEqual(site.calls, [])
        for reply, code in ((Response(b"body", "image/png"), "unsupported"),
                            (Response(b"body", "text/html;charset=latin1"), "unsupported"),
                            (Response(b"\xff", "text/plain"), "invalid"),
                            (Response(b"<script>test()</script>", "text/html"), "incomplete"),
                            (Response(b"%PDF-example", "application/pdf"), "unsupported")):
            with self.subTest(reply=reply), self.assertRaises(Failure) as raised:
                collect(Web(Site({START: reply})), START, {START})
            self.assertEqual(raised.exception.code, code)

    def test_changed_base_cannot_redirect_link(self):
        page = b'<base href="https://other.invalid/"><a href="notice">Link</a>'
        site = Site({START: Response(page, "text/html")})
        _, gaps = collect(Web(site, start=START), None, {START, ARTICLE})
        self.assertEqual(site.calls, [(START, {})])
        self.assertCountEqual(gaps, ("base-links-skipped", "missing:" + ARTICLE))

    def test_inert_nested_markup_neither_indexes_nor_requests(self):
        page = (b"<h1>Visible</h1><template><template>Inner</template>"
                b'<noscript><template>Nested</template></noscript>'
                b'<h2>Inert</h2><a href="notice">Hidden</a></template>'
                b"<p>Outside</p>")
        site = Site({START: Response(page, "text/html"), ARTICLE: Response(b"Extra", "text/plain")})
        items, gaps = collect(Web(site, start=START), None, {START, ARTICLE})
        self.assertEqual(site.calls, [(START, {})])
        self.assertCountEqual(gaps, ("dynamic-or-embedded", "missing:" + ARTICLE))
        item, = items
        self.assertEqual(item.raw, page)
        (locator, text), = item.segments
        self.assertEqual(locator, "line 1 column 0 Visible")
        self.assertEqual(text.split(), ["Visible", "Outside"])
