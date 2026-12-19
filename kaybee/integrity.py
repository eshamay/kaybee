"""Independent checks for durable records and disposable search data."""

from hashlib import sha256
import json
import sqlite3

from . import actions, captures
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
        if full and (not isinstance(row["content"], bytes) or digest(row["content"]) != row["sha256"]):
            raise Invalid("Stored source digest mismatch")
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


def index_source(db, revision, parts):
    for start, end, heading, body in parts:
        row = db.execute(
            "INSERT INTO passages(revision,start,end,heading) VALUES (?, ?, ?, ?)",
            (revision, start, end, heading))
        db.execute("INSERT INTO search_index(rowid,body) VALUES (?, ?)", (row.lastrowid, body))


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
    for row in db.execute("SELECT term, doc, col, offset FROM temp.tokens ORDER BY term, doc, col, offset"):
        # Emit the same compact JSON line without building an array encoder
        # per token. Only the term needs escaping in a normal body posting.
        term, doc, col, offset = row
        if type(term) is str and type(doc) is int and col == "body" and type(offset) is int:
            hasher.update(f'[{_JSON.encode(term)},{doc},"body",{offset}]\n'.encode())
        else:
            feed(hasher, row)
    return count, hasher.hexdigest()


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
        index_source(db, revision, parts)
    seal_index(db)
    result = validate(db)
    if result["inventory"] != before:
        raise Invalid("Rebuild changed durable records")
    return result
