"""Read one granted Drive folder. Only selected file IDs can trigger content reads."""

from dataclasses import replace
import json
import re

from .connectors import (MAX_BYTES, MAX_CURSOR, MAX_PAGES, MAX_REFS, MAX_SEGMENTS,
                         Failure, Page, capture_size, check_safe, collect)
from .google import Docs, Sheets, _unique
from .transport import fetch, media_type, response

FILES = "https://www.googleapis.com/drive/v3/files"
DOC = "application/vnd.google-apps.document"
SHEET = "application/vnd.google-apps.spreadsheet"
PDF = "application/pdf"


def _id(value):
    if type(value) is not str or not re.fullmatch(r"[a-zA-Z0-9_-]{1,200}", value):
        raise Failure("invalid")
    return value


class Drive:
    api = 1
    listing = True

    def __init__(self, get, folder, readers, *, pdf=None):
        self.get = get
        self.folder = _id(folder)
        self.readers = dict(readers)
        self.pdf = pdf

    def _route(self, file, name, mime, version):
        origin = f"Drive folder {self.folder} file {file} version {version} name {name}"
        mime = media_type(mime)
        if mime == PDF and self.pdf:
            reply = response(self.get, FILES + "/" + file, {"alt": "media", "supportsAllDrives": "true"})
            if media_type(reply.media) != PDF:
                raise Failure("invalid")
            result = self.pdf("drive:" + file, reply.body, origin, reply.version)
            if result.raw != reply.body or result.ref != "drive:" + file:
                raise Failure("invalid")
            return result
        reader = self.readers.get(file)
        if mime not in (DOC, SHEET) or not reader:
            return None
        if not isinstance(reader, Docs if mime == DOC else Sheets):
            raise Failure("invalid")
        # The outer collector enforces text admission. Ingest may defer that
        # one check until it has compared the entire selection with a receipt.
        items, gaps = collect(reader, file, {file}, allow_legacy_text=True)
        if len(items) != 1:
            raise Failure("incomplete")
        return replace(items[0], origin=origin, omissions=gaps)

    def _list(self, cursor):
        params = {"q": f"'{self.folder}' in parents and trashed = false",
                  "fields": "nextPageToken,incompleteSearch,files(id,name,mimeType,version,parents)",
                  "pageSize": 100, "supportsAllDrives": "true", "includeItemsFromAllDrives": "true"}
        if cursor is not None:
            params["pageToken"] = cursor
        try:
            listing = json.loads(fetch(self.get, FILES, params).decode(), object_pairs_hook=_unique)
            files = listing["files"]
            more = listing.get("nextPageToken")
            if type(more) is str and len(more) > MAX_CURSOR:
                raise Failure("invalid_cursor", detail="cursor_capacity")
            if more is not None and (type(more) is not str or not more):
                raise Failure("invalid_cursor")
            if type(files) is not list or len(files) > 100:
                raise Failure("invalid")
            gaps = ["incomplete search"] if listing.get("incompleteSearch") else []
            records = {}
            for entry in files:
                file = _id(entry["id"])
                if entry.get("parents") != [self.folder]:
                    raise Failure("denied")
                values = entry["name"], entry["mimeType"], entry.get("version", "unknown")
                for value in values:
                    if type(value) is not str or not value.isprintable() or len(value) > 512:
                        raise Failure("invalid")
                    check_safe(value)
                if file in records and records[file] != values:
                    raise Failure("conflict")
                records[file] = values
            return records, more, gaps
        except (ValueError, TypeError, KeyError, RecursionError):
            raise Failure("invalid") from None

    def discover(self):
        """List direct children under a folder metadata grant. No content reads."""
        result, seen, gaps = {}, set(), set()
        cursor = None
        for _ in range(MAX_PAGES):
            entries, cursor, warnings = self._list(cursor)
            gaps.update(warnings)
            for file, values in entries.items():
                if file in result and result[file] != values:
                    raise Failure("conflict")
                result[file] = values
            if len(result) > MAX_REFS:
                raise Failure("incomplete")
            if cursor is None:
                return result, tuple(sorted(gaps))
            if cursor in seen:
                raise Failure("invalid_cursor")
            seen.add(cursor)
        raise Failure("incomplete")

    def read(self, ref, cursor, allowed):
        if ref is not None:
            raise Failure("unsupported")
        files, more, gaps = self._list(cursor)
        captures = []
        total = segments = 0
        for file, values in files.items():
            if file not in allowed:
                continue
            item = self._route(file, *values)
            if item is None:
                gaps.append("unsupported:" + file)
                continue
            total += capture_size(item)
            segments += len(item.segments)
            if total > MAX_BYTES or segments > MAX_SEGMENTS:
                raise Failure("incomplete")
            captures.append(replace(item, ref=file))
        return Page(tuple(captures), more, tuple(gaps))
