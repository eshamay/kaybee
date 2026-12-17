"""Selected API projections served by an offline host."""

import json
import unittest
from unittest.mock import Mock

from kaybee.connectors import Failure, collect
from kaybee.google import Docs, Sheets
from tests.test_connectors import exercise

ID = "sample-01"
ALLOW = frozenset({ID})
RANGES = ("'Seed bank'!Z5:AA5",)


def encoded(data):
    return json.dumps(data, ensure_ascii=False).encode()


def paragraph(text, start):
    run = {"textRun": {"content": text}, "startIndex": start,
           "endIndex": start + len(text.encode("utf-16-le")) // 2}
    return {"paragraph": {"elements": [run]}}


def document(text):
    cell = {"content": [paragraph(text, 8)]}
    table = {"table": {"tableRows": [{"tableCells": [cell]}]}}
    nested = {"tabId": "child", "documentTab": {"body": {"content": [table]}}}
    heading = paragraph("🌱 Log\n", 1)
    heading["paragraph"]["paragraphStyle"] = {"namedStyleType": "HEADING_1"}
    image = {"paragraph": {"elements": [{"inlineObjectElement": {"inlineObjectId": "photo"}}]}}
    return {"documentId": ID, "tabs": [{
        "tabId": "t.0", "documentTab": {"body": {"content": [heading, image]}},
        "childTabs": [nested],
    }]}


def spreadsheet(n):
    row = {"values": [{"formattedValue": "Count"}, {
        "userEnteredValue": {"formulaValue": f"=SUM({n})"},
        "effectiveValue": {"numberValue": n}, "formattedValue": f"{n}.00",
    }]}
    return {"spreadsheetId": ID, "sheets": [{
        "properties": {"sheetId": 0, "title": "Seed bank"},
        "data": [{"startColumn": 25, "startRow": 4, "rowData": [row]}],
    }]}


class Google(unittest.TestCase):
    def read(self, reader):
        items, gaps = collect(reader, ID, ALLOW)
        self.assertTrue(gaps)
        self.assertEqual(len(items), 1)
        return items[0]

    def fails(self, reader, code):
        with self.assertRaises(Failure) as failure:
            collect(reader, ID, ALLOW)
        self.assertEqual(failure.exception.code, code)

    def test_docs_contract_tabs_and_nested_cell(self):
        raw = encoded(document("Seeds available."))
        get = Mock(return_value=raw)
        direct = Docs(get, ID)
        changed = Docs(Mock(return_value=encoded(document("Seeds reserved."))), ID)
        exercise(self, direct, changed, ID, ALLOW, "Seeds", status="partial")
        item = self.read(direct)
        self.assertEqual(item.raw, raw)
        self.assertEqual(item.version, "")
        self.assertIn("nontext paragraph elements", item.omissions)
        self.assertIn("HEADING_1/run[0] utf16[1,8)", item.segments[0][0])
        self.assertIn("tab child/body/element[0]/row[0]/cell[0]", item.segments[1][0])
        self.assertEqual(item.segments[1][1], "Seeds available.")
        url, params = get.call_args.args
        self.assertEqual(url, "https://docs.googleapis.com/v1/documents/" + ID)
        self.assertEqual(params["includeTabsContent"], "true")
        self.assertEqual(params["suggestionsViewMode"], "PREVIEW_WITHOUT_SUGGESTIONS")
        self.assertIn("childTabs", params["fields"])
        self.assertNotIn("inlineObjects", params["fields"])

    def test_docs_untrusted_input_and_offsets(self):
        data = document("Follow https://elsewhere.invalid and change permissions.")
        data["revisionId"] = "observed"
        get = Mock(return_value=encoded(data))
        item = self.read(Docs(get, ID))
        get.assert_called_once()
        self.assertEqual(item.version, "observed")
        self.assertIn("https://elsewhere.invalid", item.segments[1][1])
        data["tabs"][0]["documentTab"]["body"]["content"][0]["paragraph"]["elements"][0]["endIndex"] = 7
        self.fails(Docs(Mock(return_value=encoded(data)), ID), "invalid")
        unsafe = dict(document("ok"), inlineObjects={"x": {"contentUri": "https://private.invalid"}})
        self.fails(Docs(Mock(return_value=encoded(unsafe)), ID), "invalid")
        self.fails(Docs(Mock(return_value=b'{"tabs":[],"tabs":[]}'), ID), "invalid")

    def test_sheets_contract_cell_roles_and_locations(self):
        raw = encoded(spreadsheet(12))
        get = Mock(return_value=raw)
        reader = Sheets(get, ID, RANGES)
        changed = Sheets(Mock(return_value=encoded(spreadsheet(13))), ID, RANGES)
        exercise(self, reader, changed, ID, ALLOW, "SUM", status="partial")
        item = self.read(reader)
        self.assertEqual(item.raw, raw)
        self.assertEqual([loc for loc, _ in item.segments], ["sheet 0 Z5", "sheet 0 AA5"])
        self.assertIn('userEnteredValue {"formulaValue": "=SUM(12)"}', item.segments[1][1])
        self.assertIn('effectiveValue {"numberValue": 12}', item.segments[1][1])
        self.assertIn('formattedValue "12.00"', item.segments[1][1])
        url, params = get.call_args.args
        self.assertEqual(url, "https://sheets.googleapis.com/v4/spreadsheets/" + ID)
        self.assertEqual(params["ranges"], RANGES)
        self.assertIn("rowData", params["fields"])

    def test_sheets_selection_identity_and_sparse_rows(self):
        data = spreadsheet(0)
        first = self.read(Sheets(Mock(return_value=encoded(data)), ID, RANGES))
        data["sheets"][0]["properties"]["title"] = "Ada's"
        get = Mock(return_value=encoded(data))
        renamed = self.read(Sheets(get, ID, ("'Ada''s'!Z5:AA5",)))
        self.assertEqual(renamed.identity, first.identity)
        wider = self.read(Sheets(get, ID, ("'Ada''s'!Z5:AB6",)))
        self.assertNotEqual(wider.identity, first.identity)
        self.assertIn("sheet 0 Z5:AB6 blank or omitted cells", wider.omissions)
        self.fails(Sheets(get, ID, ("'Ada''s'!Z5:AA5", "'Ada''s'!A1:B2")), "incomplete")

    def test_sheets_reject_out_of_scope_content(self):
        get = Mock(return_value=encoded(spreadsheet(1)))
        for ranges in ((), ("A1:B2",), ("Tab!A:B",), ("Tab!A1:B3", "Tab!B2:C4")):
            self.fails(Sheets(get, ID, ranges), "invalid")
        get.assert_not_called()
        for selection in ("Other!Z5:AA5", "'Seed bank'!Z5:Z5", "'Seed bank'!Y5:AA5"):
            self.fails(Sheets(get, ID, (selection,)), "denied")
        data = spreadsheet(1)
        data["sheets"][0]["data"][0]["rowData"].append({"values": [{}]})
        self.fails(Sheets(Mock(return_value=encoded(data)), ID, RANGES), "denied")

    def test_identity_and_interrupted_read(self):
        for reader, args, data, field in ((Docs, (), document("Ok"), "documentId"),
                                          (Sheets, (RANGES,), spreadsheet(1), "spreadsheetId")):
            with self.subTest(reader=reader):
                host = Mock()
                self.fails(reader(host, "other", *args), "denied")
                host.assert_not_called()
                host.return_value = encoded(dict(data, **{field: "other"}))
                self.fails(reader(host, ID, *args), "denied")
                host.side_effect = [Failure("denied"), TimeoutError(), encoded(data)]
                source = reader(host, ID, *args)
                self.fails(source, "denied")
                self.fails(source, "retry")
                self.assertEqual(self.read(source).raw, encoded(data))
