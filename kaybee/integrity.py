"""Independent checks for durable records and disposable search data."""

from hashlib import sha256
import json
import sqlite3

from . import actions, captures, evidence as engine
from .evidence import Invalid, digest, passages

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
    for row in db.execute(f"SELECT {columns} FROM sources ORDER BY sequence"):
        if full:
            engine.verify_source(row["content"], row["sha256"])
        parent = row["predecessor"]
        if row["sequence"] != len(sources) + 1 or (
                parent is not None and sources.get(parent) != row["source_id"]) or (
                row["derived_from"] is not None and row["derived_from"] not in sources):
            raise Invalid("Invalid revision history")
        sources[row["revision"]] = row["source_id"]
        feed(hasher, (row[field] for field in FIELDS))
    captures.audit(db, lambda record: feed(hasher, record))
    actions.audit(db, lambda record: feed(hasher, record), len(sources))
    return hasher.hexdigest()


def state_digest(snapshot, checksum):
    return digest(f"{snapshot}:{checksum}".encode())


def check_records(db, *, full=False):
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


def seal_index(db, *, health=None):
    db.execute("INSERT INTO search_index(search_index) VALUES ('integrity-check')")
    count, checksum = fingerprint(db)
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
            return {"healthy": True, "passages": count, "format": INDEX_FORMAT,
                    "generation": generation}
    except (sqlite3.DatabaseError, ValueError, TypeError):
        pass
    return {"healthy": False, "passages": None, "warning": "Degraded search index. Run rebuild"}


def require_index(db):
    health = index_health(db)
    if not health["healthy"]:
        raise Invalid(health["warning"])
    return health


def validate(db):
    checksum = check_records(db, full=True)
    health = require_index(db)
    if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or db.execute(
            "PRAGMA foreign_key_check").fetchone():
        raise Invalid("SQLite integrity check failed")
    actual = db.execute("""
        SELECT revision, start, end, heading, body FROM passages p
        JOIN search_index f ON p.id=f.rowid ORDER BY p.id
    """)
    for revision, data in db.execute("SELECT revision, content FROM sources ORDER BY sequence"):
        for part in captures.parts(db, revision, data):
            if tuple(next(actual, ())) != (revision, *part):
                raise Invalid("Indexed passage differs from the source")
    if next(actual, None) is not None:
        raise Invalid("Unexpected indexed passage")
    return {"inventory": checksum, "index": health}


def rebuild(db, base):
    before = check_records(db, full=True)
    if db.execute("SELECT snapshot FROM kb").fetchone()[0] != base:
        raise Invalid("Snapshot changed. Read status before rebuilding")
    db.execute("DROP TABLE IF EXISTS temp.tokens")
    for table in ("search_index", "passages", "index_state"):
        db.execute(f"DROP TABLE IF EXISTS {table}")
    create_index(db)
    for revision, data in db.execute("SELECT revision, content FROM sources ORDER BY sequence"):
        parts = captures.parts(db, revision, data) if captures.read(db, revision) else passages(data)
        index_source(db, revision, data, parts)
    seal_index(db)
    result = validate(db)
    if result["inventory"] != before:
        raise Invalid("Rebuild changed durable records")
    return result
