"""Read selected Google document bodies and spreadsheet cells through a host."""

from dataclasses import dataclass
import json
import re
from typing import Callable

from .connectors import Capture, Failure, Page, capture_size, check_safe
from .transport import fetch


def _unique(pairs):
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise Failure("invalid")
    return obj


def _integer(n):
    if type(n) is not int or n < 0:
        raise Failure("invalid")
    return n


def _projected(obj, *fields):
    if type(obj) is not dict or obj.keys() - set(fields):
        raise Failure("denied")


@dataclass(frozen=True)
class _File:
    get: Callable
    file_id: str
    api = 1
    listing = False

    def read(self, ref, cursor, allowed):
        if (ref != self.file_id or ref not in allowed or
                not re.fullmatch(r"[A-Za-z0-9_-]+", ref)):
            raise Failure("denied")
        if cursor is not None:
            raise Failure("invalid_cursor")
        try:
            url, params = self.request()
            raw = fetch(self.get, url, params)
            data = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
            # Recheck decoded strings, including escaped names of credential fields.
            check_safe(json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")))
            item = self.extract(data, raw)
            # The collector or writer checks visibility after a possible replay.
            capture_size(item)
            return Page((item,))
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
            raise Failure("invalid") from None


def _body(content, path, parts, gaps):
    for index, entry in enumerate(content):
        here = f"{path}/element[{index}]"
        if "table" in entry:
            for row, record in enumerate(entry["table"]["tableRows"]):
                for col, cell in enumerate(record["tableCells"]):
                    _body(cell["content"], f"{here}/row[{row}]/cell[{col}]", parts, gaps)
        elif "paragraph" in entry:
            paragraph = entry["paragraph"]
            style = paragraph.get("paragraphStyle", {}).get("namedStyleType", "paragraph")
            for n, run in enumerate(paragraph["elements"]):
                if "textRun" not in run:
                    gaps.add("nontext paragraph elements")
                    continue
                text = run["textRun"]["content"]
                if not text.strip():
                    continue
                locator = f"{here}/{style}/run[{n}]"
                if "endIndex" in run:
                    start = _integer(run.get("startIndex", 0))
                    end = _integer(run["endIndex"])
                    if end - start != len(text.encode("utf-16-le")) // 2:
                        raise Failure("invalid")
                    locator += f" utf16[{start},{end})"
                parts.append((locator, text))
        else:
            gaps.add("nonparagraph body elements")


class Docs(_File):
    def request(self):
        # Request body text and structure without the inline image download map.
        tab = "tabId,title,documentTab(body(content))"
        fields = f"{tab},childTabs({tab},childTabs({tab},childTabs(tabId)))"
        return f"https://docs.googleapis.com/v1/documents/{self.file_id}", {
            "includeTabsContent": "true",
            "suggestionsViewMode": "PREVIEW_WITHOUT_SUGGESTIONS",
            "fields": f"documentId,revisionId,suggestionsViewMode,tabs({fields})",
        }

    def extract(self, data, raw):
        _projected(data, "documentId", "revisionId", "suggestionsViewMode", "tabs")
        if data["documentId"] != self.file_id:
            raise Failure("denied")
        if data.get("suggestionsViewMode", "PREVIEW_WITHOUT_SUGGESTIONS") != "PREVIEW_WITHOUT_SUGGESTIONS":
            raise Failure("unsupported")
        parts, seen = [], set()
        gaps = {"tab body text only", "suggestions excluded"}

        def visit(tabs):
            for tab in tabs:
                _projected(tab, "tabId", "title", "documentTab", "childTabs")
                tid = tab["tabId"]
                if not isinstance(tid, str) or not tid or tid in seen:
                    raise Failure("invalid")
                seen.add(tid)
                if "documentTab" in tab:
                    _projected(tab["documentTab"], "body")
                    _body(tab["documentTab"]["body"]["content"], f"tab {tid}/body", parts, gaps)
                else:
                    gaps.add("tab content unavailable")
                visit(tab.get("childTabs", []))

        visit(data["tabs"])
        if not parts:
            raise Failure("incomplete")
        return Capture(self.file_id, f"google:docs:{self.file_id}", f"Google Docs {self.file_id}",
                       "application/json", raw, "docs/1", tuple(parts),
                       data.get("revisionId", ""), tuple(sorted(gaps)))


_RECT = re.compile(r"('(?:[^']|'')+'|[A-Za-z0-9_]+)!([A-Z]{1,3})([1-9]\d{0,7}):"
                   r"([A-Z]{1,3})([1-9]\d{0,7})", re.ASCII)


def _column(name):
    n = 0
    for letter in name:
        n = n * 26 + ord(letter) - 64
    return n - 1


def _letters(index):
    name = ""
    while index >= 0:
        index, digit = divmod(index, 26)
        name = chr(65 + digit) + name
        index -= 1
    return name


def _rectangles(ranges):
    if type(ranges) is not tuple or not 1 <= len(ranges) <= 100:
        raise Failure("invalid")
    boxes = {}
    for selection in ranges:
        check_safe(selection)
        match = _RECT.fullmatch(selection)
        if not match or not selection.isprintable() or len(selection) > 256:
            raise Failure("invalid")
        title, left, top, right, bottom = match.groups()
        if title.startswith("'"):
            title = title[1:-1].replace("''", "'")
        x, y, xx, yy = _column(left), int(top) - 1, _column(right), int(bottom) - 1
        if x > xx or y > yy:
            raise Failure("invalid")
        for (name, i, j), (ii, jj) in boxes.items():
            if name == title and x <= ii and i <= xx and y <= jj and j <= yy:
                raise Failure("invalid")
        boxes[title, x, y] = (xx, yy)
    return boxes


def _cell(cell):
    _projected(cell, "userEnteredValue", "effectiveValue", "formattedValue")
    values = []
    for field in ("userEnteredValue", "effectiveValue", "formattedValue"):
        if field in cell:
            value = json.dumps(cell[field], ensure_ascii=False, sort_keys=True)
            values.append(f"{field} {value}")
    return "\n".join(values)


@dataclass(frozen=True)
class Sheets(_File):
    ranges: tuple[str, ...]

    def request(self):
        _rectangles(self.ranges)
        return f"https://sheets.googleapis.com/v4/spreadsheets/{self.file_id}", {
            "ranges": self.ranges,
            "fields": "spreadsheetId,properties(locale,timeZone),sheets(properties(sheetId,title),"
                      "data(startRow,startColumn,rowData(values(userEnteredValue,effectiveValue,formattedValue))))",
        }

    def extract(self, data, raw):
        _projected(data, "spreadsheetId", "properties", "sheets")
        _projected(data.get("properties", {}), "locale", "timeZone")
        if data["spreadsheetId"] != self.file_id:
            raise Failure("denied")
        boxes = _rectangles(self.ranges)
        names = {name for name, _, _ in boxes}
        ids, parts = {}, []
        gaps = {"selected cell values only"}
        for sheet in data["sheets"]:
            _projected(sheet, "properties", "data")
            props = sheet["properties"]
            _projected(props, "sheetId", "title")
            name, sid = props["title"], _integer(props["sheetId"])
            if name not in names or name in ids or sid in ids.values():
                raise Failure("denied")
            ids[name] = sid
            for grid in sheet.get("data", []):
                _projected(grid, "startColumn", "startRow", "rowData")
                x, y = _integer(grid.get("startColumn", 0)), _integer(grid.get("startRow", 0))
                if (name, x, y) not in boxes:
                    raise Failure("denied")
                xx, yy = boxes.pop((name, x, y))
                count = 0
                for row, record in enumerate(grid.get("rowData", []), y):
                    _projected(record, "values")
                    if row > yy:
                        raise Failure("denied")
                    for col, cell in enumerate(record.get("values", []), x):
                        if col > xx:
                            raise Failure("denied")
                        text = _cell(cell)
                        if text:
                            parts.append((f"sheet {sid} {_letters(col)}{row + 1}", text))
                            count += 1
                if count < (xx - x + 1) * (yy - y + 1):
                    gaps.add(f"sheet {sid} {_letters(x)}{y+1}:{_letters(xx)}{yy+1} blank or omitted cells")
        if boxes or not parts:
            raise Failure("incomplete")
        # A renamed tab has the same numeric ID. Keep disjoint selections distinct.
        selection = sorted((ids[name], x, y, xx, yy)
                           for (name, x, y), (xx, yy) in _rectangles(self.ranges).items())
        identity = f"google:sheets:{self.file_id}:" + json.dumps(selection, separators=(",", ":"))
        return Capture(self.file_id, identity, f"Google Sheets {self.file_id}", "application/json",
                       raw, "sheets/1", tuple(parts), omissions=tuple(sorted(gaps)))
