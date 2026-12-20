"""Preserve original bytes. All public offsets are half-open byte ranges."""

import json
import os
from pathlib import Path
import re
import stat

from .validation import Invalid, MAX_SPAN, boundary, digest, evidence

WINDOW = 1024
OVERLAP = 96
CONTEXT = 160


# JSON escapes C0. Also escape DEL, C1 and bidirectional display controls.
_DISPLAY = {n: f"\\u{n:04x}" for n in (
    *range(127, 160), 0x061c, 0x200e, 0x200f, *range(0x2028, 0x202f),
    *range(0x2066, 0x2070))}


def display_json(value, *, compact=True):
    return json.dumps(value, ensure_ascii=False, indent=None if compact else 2,
                      separators=(",", ":") if compact else None).translate(_DISPLAY)


def physical(path):
    """Reject traversal and links without looking up or printing their targets."""
    path = Path(path).absolute()
    current = Path(path.anchor)
    for position, component in enumerate(path.parts[1:], 1):
        current /= component
        if (component == ".." or current.is_symlink()
                or getattr(current, "is_junction", lambda: False)()):
            raise Invalid(f"Unsafe path component {position} after the root. "
                          "Use a physical path without links or parent traversal "
                          "inside an approved local directory")
    return path


def private_file(path, mode="xb", **kwargs):
    return open(path, mode, opener=lambda name, flags: os.open(name, flags, 0o600), **kwargs)


def read_file(path: Path, *, limit=None) -> bytes:
    path = physical(path)
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise Invalid("Input must be a regular file, not a link or device")
    if limit is not None and before.st_size > limit:
        raise Invalid(f"Local file exceeds {limit} bytes")

    def open_regular(name, flags):
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

    with open(path, "rb", opener=open_regular) as source:
        if not os.path.samestat(before, os.fstat(source.fileno())):
            raise Invalid("Input changed before reading")
        data = source.read(before.st_size + 1)
        after = os.fstat(source.fileno())
    for info in (before, path.lstat()):
        if (not os.path.samestat(info, after) or info.st_size != len(data)
                or info.st_mtime_ns != after.st_mtime_ns or info.st_ctime_ns != after.st_ctime_ns):
            raise Invalid("Input changed during receipt. Retry with a stable file")
    return data


def passages(data):
    """Prefer paragraphs and Markdown headings. Overlap only long blocks."""
    heading = ""
    start = 0
    breaks = re.finditer(rb"(?m)^[ \t]*\r?\n|^#{1,6}[ \t]|\Z", data)
    for match in breaks:
        end = match.start()
        if end > start and data[start:end].strip():
            while start < end:
                stop = boundary(data, min(start + WINDOW, end), -1)
                yield start, stop, heading, data[start:stop].decode()
                if stop == end:
                    break
                start = boundary(data, stop - OVERLAP, 1)
        if match[0].startswith(b"#"):
            start = end
            heading = data[start:start + 128].split(b"\n", 1)[0].decode(errors="ignore").strip()
        else:
            start = match.end()


def context(data, start, end):
    left = boundary(data, max(0, start - CONTEXT), 1)
    right = boundary(data, min(len(data), end + CONTEXT), -1)
    return {"before": data[left:start].decode(), "after": data[end:right].decode(),
            "omitted_before_bytes": left, "omitted_after_bytes": len(data) - right}


def verify_source(raw, expected):
    if type(raw) is not bytes or digest(raw) != expected:
        raise Invalid("Stored source digest mismatch")


def verify_window(original, body):
    if type(body) is not str or body.encode() != original:
        raise Invalid("Indexed passage differs from the source")


def ingest(db, base, current, existing, identical, append, *, conflict, stale):
    """Resolve replay first, then append atomically inside the writer transaction."""
    if existing is not None:
        if not identical:
            raise Invalid(conflict)
        return existing, True
    if base != current:
        raise Invalid(stale)
    if not db.in_transaction:
        raise Invalid("Expected writer transaction")
    db.execute("SAVEPOINT intake")
    try:
        result = append()
        db.execute("RELEASE intake")
    except BaseException:
        if db.in_transaction:
            try:
                db.execute("ROLLBACK TO intake")
                db.execute("RELEASE intake")
            except Exception:
                db.rollback()
                raise
        raise
    return result, False


def index_windows(db, revision, raw, parts, insert):
    """Bind each ordered projection to the original before writing its postings."""
    for ordinal, (start, end, heading, body) in enumerate(parts):
        if not 0 <= start < end <= len(raw):
            raise Invalid("Invalid window bounds")
        verify_window(raw[start:end], body)
        insert(db, revision, ordinal, start, end, heading, body)


def literal_terms(words, message):
    terms = tuple(dict.fromkeys(words))
    if not 1 <= len(terms) <= 48:
        raise Invalid(message)
    return terms


def search(terms, offset, limit, ranked, reopen, *, expected=None):
    """Fetch one lookahead, check rank when available, verify every emitted span."""
    rows = ranked(terms, offset, limit + 1)
    if len(rows) > limit + 1 or (expected is not None and rows != expected[offset:offset + limit + 1]):
        raise Invalid("Inconsistent indexed page")
    hits = []
    for row in rows[:limit]:
        original, body, hit = reopen(row)
        verify_window(original, body)
        hits.append(hit)
    return hits, offset + limit if len(rows) > limit else None
