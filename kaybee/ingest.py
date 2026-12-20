"""Collect outside the writer lock, then commit one selection atomically."""

from datetime import datetime, timezone
import json
import sqlite3
from uuid import uuid4

from . import candidates, captures, connectors, integrity, store
from .evidence import Invalid, digest


MAX_PREPARED_BYTES = connectors.MAX_BYTES


def _operation(key):
    connectors.check_safe(key)
    return digest(store.label(key, "Operation key").encode())


def _result(status, snapshot=None, receipts=(), omissions=(), retry_after=None,
            *, code=None, effect="none"):
    code = code or {"invalid": "invalid_input", "retry": "transport"}.get(status, status)
    retryable = effect == "none" and code in {"transport", "rate_limited", "contention"}
    return dict(status=status, snapshot=snapshot, receipts=list(receipts),
                omissions=list(omissions), retry_after=retry_after,
                code=code, effect=effect, retryable=retryable)


def _landed(db, operation, expected=None):
    rows = captures.batch(db, operation)
    if any(row["operation"] != operation or row["ordinal"] != i for i, row in enumerate(rows)):
        raise Invalid("Incomplete connected batch lookup")
    if not rows:
        return None
    if expected is not None and any(row["request_hash"] != expected for row in rows):
        raise connectors.Failure("conflict")
    receipts = [dict(store.receipt(db, row["receipt_key"]), replayed=True) for row in rows]
    gaps = json.loads(rows[0]["metadata"])["batch_omissions"]
    result = _result("partial" if gaps else "complete", store.metadata(db)["snapshot"],
                     receipts, gaps, effect="replay")
    health = integrity.index_health(db)
    if not health["healthy"]:
        result["warnings"] = [health["warning"]]
    return result


def lookup(root, key, kb_id):
    """Look up a committed selection by operation key without contacting the provider."""
    store.label(kb_id, "KB ID")
    with store.connection(root, expected_id=kb_id) as db:
        integrity.check_records(db, full=True)
        result = _landed(db, _operation(key))
        if result is None:
            raise Invalid("Unknown connected operation")
        return result


def _write(db, base, operation, request, rows, gaps, captured):
    integrity.check_records(db, full=True)
    replay = _landed(db, operation, request)
    if replay:
        return replay
    if any(not candidates.has_text(text.decode("utf-8-sig")) for _, text, _ in rows):
        raise connectors.Failure("invalid", detail="no_searchable_text")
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
        receipt = store.append_capture(db, text, item.origin, f"{captures.PREFIX}{operation}:{i}",
                                       source_id, parent, capture=detail, batch_token=token)
        receipts.append(receipt)
    if receipts:
        db.execute("UPDATE kb SET snapshot=?", (token,))
        store.seal(db)
    return _result("partial" if gaps else "complete", store.metadata(db)["snapshot"],
                   receipts, gaps, effect="committed" if receipts else "none")


def ingest(root, provider, ref, *, allowed, key, base, kb_id, max_pages=100):
    """A new key records a new observation. Reuse only for the identical selection."""
    effect = "none"
    cause = "invalid_input"
    timing = {}
    try:
        operation = _operation(key)
        store.label(kb_id, "KB ID")
        cause = "store"
        with store.connection(root, expected_id=kb_id) as db:
            integrity.check_records(db)
        cause = "invalid_input"
        if type(allowed) not in (set, frozenset, list, tuple):
            return _result("invalid")
        allowed = tuple(allowed)
        items, gaps = connectors.collect(provider, ref, allowed, max_pages=max_pages,
                                         allow_legacy_text=True)
        captured = datetime.now(timezone.utc).isoformat()
        rows = [(item, *captures.prepare(item, gaps if i == 0 else ()))
                for i, item in enumerate(items)]
        request = digest(captures.encode([
            connectors.API, kb_id, ref, sorted(set(allowed)), gaps,
            [[item.origin, digest(item.raw), digest(text), meta] for item, text, meta in rows]
        ]).encode())
        cause = "store"
        stored_bytes = sum(len(item.raw) + len(text) + len(meta.encode()) for item, text, meta in rows)
        if stored_bytes > MAX_PREPARED_BYTES:
            # An exact prior receipt remains readable under the old admission rules.
            with store.connection(root, expected_id=kb_id) as db:
                integrity.check_records(db, full=True)
                replay = _landed(db, operation, request)
                if replay:
                    return replay
            return dict(_result("incomplete", code="prepared_bytes"), limit=MAX_PREPARED_BYTES)
        with store.connection(root, write=True, expected_id=kb_id, timing=timing) as db:
            if stored_bytes >= 1024 * 1024:
                db.execute("PRAGMA cache_size=-65536")
            result = _write(db, base, operation, request, rows, gaps, captured)
            # Exiting the context commits. A failure here can lose the acknowledgment.
            if result["effect"] == "committed":
                effect = "unknown"
        return dict(result, timing_ms=timing)
    except connectors.Failure as exc:
        result = _result(exc.code, retry_after=exc.retry_after, code=exc.detail, effect=effect)
        if exc.limit is not None:
            result["limit"] = exc.limit
        return result
    except store.WrongKB:
        return _result("invalid", code="wrong_kb", effect=effect)
    except store.Withdrawn:
        return _result("invalid", code="withdrawn", effect=effect)
    except sqlite3.Error as exc:
        # SQLite primary result numbers also work without named Python constants.
        primary = getattr(exc, "sqlite_errorcode", 0) & 255
        if primary in (5, 6):  # BUSY, LOCKED
            return dict(_result("retry", code="contention", effect=effect), timing_ms=timing)
        disk = primary in (8, 10, 13, 14)  # READONLY, IOERR, FULL, CANTOPEN
        return _result("invalid", code="disk" if disk else "store", effect=effect)
    except OSError:
        return _result("invalid", code="disk", effect=effect)
    except ValueError:
        return _result("invalid", code=cause, effect=effect)
