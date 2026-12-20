"""Advisory receipt matches and explicit source choices within one snapshot."""

import re
from unicodedata import category

from . import history, integrity
from .validation import Invalid, digest, label


def has_text(text):
    """Keep visible symbols and scripts intact, even without a lexical match."""
    # Hangul fillers and the blank Braille pattern are letters or symbols.
    return any(category(char)[0] in "LNPS" and char not in "\u115f\u1160\u3164\uffa0\u2800"
               for char in text)


def lookup(db, *, origin=None, sha256=None, limit=12, offset=0):
    """Match exact labels or the digest of original bytes, including history."""
    if not db.in_transaction:
        raise Invalid("Lookup requires a pinned transaction")
    if origin is None and sha256 is None:
        raise Invalid("Supply an origin or a SHA-256 digest")
    if origin is not None:
        label(origin, "Origin")
    if sha256 is not None:
        if not isinstance(sha256, str) or not re.fullmatch("[a-fA-F0-9]{64}", sha256):
            raise Invalid("Expected 64 hexadecimal digits for SHA-256")
        sha256 = sha256.lower()
    if (type(limit) is not int or not 1 <= limit <= 12 or type(offset) is not int
            or not 0 <= offset < 2**63 - 1):
        raise Invalid("Use a limit from 1 to 12 and a nonnegative offset")
    integrity.check_records(db, full=True)
    return _matches(db, origin, sha256, limit, offset)


def _matches(db, origin, sha256, limit=12, offset=0):
    withdrawn = history.withdrawn(db)
    heads = history.select(db)
    matches = []
    total = 0
    for row in db.execute("""
        SELECT s.source_id, s.revision, s.sequence, s.receipt_id, s.origin,
               coalesce(c.raw_sha256, s.sha256) AS sha256, c.revision IS NOT NULL AS connected
        FROM sources s LEFT JOIN captures c ON c.revision=s.revision
        WHERE s.origin=? OR coalesce(c.raw_sha256, s.sha256)=?
        ORDER BY s.sequence DESC
    """, (origin, sha256)):
        if offset <= total < offset + limit:
            fields = [field for field, value in (("origin", origin), ("sha256", sha256))
                      if row[field] == value]
            matches.append(dict(row, connected=bool(row["connected"]), matched_by=fields,
                                head=row["revision"] in heads, withdrawn=row["source_id"] in withdrawn))
        total += 1
    remaining = max(0, total - offset - limit)
    return dict(matches=matches, total=total, offset=offset, remaining=remaining,
                next_offset=offset + limit if remaining else None)


def check(db, data, origin, *, source_id=None, predecessor=None, separate=False):
    """Recheck in the writer after replay, snapshot and integrity checks."""
    if not db.in_transaction:
        raise Invalid("Checking candidates requires a pinned transaction")
    if type(separate) is not bool:
        raise Invalid("Expected a separate source choice")
    page = _matches(db, origin, digest(data))
    if source_id is not None or predecessor is not None:
        if separate:
            raise Invalid("Choose either a correction or a separate source")
        if not source_id or not predecessor or not db.execute("""
            SELECT 1 FROM sources s
            WHERE s.source_id=? AND s.revision=?
              AND NOT EXISTS (SELECT 1 FROM captures WHERE revision=s.revision)
              AND NOT EXISTS (SELECT 1 FROM sources WHERE predecessor=s.revision)
        """, (source_id, predecessor)).fetchone():
            raise Invalid("Choose a current local predecessor for the selected source")
    elif page["total"] and not separate:
        raise Invalid("Matching receipt found. Use lookup to review candidates, then supply "
                      "--source-id and --predecessor for a correction or --separate for a new source")
    return page


def duplicates(hits):
    """Cross-reference distinct revisions on the page without changing rank."""
    groups = {}
    for hit in hits:
        cite = hit["citation"]
        original = cite.get("capture_sha256", cite["source_sha256"])
        groups.setdefault(original, {})[cite["revision"]] = None
    for hit in hits:
        cite = hit["citation"]
        group = groups[cite.get("capture_sha256", cite["source_sha256"])]
        if len(group) > 1:
            hit["duplicate_of"] = [rev for rev in group if rev != cite["revision"]]
