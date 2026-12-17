"""Persistence and native location checks for immutable connected evidence."""

import json

from .evidence import Invalid, digest, passages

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
    if not isinstance(row["raw"], bytes) or digest(row["raw"]) != row["raw_sha256"]:
        raise Invalid("Original capture digest mismatch")
    return row


def audit(db, feed):
    # Include the foreign key in the checksum. The digest alone cannot detect
    # an original attached to the wrong searchable representation.
    query = """
        SELECT c.*, s.source_id, s.predecessor, s.receipt_key FROM captures c
        JOIN sources s USING(revision) ORDER BY s.sequence
    """
    heads = {}
    for row in db.execute(query):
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
            raise Invalid("Original capture digest mismatch")
        feed(tuple(row[k] for k in row.keys() if k != "raw"))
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
    if row is None:
        yield from passages(data)
        return
    for left, right, locator in json.loads(row["metadata"])["locations"]:
        for start, end, heading, body in passages(data[left:right]):
            yield left + start, left + end, heading, body


def annotate(db, citation):
    row = read(db, citation["revision"])
    if row:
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
