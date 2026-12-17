"""Collect outside the writer lock, then commit one selection atomically."""

from datetime import datetime, timezone
import json
import sqlite3
from uuid import uuid4

from . import captures, connectors, integrity, store
from .evidence import Invalid, digest


def _operation(key):
    connectors.check_safe(key)
    return digest(store.label(key, "Operation key").encode())


def _result(status, snapshot=None, receipts=(), omissions=(), retry_after=None):
    return dict(status=status, snapshot=snapshot, receipts=list(receipts),
                omissions=list(omissions), retry_after=retry_after)


def _landed(db, operation, expected=None):
    rows = db.execute("""
        SELECT c.request_hash, c.metadata, s.receipt_key FROM captures c
        JOIN sources s USING(revision) WHERE c.operation=? ORDER BY c.ordinal
    """, (operation,)).fetchall()
    if not rows:
        return None
    if expected is not None and any(row["request_hash"] != expected for row in rows):
        raise connectors.Failure("conflict")
    receipts = [dict(store.receipt(db, row["receipt_key"]), replayed=True) for row in rows]
    gaps = json.loads(rows[0]["metadata"])["batch_omissions"]
    return _result("partial" if gaps else "complete", store.metadata(db)["snapshot"], receipts, gaps)


def lookup(root, key, kb_id):
    """Look up a committed selection by operation key without contacting the provider."""
    store.label(kb_id, "KB ID")
    with store.connection(root, expected_id=kb_id) as db:
        integrity.check_records(db, full=True)
        result = _landed(db, _operation(key))
        if result is None:
            raise Invalid("Unknown connected operation")
        return result


def _commit(root, kb_id, base, operation, request, rows, gaps, captured):
    with store.connection(root, write=True, expected_id=kb_id) as db:
        integrity.check_records(db, full=True)
        replay = _landed(db, operation, request)
        if replay:
            return replay
        if base != store.metadata(db)["snapshot"]:
            raise connectors.Failure("conflict")
        integrity.require_index(db)
        heads = {}
        for row in db.execute("""
            SELECT s.source_id, s.revision, c.metadata FROM sources s
            JOIN captures c USING(revision) ORDER BY s.sequence
        """):
            heads[json.loads(row["metadata"])["identity"]] = (row["source_id"], row["revision"])
        receipts = []
        token = uuid4().hex
        for i, (item, text, meta) in enumerate(rows):
            source_id, parent = heads.get(item.identity, (uuid4().hex, None))
            detail = (item.raw, meta, digest(item.raw), operation, request, i, captured)
            receipt = store._append(db, text, item.origin, f"{captures.PREFIX}{operation}:{i}",
                                    source_id, parent, capture=detail, batch_token=token)
            receipts.append(receipt)
        if receipts:
            db.execute("UPDATE kb SET snapshot=?", (token,))
            store.seal(db)
        return _result("partial" if gaps else "complete", store.metadata(db)["snapshot"],
                       receipts, gaps)


def ingest(root, provider, ref, *, allowed, key, base, kb_id, max_pages=100):
    """A new key records a new observation. Reuse only for the identical selection."""
    try:
        operation = _operation(key)
        store.label(kb_id, "KB ID")
        with store.connection(root, expected_id=kb_id) as db:
            integrity.check_records(db)
        if type(allowed) not in (set, frozenset, list, tuple):
            return _result("invalid")
        allowed = tuple(allowed)
        items, gaps = connectors.collect(provider, ref, allowed, max_pages=max_pages)
        captured = datetime.now(timezone.utc).isoformat()
        rows = [(item, *captures.prepare(item, gaps if i == 0 else ()))
                for i, item in enumerate(items)]
        request = digest(captures.encode([
            connectors.API, kb_id, ref, sorted(set(allowed)), gaps,
            [[item.origin, digest(item.raw), digest(text), meta] for item, text, meta in rows]
        ]).encode())
        return _commit(root, kb_id, base, operation, request, rows, gaps, captured)
    except connectors.Failure as exc:
        return _result(exc.code, retry_after=exc.retry_after)
    except sqlite3.Error as exc:
        busy = getattr(exc, "sqlite_errorcode", 0) & 255 in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        return _result("retry" if busy else "invalid")
    except (ValueError, OSError):
        return _result("invalid")
