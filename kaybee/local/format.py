"""Canonical K1 values, admission rules and byte projections."""

from datetime import datetime
import re
import unicodedata

from ..evidence import display_json, passages
from ..validation import Invalid, digest, label

VERSION = "K1/1"
UNICODE = "16.0.0"
SOURCE = 16 * 1024
TOTAL = 1024 * 1024
FIELDS = ("route", "operation", "source", "predecessor", "origin", "raw", "representation",
          "reader", "mapping", "scope", "tier", "acquired", "effective_from", "effective_until",
          "derivations", "gaps", "limitations", "policy", "separate")
VARIABLE = {"operation", "predecessor", "acquired", "separate"}


def require(condition, message="Inconsistent local evidence"):
    if not condition:
        raise Invalid(message)


def encode(value):
    if value is None:
        return b"n"
    if type(value) is int:
        return b"i" + value.to_bytes(8)
    if type(value) is tuple:
        return b"t" + len(value).to_bytes(4) + b"".join(map(encode, value))
    if type(value) is str:
        data = value.encode()
        return b"s" + len(data).to_bytes(4) + data
    require(type(value) is bytes)
    return b"b" + len(value).to_bytes(4) + value


def hashed(tag, *fields):
    return digest(encode(("K1", tag, *fields)))


def display(value):
    """Escape markup syntax while retaining reversible JSON strings."""
    return display_json(value).translate({ord(c): f"\\u{ord(c):04x}" for c in "<>&[]()\x60*#_!~|:"})


def tokens(text):
    """Tokenize before folding so offsets survive expansion and composition."""
    offset = 0
    start = None
    for i, char in enumerate(text + " "):
        group = unicodedata.category(char)[0]
        if group in "LN" or (group == "M" and start is not None):
            if start is None:
                start, first = offset, i
        elif start is not None:
            yield unicodedata.normalize("NFC", text[first:i].casefold()), start, offset
            start = None
        offset += len(char.encode())


def project(raw):
    # Preserve the splitter's byte boundaries, but never use its abbreviated
    # heading as evidence. The end of a long title may qualify the whole block.
    headings = iter(re.finditer(rb"(?m)^#{1,6}[ \t][^\n]*", raw))
    pending = next(headings, None)
    heading = ""
    windows = []
    for i, (start, end, _, body) in enumerate(passages(raw)):
        while pending and pending.start() <= start:
            heading = pending[0].decode().removesuffix("\r")
            pending = next(headings, None)
        windows.append((i, start, end, heading, body))
    positions = tuple((i, *row) for i, row in enumerate(tokens(raw.decode())))
    require(windows and positions, "Expected searchable text")
    return tuple(windows), positions


def name(value):
    require(type(value) is str and "\0" not in value, "Invalid label")
    return label(value, "Label")


def timestamp(value):
    require(type(value) is str and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", value),
            "Expected UTC seconds")
    try:
        datetime.fromisoformat(value)
    except ValueError as exc:
        raise Invalid("Invalid UTC timestamp") from exc


def fingerprint(value):
    require(type(value) is str and re.fullmatch("[0-9a-f]{64}", value), "Invalid digest")


def admit(selected, base, key, pairs):
    """Freeze the complete supplied request before any transaction or consent."""
    name(key)
    fingerprint(base)
    require(type(pairs) is tuple and len(pairs) == len(FIELDS), "Expected all fields once")
    fields = {}
    for item in pairs:
        require(type(item) is tuple and len(item) == 2 and type(item[0]) is str
                and item[0] in FIELDS and item[0] not in fields, "Unknown or duplicate field")
        fields[item[0]] = item[1]
    raw = fields["raw"]
    require(type(raw) is bytes and 0 < len(raw) <= SOURCE and b"\0" not in raw, "Invalid original")
    try:
        text = raw.decode()
    except UnicodeDecodeError as exc:
        raise Invalid("Expected UTF-8 text") from exc
    require(next(tokens(text), None) is not None, "Expected searchable text")
    for field in ("source", "origin", "scope", "operation", "representation"):
        name(fields[field])
    for field, value in (("route", "local"), ("reader", VERSION), ("mapping", "identity"),
                         ("tier", "supplied"), ("policy", "1")):
        require(type(fields[field]) is str and fields[field] == value, "Unsupported request")
    require(fields["representation"] in ("text", "markdown"))
    require(fields["operation"] in ("add", "observe", "correct"))
    require(type(fields["separate"]) is int and fields["separate"] in (0, 1))
    if fields["predecessor"] is not None:
        fingerprint(fields["predecessor"])
    timestamp(fields["acquired"])
    start, end = fields["effective_from"], fields["effective_until"]
    for value in (start, end):
        if value is not None:
            timestamp(value)
    require(start is None or end is None or start < end, "Invalid interval")
    for field in ("gaps", "limitations"):
        require(type(fields[field]) is tuple and len(fields[field]) <= 8192)
        for value in fields[field]:
            name(value)
    edges = fields["derivations"]
    require(type(edges) is tuple and len(edges) <= 16)
    for edge in edges:
        require(type(edge) is tuple and len(edge) == 2 and type(edge[0]) is str
                and edge[0] in ("copy", "derived"))
        fingerprint(edge[1])
    require(len(set(edges)) == len(edges), "Duplicate edge")

    values = tuple(fields[f] for f in FIELDS)
    prefix = (selected.kb, selected.instance, base, key, *values[:5])
    middle = (len(raw), fields["representation"], VERSION)
    suffix = values[8:]
    metadata = ("K1", "request", *prefix, b"", *middle, "", *suffix)
    require(len(encode(metadata)) <= 8192, "Metadata limit")
    return fields, hashed("request", *prefix, raw, *middle, text, *suffix)


def same_evidence(left, right):
    return all(left[f] == right[f] for f in FIELDS if f not in VARIABLE)
