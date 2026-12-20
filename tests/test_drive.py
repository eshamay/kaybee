"""Exercise file routing without credentials or network access."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch

from kaybee import store
from kaybee.connectors import Failure, collect
from kaybee.drive import DOC, FILES, SHEET, Drive
from kaybee.google import Docs, Sheets
from kaybee.ingest import ingest
from tests.museum import workspace
from tests.test_connectors import exercise


def entry(file="D", mime=DOC, folder="Box", name="Bulletin", version="1"):
    return dict(id=file, name=name, mimeType=mime, parents=[folder], version=version)


def document(value):
    paragraph = {"elements": [{"textRun": {"content": value}}]}
    tab = {"tabId": "T", "documentTab": {"body": {"content": [{"paragraph": paragraph}]}}}
    return json.dumps(dict(documentId="D", tabs=[tab])).encode()


def folder(get, root="Box"):
    return Drive(get, root, {"D": Docs(get, "D"), "S": Sheets(get, "S", ("Items!A1:A1",))})


class Routing(unittest.TestCase):
    def test_contract_and_move(self):
        def moved(value, parent, name, version):
            def get(url, params):
                if url == FILES:
                    if "pageToken" not in params:
                        return b'{"files":[],"nextPageToken":"more"}'
                    self.assertEqual(params["pageToken"], "more")
                    self.assertIn(f"'{parent}' in parents", params["q"])
                    row = entry(folder=parent, name=name, version=version)
                    return json.dumps(dict(files=[row])).encode()
                return document(value)
            return folder(get, parent)
        old = moved("Hall Sunday", "Box", "Opening", "2")
        new = moved("Hall Monday", "Archive", "Hours", "4")
        exercise(self, old, new, None, {"D"}, "Hall", status="partial")
        item = collect(new, None, {"D"})[0][0]
        self.assertIn("Archive file D version 4 name Hours", item.origin)

    def test_nested_historical_text_only_replays(self):
        value = "\u200b"

        def get(url, params):
            return json.dumps({"files": [entry()]}).encode() if url == FILES else document(value)

        with workspace() as tmp:
            root = Path(tmp).resolve() / "kb"
            store.initialize(root, "Older text")
            with store.connection(root) as db:
                meta = store.metadata(db)

            def submit(key, base):
                return ingest(root, folder(get), None, allowed={"D"}, key=key, base=base, kb_id=meta["id"])

            with patch("kaybee.connectors.has_text", return_value=True), \
                    patch("kaybee.candidates.has_text", return_value=True):
                old = submit("first", meta["snapshot"])
            self.assertEqual(len(old["receipts"]), 1)
            before = store.location(root).read_bytes()
            with self.assertRaises(Failure):
                collect(folder(get), None, {"D"})
            retry = submit("first", meta["snapshot"])
            self.assertEqual(retry["effect"], "replay")
            self.assertEqual(retry["receipts"], [dict(old["receipts"][0], replayed=True)])
            self.assertEqual(submit("next", old["snapshot"])["code"], "no_searchable_text")
            value = "Replacement"
            self.assertEqual(submit("first", old["snapshot"])["status"], "conflict")
            self.assertEqual(store.location(root).read_bytes(), before)

    def test_direct_and_discovered(self):
        def get(url, params):
            if url == FILES:
                return json.dumps({"files": [entry()]}).encode()
            return document("North Hall")

        with workspace() as tmp:
            root = Path(tmp).resolve() / "kb"
            store.initialize(root, "Routing")
            with store.connection(root) as db:
                meta = store.metadata(db)
            direct = ingest(root, Docs(get, "D"), "D", allowed={"D"}, key="direct",
                            base=meta["snapshot"], kb_id=meta["id"])
            routed = ingest(root, folder(get), None, allowed={"D"}, key="folder",
                            base=direct["snapshot"], kb_id=meta["id"])
            a, b = direct["receipts"][0], routed["receipts"][0]
            self.assertEqual(a["source_id"], b["source_id"])
            self.assertEqual(a["revision"], b["predecessor"])
            self.assertNotEqual(a["origin"], b["origin"])

    def test_selected_grid_and_incomplete_listing(self):
        calls = []
        def get(url, params):
            calls.append(url)
            if url == FILES:
                return json.dumps(dict(files=[entry(), entry("S", SHEET), entry("X", "text/other")],
                                       incompleteSearch=True)).encode()
            sheet = dict(properties=dict(sheetId=1, title="Items"),
                         data=[dict(rowData=[dict(values=[dict(formattedValue="Hall")])])])
            return json.dumps(dict(spreadsheetId="S", sheets=[sheet])).encode()

        items, gaps = collect(folder(get), None, {"S", "X"})
        self.assertEqual(len(calls), 2)
        self.assertEqual(items[0].ref, "S")
        self.assertIn("A1", items[0].segments[0][0])
        self.assertIn("incomplete search", gaps)
        self.assertIn("unsupported:X", gaps)
        self.assertIn("missing:X", gaps)

    def test_listing_stops_at_capture_budget(self):
        calls = []
        def get(url, params):
            calls.append(url)
            if url == FILES:
                return json.dumps({"files": [entry(), entry("S", SHEET)]}).encode()
            return document("Hall")
        with patch("kaybee.drive.MAX_BYTES", 16):
            with self.assertRaisesRegex(Failure, "incomplete"):
                collect(folder(get), None, {"D", "S"})
        self.assertEqual(len(calls), 2)

    def test_discovery_never_reads_content(self):
        calls = []
        def get(url, params):
            calls.append(url)
            return json.dumps({"files": [entry()], "incompleteSearch": True}).encode()
        listing, gaps = folder(get).discover()
        self.assertEqual(listing, {"D": ("Bulletin", DOC, "1")})
        self.assertEqual(gaps, ("incomplete search",))
        self.assertEqual(calls, [FILES])

    def test_ambiguous_listing_refused_before_routing(self):
        raw = json.dumps({"files": [entry()]})
        for broken in (raw.replace('"id":', '"id": "other", "id":'),
                       raw.replace('"files":', '"nextPageToken": 1, "files":')):
            calls = []
            def get(url, params):
                calls.append(url)
                return broken.encode()
            with self.assertRaises(Failure):
                collect(folder(get), None, {"D"})
            self.assertEqual(calls, [FILES])

    def test_denied_or_interrupted(self):
        for code in ("expired", "denied", "invalid_cursor", "rate_limited", "retry"):
            def get(url, params):
                if "pageToken" in params:
                    raise Failure(code)
                return b'{"files":[],"nextPageToken":"again"}'

            with self.assertRaises(Failure) as err:
                collect(folder(get), None, {"D"})
            self.assertEqual(err.exception.code, code)

        def wrong_folder(url, params):
            self.assertEqual(url, FILES)
            return json.dumps(dict(files=[entry(folder="Other")])).encode()
        with self.assertRaises(Failure) as err:
            collect(folder(wrong_folder), None, {"D"})
        self.assertEqual(err.exception.code, "denied")
