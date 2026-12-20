"""Bind ordered action requests and check recorded dependencies."""

import json

from . import captures, validation
from .validation import Invalid, digest as sha256

PROTECTED = {"pick", "decision", "close", "withdraw"}


def change_bytes(changes, *, request=None):
    try:
        return captures.encode(changes if request is None else request).encode()
    except UnicodeEncodeError as exc:
        # JSON escapes can introduce unpaired surrogates after decoding. Only
        # locate the failing field on error, and never echo an arbitrary key.
        if isinstance(changes, list):
            for position, item in enumerate(changes, 1):
                fields = item.items() if isinstance(item, dict) else [(None, item)]
                for field, content in fields:
                    try:
                        captures.encode([field, content]).encode()
                    except UnicodeEncodeError:
                        label = field if field in ("id", "type", "text") else "field"
                        raise Invalid(f"Change {position} {label} must be valid UTF-8") from exc
        raise Invalid("Change request must be valid UTF-8") from exc


def request_digest(db, key, base, changes):
    validation.label(key, "Action key")
    validation.label(base, "Snapshot")
    if not isinstance(changes, list) or not 1 <= len(changes) <= 256:
        raise Invalid("Supply an ordered list of 1 to 256 changes")
    route = None
    for position, item in enumerate(changes, 1):
        if not isinstance(item, dict):
            raise Invalid(f"Change {position} must be an object")
        for field, label in (("type", "type"), ("id", "Record ID")):
            try:
                validation.label(item.get(field), f"Change {position} {label}")
            except UnicodeEncodeError as exc:
                raise Invalid(f"Change {position} {label} must be valid UTF-8") from exc
        kind = item["type"]
        current = "owner" if kind in PROTECTED else "draft"
        if route and current != route:
            raise Invalid(f"Change {position} has a different route. Submit owner actions separately")
        route = current
    request = dict(kb_id=db.execute("SELECT id FROM kb").fetchone()[0], base=base, key=key,
                   changes=changes, route=route)
    raw = change_bytes(changes, request=request)
    if len(raw) > 1024 * 1024:
        raise Invalid("Change request exceeds 1 MiB")
    return dict(request, digest=sha256(raw))


def links(item):
    for role in ("support", "counter", "context"):
        for ref in item.get(role, []):
            yield item["id"], role, ref
    if "citation" in item:
        yield item["id"], "source", item["citation"]["revision"]
    if "derived_from" in item:
        yield item["id"], "derived_from", item["derived_from"]


def reverse(db, ref):
    return [tuple(row) for row in db.execute("""
        SELECT dependent, role FROM dependencies INDEXED BY reverse_dependencies
        WHERE ref=? ORDER BY dependent, role
    """, (ref,))]


def audit(db, feed, count):
    expected = set()
    watermark = 0
    for seq, row in enumerate(db.execute("SELECT * FROM actions NOT INDEXED ORDER BY sequence"), 1):
        if db.execute("SELECT * FROM actions WHERE key=?", (row["key"],)).fetchall() != [row]:
            raise Invalid("Durable inventory mismatch in action lookup")
        feed(row)
        try:
            changes = json.loads(row["payload"])
            request = request_digest(db, row["key"], row["base"], changes)
            if (row["sequence"] != seq or not watermark <= row["watermark"] <= count or
                    request["digest"] != row["digest"] or request["route"] != row["route"]):
                raise Invalid("Invalid action history")
            watermark = row["watermark"]
            for item in changes:
                expected.update(links(item))
        except (TypeError, KeyError, ValueError, RecursionError) as exc:
            raise Invalid("Damaged action history") from exc
    dependents = {}
    for dependent, role, ref in expected:
        dependents.setdefault(ref, []).append((dependent, role))
    for ref, pairs in dependents.items():
        if reverse(db, ref) != sorted(pairs):
            raise Invalid("Incomplete or unexpected reverse dependency")
    for edge in db.execute("SELECT * FROM dependencies NOT INDEXED ORDER BY dependent, role, ref"):
        feed(edge)
        if tuple(edge) not in expected:
            raise Invalid("Unexpected dependency")
        expected.remove(tuple(edge))
    if expected:
        raise Invalid("Missing dependency")
