"""Preserve original bytes. All public offsets are half-open byte ranges."""

import hashlib
import os
from pathlib import Path
import re
import stat

WINDOW = 1024
OVERLAP = 96
MAX_SPAN = 4096
CONTEXT = 160


class Invalid(ValueError):
    """An invalid request or an unverifiable piece of evidence."""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read_file(path: Path) -> bytes:
    if path.absolute() != path.resolve():
        raise Invalid("Use an explicit input path without links or parent traversal")
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise Invalid("Input must be a regular file, not a link or device")
    def open_regular(name, flags):
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

    with open(path, "rb", opener=open_regular) as source:
        if not os.path.samestat(before, os.fstat(source.fileno())):
            raise Invalid("Input changed before reading")
        data = source.read()
        after = os.fstat(source.fileno())
    for info in (before, path.lstat()):
        if (not os.path.samestat(info, after) or info.st_size != len(data)
                or info.st_mtime_ns != after.st_mtime_ns or info.st_ctime_ns != after.st_ctime_ns):
            raise Invalid("Input changed during receipt. Retry with a stable file")
    return data


def boundary(data, pos, step):
    """Move an offset off UTF-8 continuation bytes."""
    while 0 < pos < len(data) and data[pos] & 0xC0 == 0x80:
        pos += step
    return pos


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


def context(data, start, end):
    left = boundary(data, max(0, start - CONTEXT), 1)
    right = boundary(data, min(len(data), end + CONTEXT), -1)
    return {"before": data[left:start].decode(), "after": data[end:right].decode(),
            "omitted_before_bytes": left, "omitted_after_bytes": len(data) - right}
