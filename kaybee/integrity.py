"""Independent checks for durable records and disposable search data."""

from hashlib import sha256
from itertools import groupby, zip_longest
import json
import sqlite3
import sys
from contextlib import closing

from . import captures, journal, evidence as engine
from .evidence import Invalid, digest, passages
from .validation import revision_label

_JSON = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"))
INDEX_FORMAT = 1
INDEX_DDL = (
    """CREATE TABLE passages (
        id INTEGER PRIMARY KEY, revision TEXT NOT NULL REFERENCES sources(revision),
        start INTEGER NOT NULL, end INTEGER NOT NULL, heading TEXT NOT NULL,
        UNIQUE(revision, start)
    )""",
    "CREATE VIRTUAL TABLE search_index USING fts5(body)",
    """CREATE TABLE index_state (
        format INTEGER NOT NULL, generation TEXT NOT NULL,
        passages INTEGER NOT NULL, fingerprint TEXT NOT NULL
    )""",
)
FIELDS = ("sequence", "source_id", "revision", "predecessor", "receipt_id", "receipt_key",
          "origin", "received", "effective_from", "effective_until", "derived_from",
          "committed_snapshot", "sha256")


def check_runtime():
    if sys.version_info < (3, 11):
        raise Invalid("Kaybee requires Python 3.11 or newer")


def probe():
    check_runtime()
    with closing(sqlite3.connect(":memory:")) as db:
        try:
            db.execute("CREATE VIRTUAL TABLE probe USING fts5(body)")
            db.execute("CREATE VIRTUAL TABLE terms USING fts5vocab(probe, instance)")
        except sqlite3.Error as exc:
            raise Invalid("SQLite FTS5 is required. Use a Python build with FTS5") from exc
        db.execute("BEGIN")
        value = b"\x00\xc3\xa9\r\n"
        db.execute("INSERT INTO probe VALUES (?)", (value,))
        if db.execute("SELECT body FROM probe").fetchone()[0] != value:
            raise Invalid("SQLite did not preserve the probe bytes")
        db.rollback()
        if db.execute("SELECT count(*) FROM probe").fetchone()[0]:
            raise Invalid("SQLite rollback failed")


def metadata(db):
    return db.execute("SELECT * FROM kb").fetchone()


def check_base(db, base):
    if base != metadata(db)["snapshot"]:
        raise Invalid("Snapshot changed. Read status and check the evidence again")


def source(db, revision):
    if not isinstance(revision, str):
        raise Invalid("Expected a source revision ID")
    row = db.execute("SELECT * FROM sources WHERE revision=?", (revision,)).fetchone()
    if not row or row["revision"] != revision:
        raise Invalid("Unknown source revision")
    if not isinstance(row["content"], bytes) or digest(row["content"]) != row["sha256"]:
        raise Invalid(f"Stored source digest mismatch for revision {revision_label(row['revision'])}")
    return row


def seal(db, *, health=None):
    checksum = inventory(db, full=True)
    token = metadata(db)["snapshot"]
    db.execute("UPDATE kb SET state_digest=?", (state_digest(token, checksum),))
    seal_index(db, health=health)


def feed(hasher, record):
    # JSON escapes embedded newlines, so each row has an unambiguous boundary.
    try:
        encoded = _JSON.encode(tuple(record)).encode()
    except TypeError as exc:
        raise Invalid("Invalid stored field type") from exc
    hasher.update(encoded)
    hasher.update(b"\n")


def inventory(db, *, full):
    # The active token changes on restore. The receipt inventory must not.
    meta = db.execute("SELECT id, purpose FROM kb").fetchone()
    hasher = sha256()
    feed(hasher, meta)
    columns = ", ".join(FIELDS) + (", content" if full else "")
    sources = {}
    for row in db.execute(f"SELECT {columns} FROM sources NOT INDEXED ORDER BY sequence"):
        # Compare the complete row at each unique address with the table walk.
        # Keep the metadata-only check independent of byte verification.
        for field in ("receipt_key", "revision", "receipt_id"):
            found = db.execute(f"SELECT {columns} FROM sources WHERE {field}=?", (row[field],)).fetchall()
            if found != [row]:
                raise Invalid("Durable inventory mismatch in source lookup")
        if full:
            try:
                engine.verify_source(row["content"], row["sha256"])
            except Invalid as exc:
                raise Invalid(f"Stored source digest mismatch for revision {revision_label(row['revision'])}") from exc
        parent = row["predecessor"]
        if row["sequence"] != len(sources) + 1 or (
                parent is not None and sources.get(parent) != row["source_id"]) or (
                row["derived_from"] is not None and row["derived_from"] not in sources):
            raise Invalid("Invalid revision history")
        sources[row["revision"]] = row["source_id"]
        feed(hasher, (row[field] for field in FIELDS))
    captures.audit(db, lambda record: feed(hasher, record))
    journal.audit(db, lambda record: feed(hasher, record), len(sources))
    return hasher.hexdigest()


def state_digest(snapshot, checksum):
    return digest(f"{snapshot}:{checksum}".encode())


def check_records(db, *, full=False):
    if not db.in_transaction:
        raise Invalid("Record checks require a pinned transaction")
    snapshot, expected = db.execute("SELECT snapshot, state_digest FROM kb").fetchone()
    checksum = inventory(db, full=full)
    if state_digest(snapshot, checksum) != expected:
        raise Invalid("Durable inventory mismatch. Preserve this KB and inspect a backup")
    return checksum


def create_index(db):
    # executescript would implicitly commit a rebuild in progress.
    for statement in INDEX_DDL:
        db.execute(statement)


def _index_body(db, revision, ordinal, start, end, heading, body):
    row = db.execute(
        "INSERT INTO passages(revision,start,end,heading) VALUES (?, ?, ?, ?)",
        (revision, start, end, heading))
    db.execute("INSERT INTO search_index(rowid,body) VALUES (?, ?)", (row.lastrowid, body))


def index_source(db, revision, data, parts):
    engine.index_windows(db, revision, data, parts, _index_body)


_POSTINGS = "SELECT term, doc, col, offset FROM temp.tokens ORDER BY term, doc, col, offset"


def _posting_digest(db, prefix):
    """Stream identical compact lines. Never reuse a digest across snapshots."""
    # SQLite orders the typed columns before encoding. Keep the legacy encoder
    # for optional JSON support and atypical rows (including invalid BLOBs).
    result = prefix.copy()
    try:
        cursor = db.cursor()
        cursor.row_factory = None
        cursor.execute("""
            SELECT CASE WHEN typeof(term)='text' AND typeof(doc)='integer'
                             AND col='body' AND typeof(offset)='integer'
                        THEN json_array(term,doc,col,offset) END
            FROM (""" + _POSTINGS + ")")
        while batch := cursor.fetchmany(1024):
            if any(line is None for line, in batch):
                break
            result.update("\n".join(line for line, in batch).encode())
            result.update(b"\n")
        else:
            return result.hexdigest()
    except sqlite3.OperationalError as exc:
        if "no such function: json_array" not in str(exc):
            raise
    for row in db.execute(_POSTINGS):
        feed(prefix, row)
    return prefix.hexdigest()


def fingerprint(db):
    # Inspect actual postings, including token positions. FTS content alone
    # can still look complete when a posting is missing.
    db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS temp.tokens "
               "USING fts5vocab(main, search_index, instance)")
    hasher = sha256()
    count = 0
    for row in db.execute("""
        SELECT p.id, p.revision, p.start, p.end, p.heading, f.body
        FROM passages p JOIN search_index f ON p.id=f.rowid ORDER BY p.id
    """):
        feed(hasher, row)
        count += 1
    for table in ("passages", "search_index"):
        if db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] != count:
            raise Invalid("Index row count mismatch")
    return count, _posting_digest(db, hasher)


def _check_seeks(db):
    # An ordered walk can cross a leaf whose routing key is broken. Seek
    # each term independently and also exercise the MATCH path used by reads.
    for term, positions in groupby(db.execute(_POSTINGS), key=lambda row: row[0]):
        direct = db.execute("""
            SELECT term, doc, col, offset FROM temp.tokens
            WHERE term=? ORDER BY doc, col, offset
        """, (term,))
        literal = '"' + term.replace('"', '""') + '"'
        hits = db.execute("SELECT rowid FROM search_index WHERE search_index MATCH ? ORDER BY rowid",
                          (literal,))
        previous = None
        for expected, actual in zip_longest(positions, direct):
            if expected != actual:
                raise Invalid("Inconsistent index positions")
            doc = expected[1]
            if doc != previous:
                if next(hits, (None,))[0] != doc:
                    raise Invalid("Inconsistent index lookup")
                previous = doc
        if next(hits, None) is not None:
            raise Invalid("Unexpected index match")


def _verified_windows(db):
    actual = db.execute("""
        SELECT p.id, p.revision, p.start, p.end, p.heading, f.body FROM passages p
        JOIN search_index f ON p.id=f.rowid ORDER BY p.id
    """)
    for revision, data, metadata in db.execute("""
        SELECT s.revision, s.content, c.metadata FROM sources s NOT INDEXED
        LEFT JOIN captures c USING(revision) ORDER BY s.sequence
    """):
        for part in captures.windows(data, metadata):
            row = next(actual, None)
            if row is None or tuple(row)[1:] != (revision, *part):
                raise Invalid("Indexed passage differs from the source")
            yield row[0], revision, *part
    if next(actual, None) is not None:
        raise Invalid("Unexpected indexed passage")


def _reference(db, reference, checksum, selected=()):
    """Derive the expected posting digest without using the live postings."""
    reference.execute("CREATE VIRTUAL TABLE expected USING fts5(body)")
    reference.execute("CREATE VIRTUAL TABLE temp.tokens USING fts5vocab(main, expected, instance)")
    eligible = set()
    prefix = sha256()
    for row in _verified_windows(db):
        feed(prefix, row)
        doc, revision, *_, body = row
        reference.execute("INSERT INTO expected(rowid,body) VALUES (?,?)", (doc, body))
        if revision in selected:
            eligible.add(doc)
    if _posting_digest(reference, prefix) != checksum:
        raise Invalid("Search index postings differ from originals")
    return eligible


def expected_matches(db, expression, selected):
    """Reconstruct the ranking from audited originals in this transaction.

    Include excluded documents in corpus statistics. Apply selection after
    ranking so the reference never uses the live join, filter or page bounds.
    """
    with closing(sqlite3.connect(":memory:")) as reference:
        checksum = db.execute("SELECT fingerprint FROM index_state").fetchone()[0]
        eligible = _reference(db, reference, checksum, selected)
        rows = reference.execute("""
            SELECT rowid FROM expected WHERE expected MATCH ? ORDER BY bm25(expected), rowid
        """, (expression,))
        return [doc for doc, in rows if doc in eligible]


def seal_index(db, *, health=None):
    db.execute("INSERT INTO search_index(search_index) VALUES ('integrity-check')")
    count, checksum = fingerprint(db)
    _check_seeks(db)
    with closing(sqlite3.connect(":memory:")) as reference:
        _reference(db, reference, checksum)
    before = db.total_changes
    deleted = db.execute("DELETE FROM index_state")
    inserted = db.execute("INSERT INTO index_state SELECT ?, snapshot, ?, ? FROM kb",
                          (INDEX_FORMAT, count, checksum))
    # The writer holds the transaction. Reuse this scan only if replacing
    # the state was the entire change since the scan (no trigger effects).
    if (health is not None and deleted.rowcount == inserted.rowcount == 1
            and db.total_changes == before + 2):
        health.update(_index_health(db, (count, checksum)))


def index_health(db):
    return _index_health(db, None)


def _index_health(db, sealed):
    try:
        generation = db.execute("SELECT snapshot FROM kb").fetchone()[0]
        count, checksum = fingerprint(db) if sealed is None else sealed
        state = db.execute("SELECT * FROM index_state").fetchall()
        if len(state) == 1 and tuple(state[0]) == (INDEX_FORMAT, generation, count, checksum):
            if sealed is None:
                _check_seeks(db)
                # Include FTS ranking statistics on runtimes with virtual
                # table integrity checks. The logical digest omits these.
                check = db.execute("PRAGMA integrity_check(search_index)").fetchone()
                if not check or check[0] != "ok":
                    raise Invalid("Damaged search index")
            return {"healthy": True, "passages": count, "format": INDEX_FORMAT,
                    "generation": generation}
    except sqlite3.DatabaseError as exc:
        # Only missing/broken search structures warrant repair instructions.
        if (getattr(exc, "sqlite_errorcode", None) or 1) & 255 not in (1, 11):
            raise
        # Preserve SQLite's direct module diagnosis even when a second
        # connection (or another runtime) can load the extension.
        if str(exc).lower().startswith("no such module: fts5"):
            raise Invalid("SQLite FTS5 is required. Use a Python build with FTS5") from exc
        probe()
    except (ValueError, TypeError):
        pass
    return {"healthy": False, "passages": None, "warning": "Degraded search index. Run rebuild"}


def require_index(db):
    health = index_health(db)
    if not health["healthy"]:
        raise Invalid(health["warning"])
    return health


def validate_primary(db):
    """Audit the complete durable inventory without reading search structures."""
    checksum = check_records(db, full=True)
    for table in ("kb", "sources", "captures", "actions", "dependencies"):
        check = db.execute(f"PRAGMA integrity_check({table})").fetchone()
        if not check or check[0] != "ok" or db.execute(f"PRAGMA foreign_key_check({table})").fetchone():
            raise Invalid(f"SQLite primary integrity check failed for {table}")
    return checksum


def discard_index(db):
    db.execute("DROP TABLE IF EXISTS temp.tokens")
    for table in ("search_index", "passages", "index_state"):
        db.execute(f"DROP TABLE IF EXISTS {table}")


def validate(db):
    checksum = check_records(db, full=True)
    health = require_index(db)
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute(
            "PRAGMA foreign_key_check").fetchone():
        raise Invalid("SQLite integrity check failed")
    with closing(sqlite3.connect(":memory:")) as reference:
        _reference(db, reference, db.execute("SELECT fingerprint FROM index_state").fetchone()[0])
    return {"inventory": checksum, "index": health}


def rebuild(db, base):
    before = check_records(db, full=True)
    if db.execute("SELECT snapshot FROM kb").fetchone()[0] != base:
        raise Invalid("Snapshot changed. Read status before rebuilding")
    discard_index(db)
    create_index(db)
    for revision, data in db.execute("SELECT revision, content FROM sources ORDER BY sequence"):
        parts = captures.parts(db, revision, data) if captures.read(db, revision) else passages(data)
        index_source(db, revision, data, parts)
    seal_index(db)
    result = validate(db)
    if result["inventory"] != before:
        raise Invalid("Rebuild changed durable records")
    return result
