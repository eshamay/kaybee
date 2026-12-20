"""One guarded SQLite transaction per K1 observation. No implicit recovery."""

from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import fcntl
from itertools import batched
import json
import os
from pathlib import Path
import platform
import re
import secrets
import sqlite3
import stat
import sys
import unicodedata

from .. import evidence as engine
from ..evidence import physical, private_file
from ..validation import Invalid, digest
from .format import (FIELDS, SOURCE, TOTAL, UNICODE, VERSION, admit, hashed,
                     name, project, require, same_evidence, timestamp)

DATABASE = "local.sqlite3"
APPLICATION = 0x4B31
SQLITE_SOURCE = "2026-07-24 19:02:57 bf7c7f30031888f4e796e429ab3978879485813aaca6f641c7b33e4e09459bcc"
DDL = """
CREATE TABLE collection(kb TEXT, instance TEXT, purpose TEXT, unicode TEXT, reader TEXT) STRICT;
CREATE TABLE originals(revision TEXT PRIMARY KEY, raw BLOB NOT NULL, sha TEXT NOT NULL) STRICT;
CREATE TABLE events(
    sequence INTEGER PRIMARY KEY, key TEXT UNIQUE NOT NULL, base TEXT, payload TEXT,
    request TEXT, revision TEXT REFERENCES originals, predecessor TEXT REFERENCES originals,
    observed TEXT, changed INTEGER, receipt TEXT, tip TEXT
) STRICT;
CREATE INDEX successors ON events(predecessor,sequence);
CREATE TABLE edges(
    sequence INTEGER REFERENCES events, ordinal INTEGER, kind TEXT, target TEXT REFERENCES originals,
    PRIMARY KEY(sequence,ordinal)
) STRICT;
CREATE INDEX reverse_edges ON edges(target,sequence,ordinal);
CREATE TABLE windows(
    revision TEXT REFERENCES originals, ordinal INTEGER, start INTEGER, end INTEGER,
    heading TEXT, body TEXT, PRIMARY KEY(revision,ordinal)
) STRICT;
CREATE TABLE positions(
    revision TEXT REFERENCES originals, ordinal INTEGER, term TEXT, start INTEGER, end INTEGER,
    PRIMARY KEY(revision,ordinal)
) STRICT;
CREATE INDEX terms ON positions(term,revision,ordinal);
"""


class Pending(Invalid):
    """Preserve the store and any journal. Reconciliation required."""


@dataclass(frozen=True)
class Selection:
    root: Path
    kb: str
    instance: str
    purpose: str
    tip: str
    # Supplied only by the external selection. Never infer it from a copy.
    lineage: tuple[tuple[str, int, str], ...] = ()

    def issuer(self, sequence):
        for issuer, cutoff, _ in self.lineage:
            if sequence <= cutoff:
                return issuer
        return self.instance

    def genesis(self):
        return hashed("root", *replace(self, instance=self.issuer(0)).header())

    def check_prefix(self, events):
        require(type(self.lineage) is tuple)
        seen = {self.instance}
        previous = 0
        for segment in self.lineage:
            require(type(segment) is tuple and len(segment) == 3)
            issuer, cutoff, tip = segment
            require(type(issuer) is str and re.fullmatch("[0-9a-f]{32}", issuer)
                    and issuer not in seen and type(cutoff) is int
                    and previous <= cutoff <= len(events))
            require(tip == (events[cutoff - 1].receipt.tip if cutoff else self.genesis()))
            previous = cutoff
            seen.add(issuer)

    def header(self):
        return self.kb, self.instance, self.purpose, UNICODE, VERSION


@dataclass(frozen=True)
class Receipt:
    sequence: int
    key: str
    request: str
    revision: str
    observed: str
    changed: bool
    id: str
    tip: str
    received_bytes: int
    warning: bool
    reserve: bool


@dataclass(frozen=True)
class Event:
    base: str
    fields: dict
    receipt: Receipt

    def row(self):
        r = self.receipt
        payload = [self.fields[f] for f in FIELDS if f != "raw"]
        return (r.sequence, r.key, self.base, json.dumps(payload, separators=(",", ":")),
                r.request, r.revision, self.fields["predecessor"], r.observed, int(r.changed),
                r.id, r.tip)


def identity():
    return secrets.token_hex(16)


def utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _schema(db):
    return db.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name").fetchall()


def _check(db):
    require(db.execute("PRAGMA application_id").fetchone() == (APPLICATION,))
    require(db.execute("PRAGMA user_version").fetchone() == (1,))
    with closing(sqlite3.connect(":memory:")) as reference:
        reference.executescript(DDL)
        require(_schema(db) == _schema(reference), "Unexpected schema")
    require(db.execute("PRAGMA integrity_check").fetchall() == [("ok",)])
    require(not db.execute("PRAGMA foreign_key_check").fetchall())


def _settings(db, write):
    db.execute("PRAGMA trusted_schema=OFF")
    require(db.execute("SELECT sqlite_source_id()").fetchone() == (SQLITE_SOURCE,),
            "Unsupported SQLite build")
    require(db.execute("PRAGMA journal_mode").fetchone() == ("delete",))
    if write:
        require(db.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",))
    db.execute("PRAGMA synchronous=FULL")
    db.execute("PRAGMA foreign_keys=ON")
    for key, expected in (("journal_mode", "delete"), ("synchronous", 2), ("foreign_keys", 1)):
        require(db.execute("PRAGMA " + key).fetchone() == (expected,))


@contextmanager
def _locked(root):
    require(sys.platform == "darwin" and platform.machine() == "arm64"
            and sys.implementation.name == "cpython" and sys.version_info[:3] == (3, 14, 6)
            and sqlite3.sqlite_version == "3.53.4" and unicodedata.unidata_version == UNICODE,
            "Unsupported local runtime")
    require(physical(root) == root)
    fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield root / DATABASE
    finally:
        os.close(fd)


def _layout(path):
    require([p.name for p in path.parent.iterdir()] == [DATABASE], "Unexpected layout or journal")
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    with path.open("rb") as f:
        header = f.read(100)
    require(header[:16] == b"SQLite format 3\0" and header[18:20] == b"\x01\x01"
            and header[60:64] == (1).to_bytes(4) and header[68:72] == APPLICATION.to_bytes(4),
            "Unsupported database header")
    return info


def _open(path, mode):
    return sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True, timeout=0,
                           isolation_level=None, cached_statements=0)


@contextmanager
def _writer(path):
    with closing(_open(path, "rw")) as db:
        try:
            _settings(db, True)
            yield db
        finally:
            # An exception can retain a scan cursor through its traceback.
            # SQLite may then defer close, so explicitly end the transaction.
            if db.in_transaction:
                db.rollback()


@contextmanager
def _reader(path):
    _layout(path)
    with closing(_open(path, "ro")) as db:
        _settings(db, False)
        db.execute("BEGIN")
        yield db


def create(root, purpose):
    root = physical(root)
    name(purpose)
    root.mkdir(mode=0o700, exist_ok=True)
    with _locked(root) as path:
        require(not any(root.iterdir()), "Collection directory occupied")
        with private_file(path):
            pass
        selected = Selection(root, identity(), identity(), purpose, "")
        selected = replace(selected, tip=hashed("root", *selected.header()))
        with _writer(path) as db:
            db.executescript(f"BEGIN IMMEDIATE; PRAGMA application_id={APPLICATION};"
                             "PRAGMA user_version=1;" + DDL)
            db.execute("INSERT INTO collection VALUES(?,?,?,?,?)", selected.header())
            db.execute("PRAGMA query_only=ON")
            require(not _verify(db, selected))
            db.commit()
        with _reader(path) as db:
            require(not _verify(db, selected))
        return selected


def _successor(events, base, key, fields, request, observed):
    timestamp(observed)
    source = fields["source"]
    head = next((e for e in reversed(events) if e.fields["source"] == source), None)
    op = fields["operation"]
    raw = fields["raw"]
    if op == "add":
        require(head is None and fields["predecessor"] is None, "Choose a new source")
        collision = any(e.fields["origin"] == fields["origin"] or
                        digest(e.fields["raw"]) == digest(raw) for e in events)
        require(not collision or fields["separate"], "Confirm separate identity")
    else:
        require(head and fields["predecessor"] == head.receipt.revision and not fields["separate"],
                "Expected current predecessor")
        require(same_evidence(head.fields, fields) == (op == "observe"),
                "Choose observation or explicit correction")
    for kind, target in fields["derivations"]:
        parent = next((e for e in events if e.receipt.revision == target), None)
        require(parent and (kind != "copy" or parent.fields["raw"] == raw), "Invalid derivation")

    seq = len(events) + 1
    size = len(raw) + (events[-1].receipt.received_bytes if events else 0)
    reserve = seq > 99 or size > TOTAL - SOURCE
    require(seq <= 100 and size <= TOTAL and (not reserve or op == "correct"), "Capacity limit")
    changed = op != "observe"
    revision = hashed("revision", request) if changed else head.receipt.revision
    windows, positions = project(raw) if changed else ((), ())
    records = hashed("records", windows, positions, fields["derivations"])
    rid = hashed("receipt", seq, key, request, revision, observed, int(changed))
    receipt = Receipt(seq, key, request, revision, observed, changed, rid,
                      hashed("commit", base, rid, records), size,
                      seq >= 80 or size * 5 >= TOTAL * 4, reserve)
    return Event(base, fields, receipt), windows, positions


def _index_body(db, revision, ordinal, start, end, heading, body):
    db.execute("INSERT INTO windows VALUES(?,?,?,?,?,?)",
               (revision, ordinal, start, end, heading, body))


def _insert(db, event, windows, positions):
    r = event.receipt
    if r.changed:
        raw = event.fields["raw"]
        db.execute("INSERT INTO originals VALUES(?,?,?)", (r.revision, raw, digest(raw)))
        engine.index_windows(db, r.revision, raw, (w[1:] for w in windows), _index_body)
        db.executemany("INSERT INTO positions VALUES(?,?,?,?,?)",
                       ((r.revision, *p) for p in positions))
    db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?)", event.row())
    db.executemany("INSERT INTO edges VALUES(?,?,?,?)",
                   ((r.sequence, i, *edge) for i, edge in enumerate(event.fields["derivations"])))


def _lookup(db, key):
    return db.execute("SELECT * FROM events WHERE key=?", (key,)).fetchall()


def _original(db, revision):
    return db.execute("SELECT * FROM originals WHERE revision=?", (revision,)).fetchall()


def _reverse(db, target):
    return db.execute("SELECT * FROM edges INDEXED BY reverse_edges WHERE target=? "
                      "ORDER BY sequence,ordinal", (target,)).fetchall()


def _seek(db, rev, terms):
    marks = ",".join("?" for _ in terms)
    return db.execute(f"SELECT ordinal,term,start,end FROM positions INDEXED BY terms "
                      f"WHERE revision=? AND term IN ({marks}) ORDER BY ordinal",
                      (rev, *terms)).fetchall()


def _check_terms(db, revision, positions):
    # Exercise the same positive and negative seeks as search, even before
    # acknowledging a write. Never derive this expectation from the index.
    by_term = {}
    for position in positions:
        by_term.setdefault(position[1], []).append(position)
    for words in batched(by_term, 48):
        expected = sorted(p for word in words for p in by_term[word])
        require(_seek(db, revision, words) == expected, "Term lookup mismatch")
    missing = "absent"
    while missing in by_term:
        missing += "x"
    require(_seek(db, revision, (missing,)) == [], "Unexpected term lookup")


def _unpack(payload, raw):
    values = json.loads(payload)
    require(type(values) is list and len(values) == len(FIELDS) - 1)
    values.insert(FIELDS.index("raw"), raw)
    fields = dict(zip(FIELDS, values, strict=True))
    for key in ("gaps", "limitations", "derivations"):
        require(type(fields[key]) is list)
        fields[key] = tuple(fields[key])
    fields["derivations"] = tuple(tuple(edge) for edge in fields["derivations"])
    return tuple(fields.items())


def _verify(db, selected):
    """Replay from table scans. Check actual keys, projections and reverse seeks too."""
    _check(db)
    require(db.execute("SELECT * FROM collection").fetchall() == [selected.header()])
    tip = selected.genesis()
    originals = db.execute("SELECT * FROM originals NOT INDEXED ORDER BY rowid").fetchall()
    by_id = {rev: (raw, sha) for rev, raw, sha in originals}
    require(len(by_id) == len(originals) <= 100)
    rows = db.execute("SELECT * FROM events NOT INDEXED ORDER BY sequence").fetchall()
    require(len(rows) <= 100)
    events, expected, edges = [], [], []
    scans = {t: db.execute(f"SELECT * FROM {t} NOT INDEXED ORDER BY rowid")
             for t in ("windows", "positions")}
    keys = set()
    for row in rows:
        seq, key, base, payload, _, rev, _, observed, *_ = row
        require(base == tip and key not in keys and rev in by_id)
        keys.add(key)
        raw, sha = by_id[rev]
        issuer = replace(selected, instance=selected.issuer(seq))
        fields, request = admit(issuer, tip, key, _unpack(payload, raw))
        event, windows, positions = _successor(events, tip, key, fields, request, observed)
        require(row == event.row() and _lookup(db, key) == [row])
        events.append(event)
        tip = event.receipt.tip
        edges.extend((seq, i, *edge) for i, edge in enumerate(fields["derivations"]))
        if event.receipt.changed:
            engine.verify_source(raw, sha)
            expected.append((rev, raw, sha))
            require(_original(db, rev) == [expected[-1]])
            _check_terms(db, rev, positions)
            for table, projection in (("windows", windows), ("positions", positions)):
                indexed = db.execute(f"SELECT * FROM {table} WHERE revision=? ORDER BY ordinal", (rev,))
                for item in projection:
                    require(next(scans[table], None) == (rev, *item) == next(indexed, None))
                require(next(indexed, None) is None)
    require(not any(next(cursor, None) for cursor in scans.values()))
    selected.check_prefix(events)
    require(expected == originals and tip == selected.tip, "Unexpected selection or tip")
    require(db.execute("SELECT * FROM edges NOT INDEXED ORDER BY rowid").fetchall() == edges)
    for rev in by_id:
        require(_reverse(db, rev) == [e for e in edges if e[3] == rev])
        actual = db.execute("SELECT sequence FROM events INDEXED BY successors "
                            "WHERE predecessor=? ORDER BY sequence", (rev,)).fetchall()
        require(actual == [(e.receipt.sequence,) for e in events if e.fields["predecessor"] == rev])
    return events


@contextmanager
def reading(selected):
    with _locked(selected.root) as path, _reader(path) as db:
        yield db, _verify(db, selected)


def _confirm(path, selected, expected, key):
    with _reader(path) as db:
        require(_verify(db, selected) == expected)
        require(_lookup(db, key) == [e.row() for e in expected if e.receipt.key == key])


def _commit(db):
    db.commit()


def apply(selected, base, key, request, *, guard=None):
    """Use the current external selection even when replaying an older request."""
    fields, request_hash = admit(selected, base, key, request)
    with _locked(selected.root) as path:
        before = _layout(path)
        with _reader(path) as probe:
            old = _verify(probe, selected)
        require(os.path.samestat(before, _layout(path)))
        committing = False
        try:
            with _writer(path) as db:
                db.execute("BEGIN IMMEDIATE")
                require(_verify(db, selected) == old)
                previous = [e for e in old if e.receipt.key == key]
                require(_lookup(db, key) == [e.row() for e in previous])
                prior = previous[0] if previous else None
                same = prior is not None and (prior.receipt.request == request_hash
                                              and prior.fields == fields and prior.base == base)

                def append():
                    event, windows, positions = _successor(old, base, key, fields, request_hash, utc())
                    _insert(db, event, windows, positions)
                    return event

                event, replayed = engine.ingest(
                    db, base, selected.tip, prior, same, append,
                    conflict="Conflicting replay", stale="Stale base")
                if replayed:
                    db.rollback()
                    return event.receipt
                db.execute("PRAGMA query_only=ON")
                require(db.execute("PRAGMA query_only").fetchone() == (1,))
                successor = replace(selected, tip=event.receipt.tip)
                require(_verify(db, successor) == [*old, event])
                require(guard is not None and guard(request_hash) is True, "Approval required")
                committing = True
                _commit(db)
            _confirm(path, successor, [*old, event], key)
            return event.receipt
        except BaseException as exc:
            # The writer is discarded before checking absence on a fresh handle.
            if committing:
                raise Pending("Uncertain commit. Preserve the collection") from exc
            try:
                _confirm(path, selected, old, key)
            except BaseException as failure:
                raise Pending("Rollback unverified. Preserve the collection") from failure
            raise
