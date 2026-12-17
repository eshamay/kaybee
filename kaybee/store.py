"""One local store per new KB. No model or host dependencies."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
import sys
from uuid import uuid4

from .evidence import Invalid, context, digest, evidence, passages, read_file

DATABASE = "kaybee.sqlite3"
SCHEMA = 1
DDL = """
BEGIN;
CREATE TABLE kb (
    id TEXT PRIMARY KEY, purpose TEXT NOT NULL, snapshot TEXT NOT NULL
);
CREATE TABLE sources (
    revision TEXT PRIMARY KEY, receipt_key TEXT UNIQUE NOT NULL,
    origin TEXT NOT NULL, received TEXT NOT NULL,
    sha256 TEXT NOT NULL, content BLOB NOT NULL
);
CREATE TABLE passages (
    id INTEGER PRIMARY KEY, revision TEXT NOT NULL REFERENCES sources,
    start INTEGER NOT NULL, end INTEGER NOT NULL, heading TEXT NOT NULL,
    UNIQUE(revision, start)
);
CREATE VIRTUAL TABLE search_index USING fts5(body);
PRAGMA user_version = 1;
"""


def probe():
    if sys.version_info < (3, 11):
        raise Invalid("Kaybee requires Python 3.11 or newer")
    with closing(sqlite3.connect(":memory:")) as db:
        try:
            db.execute("CREATE VIRTUAL TABLE probe USING fts5(body)")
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


def label(value, name):
    if not isinstance(value, str) or not value.strip() or len(value.encode()) > 512:
        raise Invalid(f"{name} must contain text and fit within 512 UTF-8 bytes")
    return value


def location(root):
    path = Path(root).absolute()
    if ".." in path.parts or path.resolve() != path:
        raise Invalid("Use an explicit KB path without links or parent traversal")
    return path / DATABASE


def initialize(root, purpose):
    label(purpose, "Purpose")
    probe()
    path = location(root)
    path.parent.mkdir(mode=0o700)
    with path.open("xb"):
        pass
    try:
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db:
            db.executescript(DDL)
            db.execute("INSERT INTO kb VALUES (?, ?, ?)", (uuid4().hex, purpose, uuid4().hex))
            db.commit()
    except Exception:
        # Only clean the empty root we created, never an existing KB.
        path.unlink(missing_ok=True)
        path.parent.rmdir()
        raise


@contextmanager
def connection(root, *, write=False):
    path = location(root)
    if path.is_symlink() or not path.is_file():
        raise Invalid("No regular Kaybee database at the selected root")
    mode = "rw" if write else "ro"
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA:
            raise Invalid("Unsupported KB schema")
        if db.execute("SELECT count(*) FROM kb").fetchone()[0] != 1:
            raise Invalid("Invalid KB identity")
        yield db
        db.commit()


def metadata(db):
    return db.execute("SELECT * FROM kb").fetchone()


def check_base(db, base):
    if base != metadata(db)["snapshot"]:
        raise Invalid("Snapshot changed. Read status and check the evidence again")


def prepare(path, origin, key):
    label(origin, "Origin")
    label(key, "Receipt key")
    if path.suffix.lower() not in {".txt", ".md", ".markdown"}:
        raise Invalid("Expected a UTF-8 .txt, .md or .markdown file")
    data = read_file(path)
    if b"\x00" in data or not data.decode("utf-8-sig").strip():
        raise Invalid("Expected nonempty text without NUL bytes")
    return data


def receive(db, data, origin, key, base):
    sha = digest(data)
    old = db.execute("SELECT * FROM sources WHERE receipt_key=?", (key,)).fetchone()
    if old:
        if old["origin"] != origin or old["content"] != data or old["sha256"] != sha:
            raise Invalid("Receipt key already used with different input")
        revision, received = old["revision"], old["received"]
    else:
        check_base(db, base)
        revision = uuid4().hex
        received = datetime.now(timezone.utc).isoformat()
        db.execute("INSERT INTO sources VALUES (?, ?, ?, ?, ?, ?)",
                   (revision, key, origin, received, sha, data))
        for start, end, heading, body in passages(data):
            row = db.execute(
                "INSERT INTO passages(revision,start,end,heading) VALUES (?, ?, ?, ?)",
                (revision, start, end, heading))
            db.execute("INSERT INTO search_index(rowid,body) VALUES (?, ?)", (row.lastrowid, body))
        db.execute("UPDATE kb SET snapshot=?", (uuid4().hex,))
    count = db.execute("SELECT count(*) FROM passages WHERE revision=?", (revision,)).fetchone()[0]
    return {"key": key, "revision": revision, "origin": origin, "received": received,
            "bytes": len(data), "source_sha256": sha, "passages": count, "replayed": bool(old)}


def source(db, revision):
    if not isinstance(revision, str):
        raise Invalid("Expected a source revision ID")
    row = db.execute("SELECT * FROM sources WHERE revision=?", (revision,)).fetchone()
    if not row:
        raise Invalid("Unknown source revision")
    if digest(row["content"]) != row["sha256"]:
        raise Invalid("Stored source digest mismatch")
    return row


def passage(db, revision, start, end):
    row = source(db, revision)
    data = row["content"]
    cite = evidence(revision, data, start, end, row["sha256"])
    return {"origin": row["origin"], "received": row["received"], "citation": cite,
            "context": context(data, start, end)}


def search(db, query, limit, offset):
    if not 1 <= limit <= 12 or not 0 <= offset < 2**63 - 1:
        raise Invalid("Limit must be 1 to 12 and offset must be nonnegative")
    terms = list(dict.fromkeys(re.findall(r"[^\W_]+", label(query, "Query"))))
    if not terms or len(terms) > 48:
        raise Invalid("Use 1 to 48 distinct search words")
    # Only literal tokens reach FTS. Let a passage match a subset of the question.
    expression = " OR ".join(f'"{term}"' for term in terms)
    rows = db.execute("""
        SELECT p.*, f.body, s.origin, s.received, s.sha256,
               substr(s.content, p.start+1, p.end-p.start) AS original
        FROM search_index AS f JOIN passages p ON f.rowid=p.id
        JOIN sources s ON s.revision=p.revision
        WHERE search_index MATCH ?
        ORDER BY bm25(search_index), p.id LIMIT ? OFFSET ?
    """, (expression, limit + 1, offset)).fetchall()
    hits = []
    for row in rows[:limit]:
        if row["body"].encode() != row["original"]:
            raise Invalid("Indexed passage differs from the source")
        hits.append({"origin": row["origin"], "received": row["received"],
                     "heading": row["heading"], "citation": {
                         "revision": row["revision"], "start": row["start"], "end": row["end"],
                         "source_sha256": row["sha256"], "sha256": digest(row["original"]),
                         "text": row["body"]}})
    return {"match": "any literal term, ranked by BM25", "terms": terms, "hits": hits,
            "offset": offset, "next_offset": offset + limit if len(rows) > limit else None}


def verify(db, answer):
    if not isinstance(answer, dict) or set(answer) != {"claims"}:
        raise Invalid("Expected a citation map with a claims list")
    claims = answer["claims"]
    if not isinstance(claims, list) or not claims:
        raise Invalid("Expected at least one claim")
    checked = 0
    for item in claims:
        if not isinstance(item, dict) or set(item) != {"claim", "evidence"}:
            raise Invalid("Each claim needs claim and evidence fields")
        label(item["claim"], "Claim")
        if not isinstance(item["evidence"], list) or not item["evidence"]:
            raise Invalid("Missing evidence for claim")
        for cite in item["evidence"]:
            if not isinstance(cite, dict):
                raise Invalid("Expected a citation object")
            row = source(db, cite.get("revision"))
            expected = evidence(row["revision"], row["content"], cite.get("start"),
                                cite.get("end"), row["sha256"])
            if expected != cite:
                raise Invalid(f"Citation {checked + 1} differs from original bytes or digest")
            checked += 1
    return {"claims": len(claims), "verified_citations": checked, "meaning_checked": False}
