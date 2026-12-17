"""Reconcile all six offline capture paths and reopen the reviews after restore."""

from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from kaybee import actions, claims, history, identity, integrity, recovery, store
from kaybee.evidence import Invalid
from kaybee.google import Docs, Sheets
from kaybee.ingest import ingest
from kaybee.pdf import PDF
from kaybee.slack import Slack
from kaybee.transport import Response
from kaybee.web import Web
from tests import test_drive as drive, test_google as google, test_slack as slack
from tests.museum import ROOT, call
from tests.test_pdf import bulletin
from tests.test_web import ARTICLE, Site


def readers(folder):
    thread = Slack(slack.Host(slack.page(slack.PARENT, slack.FIRST)), "T1", "C1", slack.ROOT)
    reply = thread.ref(slack.REPLY)
    yield thread, reply, {thread.ref(slack.ROOT), reply}, "Friday", "thread 123.000001", slack.FIRST

    raw = google.encoded(google.document("Seeds reserved."))
    yield Docs(Mock(return_value=raw), google.ID), google.ID, google.ALLOW, "Seeds", "tab child", raw
    raw = google.encoded(google.spreadsheet(12))
    sheet = Sheets(Mock(return_value=raw), google.ID, google.RANGES)
    yield sheet, google.ID, google.ALLOW, "SUM", "sheet 0 AA5", raw

    def get(url, params):
        if url == drive.FILES:
            return google.encoded({"files": [drive.entry()], "incompleteSearch": True})
        return drive.document("Bulletin online.")

    yield drive.folder(get), None, {"D"}, "Bulletin", "tab T", drive.document("Bulletin online.")
    path = folder / "hours.pdf"
    path.write_bytes(bulletin(b"Friday"))
    pdf = PDF({"hours": path}, lambda data: ["Hall Friday", "", "Hall map"], "fixture/1")
    yield pdf, "hours", {"hours"}, "map", "page 3", path.read_bytes()
    raw = b"<h1>Exhibit</h1><p>Closed.</p>"
    web = Web(Site({ARTICLE: Response(raw, "text/html")}))
    yield web, ARTICLE, {ARTICLE}, "Closed", "line 1 column 0 Exhibit", raw


class ConnectedReview(unittest.TestCase):
    def test_review_citations_and_native_gaps_survive_restore(self):
        tmp = TemporaryDirectory(dir=ROOT)
        self.addCleanup(tmp.cleanup)
        folder = Path(tmp.name)
        root, saved, restored = (folder / name for name in ("active", "saved", "restored"))
        store.initialize(root, "Native evidence")
        with store.connection(root) as db:
            meta = store.metadata(db)
        base = meta["snapshot"]
        changes = [dict(id="collection", type="subject", scope="archive", name="Collection",
                        aliases=[], description="Sample documents")]
        originals, gaps = {}, {}
        for i, (reader, ref, allowed, query, locator, raw) in enumerate(readers(folder)):
            result = ingest(root, reader, ref, allowed=allowed, key=str(i), base=base, kb_id=meta["id"])
            base = result["snapshot"]
            receipt, = result["receipts"]
            revision = receipt["revision"]
            originals[revision] = raw
            gaps[revision] = result["omissions"]
            with store.connection(root) as db:
                hit, = store.search(db, query, 12, 0, source_id=receipt["source_id"])["hits"]
                cite = hit["citation"]
                self.assertIn(locator, cite["locator"])
                observation = dict(type="observation", id=f"obs{i}", citation=cite)
                review = dict(type="review", scope="archive", id=f"review{i}", citation=cite)
                claim = dict(type="claim", id=f"c{i}", claim=f"mention{i}", scope="archive",
                             subject="collection", predicate="mentions", value=query,
                             text=f"An item mentions {query}.", kind="report", support=[f"obs{i}"])
                for change in (observation, review):
                    for field in ("locator", "capture_sha256", "extractor", "identity"):
                        bad = dict(change, citation={**cite, field: "other"})
                        with self.subTest(locator=locator, field=field), self.assertRaises(Invalid):
                            actions.propose(db, "review", base, [bad])
                changes.extend([observation, review, claim])
        self.assertEqual(len(originals), 6)
        with store.connection(root) as db:
            digest = actions.propose(db, "review", base, changes)["digest"]
            self.assertFalse(actions.records(db))
        with store.connection(root, write=True) as db:
            actions.apply(db, "review", base, changes, digest)
        with store.connection(root) as db:
            manifest = recovery.copy(db, root, saved)
        with store.connection(saved) as db:
            recovery.copy(db, saved, restored, restore_digest=manifest["sha256"])
        with store.connection(restored, write=True) as db:
            rebuilt = integrity.rebuild(db, store.metadata(db)["snapshot"])
            self.assertEqual(rebuilt["inventory"], manifest["inventory"])
        with store.connection(restored) as db:
            records = actions.records(db)
            self.assertEqual(list(records.values()), changes)
            selected = history.select(db)
            projected = claims.project(records, selected)
            self.assertEqual(len(projected), 6)
            self.assertFalse(any(c["stale"] for c in projected.values()))
            rows = identity.coverage(db, records, "archive", selected)
            self.assertEqual([x["revision"] for x in rows], list(originals))
            for i, row in enumerate(rows):
                rev = row["revision"]
                self.assertEqual(store.original(db, rev), originals[rev])
                cite = records[f"obs{i}"]["citation"]
                start, end = cite["start"], cite["end"]
                self.assertEqual(store.passage(db, rev, start, end)["citation"], cite)
                self.assertEqual(row["inspected"], [[start, end]])
                self.assertEqual(row["omissions"], cite["omissions"])
                self.assertEqual(row["batch_omissions"], gaps[rev])
            self.assertIn("incomplete search", rows[3]["batch_omissions"])
            self.assertIn("page 2 no extracted text", rows[4]["omissions"])
            # Native segments exclude the artificial double newline between pages.
            self.assertEqual(rows[4]["uninspected"], [[0, len(b"Hall Friday")]])
            other = identity.coverage(db, records, "elsewhere", selected)
            self.assertTrue(all(not x["inspected"] and x["uninspected"] for x in other))
        coverage = call(restored, "coverage", "--scope", "archive")
        self.assertEqual(coverage["result"]["items"], rows)
        investigation = call(restored, "investigate", "--base", coverage["snapshot"],
                             "--scope", "archive", "--subject", "collection",
                             "--query", "Closed", "--rewrite", "Seeds")
        self.assertEqual(investigation["snapshot"], coverage["snapshot"])
        self.assertEqual(investigation["result"]["references"],
                         {r["id"]: r for r in changes if r["type"] == "observation"})
