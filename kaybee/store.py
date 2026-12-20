"""One local store per new KB. No model or host dependencies."""

from contextlib import closing, contextmanager
from datetime import datetime, timezone
from functools import cache
from pathlib import Path
import re
import sqlite3
from time import monotonic
import unicodedata
from uuid import uuid4

from . import actions, candidates, captures, history, integrity, evidence as engine
from .connectors import MAX_BYTES
from .integrity import check_base, check_runtime, metadata, probe, seal, source
from .validation import label
from .evidence import Invalid, context, digest, evidence, passages, physical, private_file, read_file

WRITER_WAIT_MS = 6500
DATABASE = "kaybee.sqlite3"
SCHEMA = 4
READER_VERSION = "4.1"
EARLIER_READERS = {1: "7b2ff25", 2: "b0a2562", 3: "84590a2"}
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


def location(root):
    return physical(root) / DATABASE


def location_warnings(root):
    path = Path(root).absolute()
    parts = [part.casefold() for part in path.parts[1:]]
    sync = ("dropbox", "google drive", "googledrive", "onedrive", "icloud drive",
            "mobile documents", "cloudstorage")
    if (path.anchor.startswith(("//", "\\\\")) or (parts and parts[0] in {"net", "network", "afs"})
            or any(p in sync or p.startswith(("onedrive - ", "dropbox (", "googledrive-"))
                   for p in parts)):
        return ["Possible synced or network location. Use local unsynced storage for a live KB."]
    return []


def initialize(root, purpose):
    label(purpose, "Purpose")
    probe()
    path = location(root)
    path.parent.mkdir(mode=0o700)
    with private_file(path):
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


class PendingRecovery(Invalid):
    """SQLite cannot safely open this interrupted transaction read-only."""


class WrongKB(Invalid):
    """The selected collection does not match the requested identity."""


class Withdrawn(Invalid):
    """The source is closed to further revisions."""


class SchemaError(Invalid):
    def __init__(self, found):
        if found in EARLIER_READERS:
            advice = f"See the README for reader {EARLIER_READERS[found]}"
        elif found == SCHEMA:
            advice = "The durable layout differs. Check a verified backup"
        else:
            advice = "Identify the software that created this database"
        super().__init__(f"Unsupported KB schema. Found schema {found}. "
                         f"Kaybee reader {READER_VERSION} supports schema {SCHEMA} only. "
                         f"Preserve the original. {advice}")


def _layout(db):
    # Search tables can be missing during rebuild. Compare durable definitions
    # including constraints and indexes, independently of the version marker.
    return tuple(map(tuple, db.execute("""
        SELECT type, name, sql FROM sqlite_master
        WHERE tbl_name IN ('kb', 'sources', 'captures', 'actions', 'dependencies')
           OR type IN ('trigger', 'view')
        ORDER BY type, name
    """)))


@cache
def _expected_layout():
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.executescript(DDL)
        return _layout(reference)


@contextmanager
def _transaction(path, write, expected_id, timing):
    mode = "rw" if write else "ro"
    timeout = WRITER_WAIT_MS / 1000 if write else 1.0
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=timeout)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        # SQLite serializes writers across threads and processes for this file.
        started = monotonic()
        try:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        finally:
            timing["begin_ms"] = round((monotonic() - started) * 1000)
        if write:
            remaining = max(0, WRITER_WAIT_MS - timing["begin_ms"])
            db.execute(f"PRAGMA busy_timeout={remaining}")
        try:
            found = db.execute("PRAGMA user_version").fetchone()[0]
        except sqlite3.Error as exc:
            if (not write and getattr(exc, "sqlite_errorcode", 0) == getattr(sqlite3, "SQLITE_READONLY_ROLLBACK", 776)
                    and path.with_name(path.name + "-journal").is_file()):
                raise PendingRecovery("Pending rollback journal. Preserve the entire directory. "
                                      "Explicit recovery requires a writable isolated copy") from exc
            raise
        if found != SCHEMA or _layout(db) != _expected_layout():
            raise SchemaError(found)
        if db.execute("PRAGMA journal_mode").fetchone()[0] != "delete":
            raise Invalid("Unsupported journal mode. Preserve all files and use the original reader")
        if db.execute("SELECT count(*) FROM kb").fetchone()[0] != 1:
            raise Invalid("Invalid KB identity")
        if expected_id is not None and metadata(db)["id"] != expected_id:
            raise WrongKB("Unexpected KB identity")
        yield db
        started = monotonic()
        try:
            db.commit()
        finally:
            timing["commit_ms"] = round((monotonic() - started) * 1000)


@contextmanager
def connection(root, *, write=False, expected_id=None, timing=None):
    timing = {} if timing is None else timing
    path = location(root)
    physical(path)
    if not path.is_file():
        raise Invalid("No regular Kaybee database at the selected root")
    # Even a normal read-only open of an older WAL file may create sidecars.
    # This unlocked header probe can only reject. Never serve data from it.
    journal = physical(path.with_name(path.name + "-journal"))
    if not journal.exists():
        try:
            with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as header:
                found = header.execute("PRAGMA user_version").fetchone()[0]
                if found != SCHEMA:
                    raise SchemaError(found)
        except sqlite3.DatabaseError as exc:
            # An intervening commit can invalidate the unlocked schema read.
            # A locked read must still reject actual corruption below.
            if (getattr(exc, "sqlite_errorcode", 0) & 255) != 11:
                raise
    with _transaction(path, False, expected_id, {} if write else timing) as reader:
        if not write:
            yield reader
            return
        expected_id = metadata(reader)["id"]
    if physical(path.parent / "manifest.json").exists():
        raise Invalid("Restore the backup to a new location before writing")
    # A replacement between opens must also pass the checks under the lock.
    physical(path)
    try:
        with _transaction(path, True, expected_id, timing) as writer:
            yield writer
    except sqlite3.Error as exc:
        exc.kaybee_timing = dict(timing)
        raise


def validate_text(data):
    if len(data) > MAX_BYTES:
        raise Invalid(f"Local file exceeds {MAX_BYTES} bytes")
    if b"\x00" in data or not candidates.has_text(data.decode("utf-8-sig")):
        raise Invalid("Expected searchable text without NUL bytes")


def _machine_text(data):
    from .protocol import LIMITS
    limit = LIMITS["source_bytes"]
    if len(data) > limit:
        raise Invalid(f"Local file exceeds {limit} bytes")
    if b"\x00" in data or not data.decode("utf-8-sig").strip():
        raise Invalid("Expected nonempty text without NUL bytes")


def prepare(path, origin, key, *, replay_root=None, expected_id=None, limit=None):
    label(origin, "Origin")
    label(key, "Receipt key")
    if path.suffix.lower() not in {".txt", ".md", ".markdown"}:
        raise Invalid("Expected a UTF-8 .txt, .md or .markdown file")
    if limit is not None:
        # Protocol admission is independent of legacy local replay.
        data = read_file(path, limit=limit)
        _machine_text(data)
        return data
    limit = MAX_BYTES
    size = physical(path).lstat().st_size
    if size > limit and replay_root is not None:
        # Only an existing receipt of exactly this size can need legacy admission.
        # receive still compares all original bytes and fields under the writer lock.
        with connection(replay_root, expected_id=expected_id) as reader:
            old = reader.execute("""
                SELECT receipt_key, length(content) FROM sources NOT INDEXED WHERE receipt_key=?
            """, (key,)).fetchone()
            if old and tuple(old) == (key, size):
                limit = size
    data = read_file(path, limit=limit)
    if replay_root is None:
        validate_text(data)
    return data


def receipt(db, key):
    row = db.execute("SELECT * FROM sources WHERE receipt_key=?", (key,)).fetchone()
    if not row or row["receipt_key"] != key:
        raise Invalid("Unknown receipt key in this snapshot")
    if not isinstance(row["content"], bytes) or digest(row["content"]) != row["sha256"]:
        raise Invalid("Stored source digest mismatch")
    result = {k: row[k] for k in integrity.FIELDS if k not in ("sha256", "receipt_key")}
    return dict(result, key=key, bytes=len(row["content"]), source_sha256=row["sha256"],
                passages=sum(1 for _ in captures.parts(db, row["revision"], row["content"])))


def receive(db, data, origin, key, base, *, source_id=None, predecessor=None,
            effective_from=None, effective_until=None, derived_from=None,
            check_candidates=False, separate=False, _health=None, machine=False):
    if machine:
        _machine_text(data)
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
        old["receipt_key"] == key and old["origin"] == origin and old["content"] == data and
        old["predecessor"] == predecessor and old["derived_from"] == derived_from and
        old["effective_from"] == effective_from and old["effective_until"] == effective_until and
        (old["source_id"] if old["predecessor"] else None) == source_id)

    def append():
        if not machine:
            validate_text(data)
        integrity.require_index(db)
        matches = None
        if check_candidates or separate:
            matches = candidates.check(db, data, origin, source_id=source_id,
                                       predecessor=predecessor, separate=separate)
        if predecessor is None and source_id is None:
            target = uuid4().hex
        elif not predecessor or not source_id or source(db, predecessor)["source_id"] != source_id:
            raise Invalid("Supply a predecessor belonging to the selected source ID")
        else:
            target = source_id
        if derived_from is not None:
            source(db, derived_from)
        result = _append(db, data, origin, key, target, predecessor, effective_from,
                       effective_until, derived_from, _health=_health)
        if matches is not None:
            result["candidates"] = matches
        return result

    result, replayed = engine.ingest(
        db, base, metadata(db)["snapshot"], old, same, append,
        conflict="Receipt key already used with different input",
        stale="Snapshot changed. Read status and check the evidence again")
    return dict(receipt(db, key), replayed=True) if replayed else result


def append_capture(db, data, origin, key, source_id, predecessor, *, capture, batch_token):
    """Append one prevalidated item inside the caller's strict batch transaction."""
    if not db.in_transaction or not capture or not batch_token or not key.startswith(captures.PREFIX):
        raise Invalid("Expected an active capture batch")
    return _append(db, data, origin, key, source_id, predecessor,
                   capture=capture, batch_token=batch_token)


def _append(db, data, origin, key, source_id, predecessor, effective_from=None,
            effective_until=None, derived_from=None, *, capture=None, batch_token=None, _health=None):
    if source_id in actions.withdrawn(db):
        raise Withdrawn("Cannot extend a withdrawn source")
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


def original(db, revision):
    """Return the verified input representation, including binary originals."""
    integrity.check_records(db, full=True)
    row = source(db, revision)
    capture = captures.read(db, revision)
    return capture["raw"] if capture else row["content"]


def passage(db, revision, start, end, **filters):
    integrity.check_records(db)
    row = source(db, revision)
    data = row["content"]
    cite = evidence(revision, data, start, end, row["sha256"])
    return {"origin": row["origin"], "received": row["received"], "citation": captures.annotate(db, cite),
            "source_id": row["source_id"], "sequence": row["sequence"],
            "context": context(data, start, end), "standing": history.standing(db, **filters)[revision]}


def search(db, query, limit, offset, **filters):
    result, _ = search_with_health(db, query, limit, offset, **filters)
    return result


def search_with_health(db, query, limit, offset, *, machine=False, **filters):
    """Audit the originals and postings once before selecting trusted metadata."""
    if not db.in_transaction:
        raise Invalid("Search requires a pinned transaction")
    health = integrity.require_index(db)
    if not 1 <= limit <= 12 or not 0 <= offset < 2**63 - 1:
        raise Invalid("Limit must be 1 to 12 and offset must be nonnegative")
    text = label(query, "Query")
    normalized = text if machine else unicodedata.normalize("NFC", text)
    terms = engine.literal_terms(re.findall(r"[^\W_]+", normalized),
                                 "Use 1 to 48 distinct search words")
    integrity.check_records(db, full=True)
    selected = history.select(db, **filters)
    if not filters.get("history"):
        actions.exclude_withdrawn(db, selected, filters.get("through"), filters.get("as_of"))
    db.create_function("selected", 1, lambda rev: rev in selected)
    expression = " OR ".join(f'"{term}"' for term in terms)

    expected = integrity.expected_matches(db, expression, selected)

    def ranked(words, skip, take):
        rows = db.execute("""
            SELECT p.*, c.raw_sha256, c.metadata, c.captured, f.body, s.origin, s.received, s.sha256, s.source_id, s.sequence,
                   s.predecessor, s.derived_from, s.effective_from, s.effective_until,
                   substr(s.content, p.start+1, p.end-p.start) AS original
            FROM search_index AS f JOIN passages p ON f.rowid=p.id
            JOIN sources s ON s.revision=p.revision
            LEFT JOIN captures c ON c.revision=p.revision
            WHERE search_index MATCH ? AND selected(p.revision)
            ORDER BY bm25(search_index), p.id LIMIT ? OFFSET ?
        """, (expression, take, skip)).fetchall()
        if [row["id"] for row in rows] != expected[skip:skip + take]:
            raise Invalid("Inconsistent indexed page")
        return rows

    total = None if machine else db.execute("""
        SELECT count(*) FROM search_index f JOIN passages p ON f.rowid=p.id
        WHERE search_index MATCH ? AND selected(p.revision)
    """, (expression,)).fetchone()[0]
    if total is not None and total != len(expected):
        raise Invalid("Inconsistent index match count")
    states = None if machine else history.standing(db, **{k: filters[k] for k in
                                    ("through", "as_of", "effective_at") if k in filters})

    def reopen(row):
        info = {k: row[k] for k in ("source_id", "sequence", "predecessor", "derived_from",
                                    "effective_from", "effective_until")}
        if states is not None:
            info["standing"] = states[row["revision"]]
        return row["original"], row["body"], {**info, "effective_uncertain": selected[row["revision"]],
                     "origin": row["origin"], "received": row["received"],
                     "heading": row["heading"], "citation": captures.annotate_verified(row, {
                         "revision": row["revision"], "start": row["start"], "end": row["end"],
                         "source_sha256": row["sha256"], "sha256": digest(row["original"]),
                         "text": row["body"]})}

    hits, following = engine.search(terms, offset, limit, ranked, reopen)
    result = {"eligible_revisions": len(selected), "uncertain_revisions": sum(selected.values()),
              "match": "any literal term, ranked by BM25", "terms": list(terms), "hits": hits,
              "offset": offset, "next_offset": following}
    if not machine:
        candidates.duplicates(hits)
        result.update(total=total, remaining=max(0, total - offset - limit))
    return result, health


def verify(db, answer, *, report=None, **filters):
    integrity.check_records(db)
    if not isinstance(answer, dict) or set(answer) != {"claims"}:
        raise Invalid("Expected a citation map with a claims list")
    claims = answer["claims"]
    if not isinstance(claims, list) or not claims:
        raise Invalid("Expected at least one claim")
    checked = 0
    uses = {}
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
            span = (row["revision"], cite["start"], cite["end"])
            uses[span] = uses.get(span, 0) + 1
    if report is not None:
        states = history.standing(db, **filters)
        report.update(distinct_spans=len(uses), spans=[
            dict(revision=rev, start=start, end=end, uses=count, **states[rev])
            for (rev, start, end), count in uses.items()])
    return {"claims": len(claims), "verified_citations": checked, "meaning_checked": False}
