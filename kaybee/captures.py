"""Persistence and native location checks for immutable connected evidence."""

import json

from .evidence import Invalid, digest, passages
from .validation import revision_label

PREFIX = "capture:"
DDL = """
CREATE TABLE captures (
    revision TEXT PRIMARY KEY REFERENCES sources(revision),
    raw BLOB NOT NULL, metadata TEXT NOT NULL, raw_sha256 TEXT NOT NULL,
    operation TEXT NOT NULL, request_hash TEXT NOT NULL,
    ordinal INTEGER NOT NULL, captured TEXT NOT NULL,
    UNIQUE(operation, ordinal)
);
"""


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def prepare(item, gaps):
    content = bytearray()
    locations = []
    for locator, text in item.segments:
        if locations:
            content.extend(b"\n\n")
        start = len(content)
        content.extend(text.encode())
        locations.append([start, len(content), locator])
    metadata = encode(dict(api=1, ref=item.ref, identity=item.identity, media=item.media,
                           extractor=item.extractor, version=item.version, locations=locations,
                           omissions=item.omissions, batch_omissions=gaps))
    return bytes(content), metadata


def read(db, revision):
    row = db.execute("SELECT * FROM captures WHERE revision=?", (revision,)).fetchone()
    if not row:
        return None
    if (row["revision"] != revision or not isinstance(row["raw"], bytes)
            or digest(row["raw"]) != row["raw_sha256"]):
        raise Invalid(f"Original capture digest mismatch for revision {revision_label(row['revision'])}")
    return row


def batch(db, operation, expected=None):
    """Check the exact rows being returned, including the end of the batch."""
    query = """
        SELECT c.operation, c.ordinal, c.revision, c.request_hash, c.metadata, s.receipt_key
        FROM captures c {access} JOIN sources s USING(revision)
        WHERE c.operation=? ORDER BY c.ordinal
    """
    rows = db.execute(query.format(access=""), (operation,)).fetchall()
    if expected is None:
        expected = list(map(tuple, db.execute(query.format(access="NOT INDEXED"), (operation,))))
    if list(map(tuple, rows)) != expected:
        raise Invalid("Incomplete connected batch lookup")
    return rows


def audit(db, feed):
    # Include the foreign key in the checksum. The digest alone cannot detect
    # an original attached to the wrong searchable representation.
    query = """
        SELECT c.*, s.source_id, s.predecessor, s.receipt_key, s.committed_snapshot
        FROM captures c NOT INDEXED
        JOIN sources s USING(revision) ORDER BY s.sequence
    """
    heads, batches, requests = {}, {}, {}
    for row in db.execute(query):
        op, revision = row["operation"], row["revision"]
        members = batches.setdefault(op, [])
        ordinal = len(members)
        request = row["request_hash"], row["committed_snapshot"]
        if (row["ordinal"] != ordinal or row["receipt_key"] != f"{PREFIX}{op}:{ordinal}" or
                requests.setdefault(op, request) != request):
            raise Invalid("Invalid connected batch")
        members.append((op, ordinal, revision, row["request_hash"], row["metadata"], row["receipt_key"]))
        direct = db.execute("SELECT * FROM captures WHERE revision=?", (revision,)).fetchall()
        if len(direct) != 1 or any(direct[0][k] != row[k] for k in direct[0].keys()):
            raise Invalid("Invalid capture lookup")
        try:
            identity = json.loads(row["metadata"])["identity"]
            if not isinstance(identity, str):
                raise Invalid("Invalid capture identity")
        except (TypeError, KeyError, ValueError, RecursionError) as exc:
            raise Invalid("Invalid capture metadata") from exc
        if (row["predecessor"] != heads.get(identity) or
                not row["receipt_key"].startswith(PREFIX)):
            raise Invalid("Invalid connected lineage")
        heads[identity] = row["revision"]
        if not isinstance(row["raw"], bytes) or digest(row["raw"]) != row["raw_sha256"]:
            raise Invalid(f"Original capture digest mismatch for revision {revision_label(row['revision'])}")
        # The committed token is already bound by the source inventory.
        feed(tuple(row[k] for k in row.keys() if k not in ("raw", "committed_snapshot")))
    for op, members in batches.items():
        batch(db, op, members)
    if db.execute("""
        SELECT 1 FROM sources s LEFT JOIN captures c USING(revision)
        LEFT JOIN captures p ON p.revision=s.predecessor
        WHERE (c.revision IS NULL AND (p.revision IS NOT NULL OR
               substr(s.receipt_key,1,8)='capture:'))
           OR (s.predecessor IS NOT NULL AND c.revision IS NOT NULL AND p.revision IS NULL)
        UNION ALL SELECT 1 FROM captures c LEFT JOIN sources s USING(revision)
        WHERE s.revision IS NULL LIMIT 1
    """).fetchone():
        raise Invalid("Missing or misplaced capture")


def parts(db, revision, data):
    row = read(db, revision)
    yield from windows(data, row["metadata"] if row else None)


def windows(data, metadata):
    """Split an already audited representation without rehashing its original."""
    if metadata is None:
        yield from passages(data)
        return
    for left, right, locator in json.loads(metadata)["locations"]:
        for start, end, heading, body in passages(data[left:right]):
            yield left + start, left + end, heading, body


def annotate(db, citation):
    return annotate_verified(read(db, citation["revision"]), citation)


def annotate_verified(row, citation):
    """Attach native locations from metadata audited in this same transaction."""
    if row and row["raw_sha256"] is not None:
        meta = json.loads(row["metadata"])
        for start, end, locator in meta["locations"]:
            if start <= citation["start"] < citation["end"] <= end:
                citation.update(capture_sha256=row["raw_sha256"], locator=locator,
                                extractor=meta["extractor"], captured=row["captured"],
                                identity=meta["identity"], version=meta["version"],
                                media=meta["media"], omissions=meta["omissions"])
                break
        else:
            raise Invalid("Citation must lie inside one native segment")
    return citation
