"""Append reviewed changes without rewriting evidence or owner text."""

from datetime import datetime, timezone
import json
from uuid import uuid4

from . import captures, claims, history, identity, integrity
from .history import exclude_withdrawn, records, withdrawn
from .journal import PROTECTED, audit, change_bytes, links, request_digest
from .validation import label
from .evidence import Invalid, display_json


def parse(data):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise Invalid("Duplicate JSON field")
        return obj
    try:
        return json.loads(data.decode(), object_pairs_hook=unique)
    except RecursionError as exc:
        raise Invalid("Change nesting is too deep") from exc


def clock_warning(db, now):
    """Report the latest barrier across both histories, in UTC."""
    changes = []
    for kind, query in (
            ("receipt", "SELECT received FROM sources ORDER BY sequence DESC LIMIT 1"),
            ("action", "SELECT recorded FROM actions ORDER BY sequence DESC LIMIT 1")):
        last = db.execute(query).fetchone()
        if last:
            changes.append((history.instant(last[0]), kind))
    if changes:
        when, kind = max(changes)
        if when > now:
            return (f"Local clock precedes the last {kind} at {when.isoformat()}. "
                    "Check the clock or wait until that time before adding receipts or actions.")
    return None


def timestamp(db, now):
    """Don't append a receipt or action behind its prerequisites on clock rollback."""
    warning = clock_warning(db, now)
    if warning:
        raise Invalid(warning)
    return now.isoformat()


def _validate(db, changes):
    seen = records(db)
    for position, item in enumerate(changes, 1):
        key, kind = item["id"], item["type"]
        if len(display_json(item).encode()) > 60000:
            raise Invalid(f"Change {position} exceeds 60000 UTF-8 bytes of compact JSON")
        if key in seen:
            raise Invalid(f"Change {position} reuses an immutable record ID")
        try:
            _validate_fields(db, seen, item, kind)
        except Invalid as exc:
            raise Invalid(f"Change {position} failed field validation. {exc}") from exc
        except (ValueError, OverflowError) as exc:
            raise Invalid(f"Change {position} has an invalid field value") from exc
        seen[key] = item


def _validate_fields(db, seen, item, kind):

    if kind in {"subject", "observation", "review", "pick"}:
        return identity.validate(db, seen, item)
    if kind == "claim":
        return claims.validate(db, seen, item)
    fields = {"issue": {"scope", "text", "affected"},
              "decision": {"scope", "text", "basis"},
              "close": {"scope", "issue", "text", "basis"},
              "withdraw": {"source_id", "text", "basis"}}
    if kind not in fields or set(item) != fields[kind] | {"id", "type"}:
        raise Invalid("Unknown change type or incorrect fields")
    for name in fields[kind] - {"affected"}:
        label(item[name], name)
    if kind == "issue":
        if not isinstance(item["affected"], list):
            raise Invalid("Expected affected claim revisions")
        for ref in item["affected"]:
            claim = seen.get(label(ref, "Claim revision"), {})
            if claim.get("type") != "claim" or claim["scope"] != item["scope"]:
                raise Invalid("Unknown claim revision in issue scope")
    elif kind == "close":
        issue = seen.get(item["issue"], {})
        if (issue.get("type") != "issue" or issue["scope"] != item["scope"] or
                any(x.get("issue") == item["issue"] for x in seen.values())):
            raise Invalid("Expected an open issue in this scope")
    elif kind == "withdraw":
        if (not db.execute("SELECT 1 FROM sources WHERE source_id=?",
                           (item["source_id"],)).fetchone() or
                any(x.get("source_id") == item["source_id"] for x in seen.values())):
            raise Invalid("Expected an active logical source")


USED_KEY = ("Action key already used. Check action --key KEY and retry only the exact "
            "reviewed changes with the original base and digest")


def propose(db, key, base, changes):
    integrity.check_records(db, full=True)
    request = request_digest(db, key, base, changes)
    if db.execute("SELECT 1 FROM actions WHERE key=?", (key,)).fetchone():
        raise Invalid(USED_KEY)
    integrity.check_base(db, base)
    _validate(db, changes)
    health = integrity.index_health(db)
    if not health["healthy"]:
        request["write_blockers"] = [health["warning"]]
    return request


def receipt(db, key):
    row = db.execute("SELECT * FROM actions WHERE key=?", (key,)).fetchone()
    if not row or row["key"] != key:
        raise Invalid("Unknown action key")
    return {k: row[k] for k in row.keys() if k != "payload"}


def _reviewed(db, request, route, digest):
    key = request["key"]
    if db.execute("SELECT 1 FROM actions WHERE key=?", (key,)).fetchone():
        old = receipt(db, key)
        if old["digest"] != digest or request["digest"] != digest or request["route"] != route:
            raise Invalid(USED_KEY)
        return dict(old, replayed=True)
    if request["route"] != route or request["digest"] != digest:
        raise Invalid("Wrong action route or proposal digest")
    integrity.check_base(db, request["base"])
    integrity.require_index(db)
    _validate(db, request["changes"])
    return None


def owner_preview(db, key, base, changes, digest):
    integrity.check_records(db, full=True)
    request = request_digest(db, key, base, changes)
    _reviewed(db, request, "owner", digest)
    return request


def _commit(db, key, base, changes, digest, route):
    integrity.check_records(db, full=True)
    # Work only on the copy bound to this digest, even for mutable Python inputs.
    changes = parse(change_bytes(changes))
    request = request_digest(db, key, base, changes)
    replay = _reviewed(db, request, route, digest)
    if replay:
        return replay
    token = uuid4().hex
    db.execute("SAVEPOINT reconcile")
    try:
        db.execute("""
            INSERT INTO actions(key, base, route, payload, digest, recorded, watermark, committed_snapshot)
            SELECT ?,?,?,?,?,?,count(*),? FROM sources
        """, (key, base, route, captures.encode(changes), digest,
              timestamp(db, datetime.now(timezone.utc)), token))
        for item in changes:
            db.executemany("INSERT INTO dependencies VALUES (?,?,?)", links(item))
        db.execute("UPDATE kb SET snapshot=?", (token,))
        integrity.seal(db)
        result = dict(receipt(db, key), replayed=False)
        db.execute("RELEASE reconcile")
    except BaseException:
        if db.in_transaction:
            try:
                db.execute("ROLLBACK TO reconcile")
                db.execute("RELEASE reconcile")
            except Exception:
                db.rollback()
                raise
        raise
    return result


def apply(db, key, base, changes, digest):
    return _commit(db, key, base, changes, digest, "draft")


def owner(db, key, base, changes, digest, confirmation):
    if confirmation != digest:
        raise Invalid("Owner confirmation does not match the reviewed digest")
    return _commit(db, key, base, changes, digest, "owner")
