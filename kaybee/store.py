"""One local store per new KB. No model or host dependencies."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
import re
import sqlite3
import sys
from uuid import uuid4

from . import actions, captures, history, integrity, evidence as engine
from .evidence import Invalid, context, digest, evidence, passages, read_file

DATABASE = "kaybee.sqlite3"
SCHEMA = 4
DDL = """
BEGIN;
CREATE TABLE kb (
    id TEXT PRIMARY KEY, purpose TEXT NOT NULL, snapshot TEXT NOT NULL, state_digest TEXT NOT NULL
);
CREATE TABLE sources (
    sequence INTEGER PRIMARY KEY,
    source_id TEXT NOT NULL, revision TEXT UNIQUE NOT NULL,
    predecessor TEXT REFERENCES sources(revision),
    receipt_id TEXT UNIQUE NOT NULL, receipt_key TEXT UNIQUE NOT NULL,
    origin TEXT NOT NULL, received TEXT NOT NULL,
    effective_from TEXT, effective_until TEXT,
    derived_from TEXT REFERENCES sources(revision),
    committed_snapshot TEXT NOT NULL,
    sha256 TEXT NOT NULL, content BLOB NOT NULL
);
CREATE TABLE actions (
    sequence INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL,
    base TEXT NOT NULL, route TEXT NOT NULL, payload TEXT NOT NULL,
    digest TEXT NOT NULL, recorded TEXT NOT NULL, watermark INTEGER NOT NULL,
    committed_snapshot TEXT UNIQUE NOT NULL
);
CREATE TABLE dependencies (
    dependent TEXT NOT NULL, role TEXT NOT NULL, ref TEXT NOT NULL,
    PRIMARY KEY (dependent, role, ref)
);
CREATE INDEX reverse_dependencies ON dependencies(ref, role, dependent);
""" + captures.DDL + """
PRAGMA user_version = 4;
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
            db.row_factory = sqlite3.Row
            db.executescript(DDL)
            db.execute("INSERT INTO kb VALUES (?, ?, ?, '')", (uuid4().hex, purpose, uuid4().hex))
            integrity.create_index(db)
            seal(db)
            db.commit()
    except Exception:
        # Only clean the empty root we created, never an existing KB.
        path.unlink(missing_ok=True)
        path.parent.rmdir()
        raise


@contextmanager
def connection(root, *, write=False, expected_id=None):
    path = location(root)
    if path.is_symlink() or not path.is_file():
        raise Invalid("No regular Kaybee database at the selected root")
    if write and (path.parent / "manifest.json").exists():
        raise Invalid("Restore the backup to a new location before writing")
    mode = "rw" if write else "ro"
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=1.0)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA:
            raise Invalid("Unsupported KB schema. Keep the original and use its matching reader")
        if db.execute("SELECT count(*) FROM kb").fetchone()[0] != 1:
            raise Invalid("Invalid KB identity")
        if expected_id is not None and metadata(db)["id"] != expected_id:
            raise Invalid("Unexpected KB identity")
        yield db
        db.commit()


def metadata(db):
    return db.execute("SELECT * FROM kb").fetchone()


def check_base(db, base):
    if base != metadata(db)["snapshot"]:
        raise Invalid("Snapshot changed. Read status and check the evidence again")


def prepare(path, origin, key, *, limit=None):
    label(origin, "Origin")
    label(key, "Receipt key")
    if path.suffix.lower() not in {".txt", ".md", ".markdown"}:
        raise Invalid("Expected a UTF-8 .txt, .md or .markdown file")
    data = read_file(path, limit=limit)
    if b"\x00" in data or not data.decode("utf-8-sig").strip():
        raise Invalid("Expected nonempty text without NUL bytes")
    return data


def seal(db, *, health=None):
    checksum = integrity.inventory(db, full=True)
    token = metadata(db)["snapshot"]
    db.execute("UPDATE kb SET state_digest=?", (integrity.state_digest(token, checksum),))
    integrity.seal_index(db, health=health)


def receipt(db, key):
    row = db.execute("SELECT * FROM sources WHERE receipt_key=?", (key,)).fetchone()
    if not row:
        raise Invalid("Unknown receipt key in this snapshot")
    if not isinstance(row["content"], bytes) or digest(row["content"]) != row["sha256"]:
        raise Invalid("Stored source digest mismatch")
    result = {k: row[k] for k in integrity.FIELDS if k not in ("sha256", "receipt_key")}
    return dict(result, key=key, bytes=len(row["content"]), source_sha256=row["sha256"],
                passages=sum(1 for _ in captures.parts(db, row["revision"], row["content"])))


def receive(db, data, origin, key, base, *, source_id=None, predecessor=None,
            effective_from=None, effective_until=None, derived_from=None, _health=None):
    if isinstance(key, str) and key.startswith(captures.PREFIX):
        raise Invalid("Reserved receipt key")
    if predecessor is not None and captures.read(db, predecessor):
        raise Invalid("Connected evidence requires a connected successor")
    label(origin, "Origin")
    label(key, "Receipt key")
    history.interval(effective_from, effective_until)
    integrity.check_records(db, full=True)
    old = db.execute("SELECT * FROM sources WHERE receipt_key=?", (key,)).fetchone()
    same = old is not None and (
        old["origin"] == origin and old["content"] == data and
        old["predecessor"] == predecessor and old["derived_from"] == derived_from and
        old["effective_from"] == effective_from and old["effective_until"] == effective_until and
        (old["source_id"] if old["predecessor"] else None) == source_id)

    def append():
        integrity.require_index(db)
        if predecessor is None and source_id is None:
            target = uuid4().hex
        elif not predecessor or not source_id or source(db, predecessor)["source_id"] != source_id:
            raise Invalid("Supply a predecessor belonging to the selected source ID")
        else:
            target = source_id
        if derived_from is not None:
            source(db, derived_from)
        return _append(db, data, origin, key, target, predecessor, effective_from,
                       effective_until, derived_from, _health=_health)

    result, replayed = engine.ingest(
        db, base, metadata(db)["snapshot"], old, same, append,
        conflict="Receipt key already used with different input",
        stale="Snapshot changed. Read status and check the evidence again")
    return dict(receipt(db, key), replayed=True) if replayed else result


def _append(db, data, origin, key, source_id, predecessor, effective_from=None,
            effective_until=None, derived_from=None, *, capture=None, batch_token=None, _health=None):
    if source_id in actions.withdrawn(db):
        raise Invalid("Cannot extend a withdrawn source")
    revision, token = uuid4().hex, batch_token or uuid4().hex
    db.execute("""
        INSERT INTO sources(source_id, revision, predecessor, receipt_id, receipt_key,
                            origin, received, effective_from, effective_until, derived_from,
                            committed_snapshot, sha256, content)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
    """, (source_id, revision, predecessor, uuid4().hex, key, origin,
          actions.timestamp(db, datetime.now(timezone.utc)), effective_from, effective_until, derived_from,
          token, digest(data), data))
    if capture is not None:
        db.execute("INSERT INTO captures VALUES (?,?,?,?,?,?,?,?)", (revision, *capture))
        parts = captures.parts(db, revision, data)
    else:
        parts = passages(data)
    integrity.index_source(db, revision, data, parts)
    if batch_token is None:
        db.execute("UPDATE kb SET snapshot=?", (token,))
        seal(db, health=_health)
    return dict(receipt(db, key), replayed=False)


def source(db, revision):
    if not isinstance(revision, str):
        raise Invalid("Expected a source revision ID")
    row = db.execute("SELECT * FROM sources WHERE revision=?", (revision,)).fetchone()
    if not row:
        raise Invalid("Unknown source revision")
    if not isinstance(row["content"], bytes) or digest(row["content"]) != row["sha256"]:
        raise Invalid("Stored source digest mismatch")
    return row


def original(db, revision):
    """Return the verified input representation, including binary originals."""
    integrity.check_records(db, full=True)
    row = source(db, revision)
    capture = captures.read(db, revision)
    return capture["raw"] if capture else row["content"]


def passage(db, revision, start, end):
    integrity.check_records(db)
    row = source(db, revision)
    data = row["content"]
    cite = evidence(revision, data, start, end, row["sha256"])
    return {"origin": row["origin"], "received": row["received"], "citation": captures.annotate(db, cite),
            "source_id": row["source_id"], "sequence": row["sequence"],
            "context": context(data, start, end)}


def search(db, query, limit, offset, **filters):
    if not 1 <= limit <= 12 or not 0 <= offset < 2**63 - 1:
        raise Invalid("Limit must be 1 to 12 and offset must be nonnegative")
    terms = engine.literal_terms(re.findall(r"[^\W_]+", label(query, "Query")),
                                 "Use 1 to 48 distinct search words")
    integrity.check_records(db, full=True)
    selected = history.select(db, **filters)
    if not filters.get("history"):
        actions.exclude_withdrawn(db, selected, filters.get("through"), filters.get("as_of"))
    db.create_function("selected", 1, lambda rev: rev in selected)

    def ranked(words, skip, take):
        expression = " OR ".join(f'"{term}"' for term in words)
        return db.execute("""
        SELECT p.*, f.body, s.origin, s.received, s.sha256, s.source_id, s.sequence,
               s.predecessor, s.derived_from, s.effective_from, s.effective_until,
               substr(s.content, p.start+1, p.end-p.start) AS original
        FROM search_index AS f JOIN passages p ON f.rowid=p.id
        JOIN sources s ON s.revision=p.revision
        WHERE search_index MATCH ? AND selected(p.revision)
        ORDER BY bm25(search_index), p.id LIMIT ? OFFSET ?
        """, (expression, take, skip)).fetchall()

    def reopen(row):
        info = {k: row[k] for k in ("source_id", "sequence", "predecessor", "derived_from",
                                    "effective_from", "effective_until")}
        return row["original"], row["body"], {**info, "effective_uncertain": selected[row["revision"]],
                     "origin": row["origin"], "received": row["received"],
                     "heading": row["heading"], "citation": captures.annotate(db, {
                         "revision": row["revision"], "start": row["start"], "end": row["end"],
                         "source_sha256": row["sha256"], "sha256": digest(row["original"]),
                         "text": row["body"]})}

    hits, following = engine.search(terms, offset, limit, ranked, reopen)
    return {"eligible_revisions": len(selected), "uncertain_revisions": sum(selected.values()),
            "match": "any literal term, ranked by BM25", "terms": list(terms), "hits": hits,
            "offset": offset, "next_offset": following}


def verify(db, answer):
    integrity.check_records(db)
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
            if captures.annotate(db, expected) != cite:
                raise Invalid(f"Citation {checked + 1} differs from original bytes or digest")
            checked += 1
    return {"claims": len(claims), "verified_citations": checked, "meaning_checked": False}
