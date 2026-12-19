"""Pure field, digest and UTF-8 byte range checks."""

import hashlib
import re

MAX_SPAN = 4096


class Invalid(ValueError):
    """An invalid request or an unverifiable piece of evidence."""


def label(value, name):
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > 512:
        raise Invalid(f"{name} must contain text and fit within 512 UTF-8 bytes")
    return value


def revision_label(value):
    """Do not reflect arbitrary damaged fields into diagnostics."""
    return value if isinstance(value, str) and re.fullmatch("[0-9a-f]{32}", value) else "unknown"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def boundary(data, pos, step):
    """Move an offset off UTF-8 continuation bytes."""
    while 0 < pos < len(data) and data[pos] & 0xC0 == 0x80:
        pos += step
    return pos


def evidence(revision, data, start, end, source_hash):
    if (type(start) is not int or type(end) is not int
            or not 0 <= start < end <= len(data) or end - start > MAX_SPAN):
        raise Invalid(f"Expected a nonempty byte range of at most {MAX_SPAN} bytes within the source")
    if boundary(data, start, -1) != start or boundary(data, end, -1) != end:
        raise Invalid("A byte offset splits a UTF-8 character")
    part = data[start:end]
    return {
        "revision": revision, "start": start, "end": end,
        "source_sha256": source_hash, "sha256": digest(part), "text": part.decode(),
    }
