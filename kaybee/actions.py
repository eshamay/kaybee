"""Append reviewed changes without rewriting evidence or owner text."""

from datetime import datetime, timezone
import json
from uuid import uuid4

from . import captures, history, integrity, store
from .evidence import Invalid, digest as sha256

PROTECTED = {"pick", "decision", "close", "withdraw"}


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


def timestamp(db, now):
    """Don't append a receipt or action behind its prerequisites on clock rollback."""
    for query in ("SELECT received FROM sources ORDER BY sequence DESC LIMIT 1",
                  "SELECT recorded FROM actions ORDER BY sequence DESC LIMIT 1"):
        last = db.execute(query).fetchone()
        if last and history.instant(last[0]) > now:
            raise Invalid("Local clock precedes the last change. Check the clock before retrying")
    return now.isoformat()


def _request(db, key, base, changes):
    store.label(key, "Action key")
    store.label(base, "Snapshot")
    if not isinstance(changes, list) or not 1 <= len(changes) <= 256:
        raise Invalid("Supply an ordered list of 1 to 256 changes")
    routes = set()
    for item in changes:
        if not isinstance(item, dict):
            raise Invalid("Expected a change object")
        kind = store.label(item.get("type"), "Change type")
        store.label(item.get("id"), "Record ID")
        routes.add("owner" if kind in PROTECTED else "draft")
    if len(routes) != 1:
        raise Invalid("Submit owner actions separately from drafts")
    request = dict(kb_id=store.metadata(db)["id"], base=base, key=key,
                   changes=changes, route=routes.pop())
    raw = captures.encode(request).encode()
    if len(raw) > 1024 * 1024:
        raise Invalid("Change request exceeds 1 MiB")
    return dict(request, digest=sha256(raw))


def _links(item):
    for role in ("support", "counter", "context"):
        for ref in item.get(role, []):
            yield item["id"], role, ref
    if "citation" in item:
        yield item["id"], "source", item["citation"]["revision"]
    if "derived_from" in item:
        yield item["id"], "derived_from", item["derived_from"]


def audit(db, feed, count):
    expected = set()
    watermark = 0
    for seq, row in enumerate(db.execute("SELECT * FROM actions ORDER BY sequence"), 1):
        feed(row)
        try:
            changes = json.loads(row["payload"])
            request = _request(db, row["key"], row["base"], changes)
            if (row["sequence"] != seq or not watermark <= row["watermark"] <= count or
                    request["digest"] != row["digest"] or request["route"] != row["route"]):
                raise Invalid("Invalid action history")
            watermark = row["watermark"]
            for item in changes:
                expected.update(_links(item))
        except (TypeError, KeyError, ValueError, RecursionError) as exc:
            raise Invalid("Damaged action history") from exc
    for edge in db.execute("SELECT * FROM dependencies ORDER BY dependent, role, ref"):
        feed(edge)
        if tuple(edge) not in expected:
            raise Invalid("Unexpected dependency")
        expected.remove(tuple(edge))
    if expected:
        raise Invalid("Missing dependency")


def records(db, through=None, as_of=None):
    """Fold an audited snapshot. Never project an event without its input prefix."""
    cutoff = history.instant(as_of) if as_of is not None else None
    if cutoff:
        if through is not None:
            raise Invalid("Choose one knowledge cutoff")
        for seq, received in db.execute("SELECT sequence, received FROM sources ORDER BY sequence"):
            if history.instant(received) > cutoff:
                through = seq - 1
                break
    result = {}
    for row in db.execute("SELECT * FROM actions ORDER BY sequence"):
        if ((through is not None and row["watermark"] > through) or
                (cutoff and history.instant(row["recorded"]) > cutoff)):
            break
        for item in json.loads(row["payload"]):
            result[item["id"]] = item
    return result


def withdrawn(db, through=None, as_of=None):
    return {item["source_id"] for item in records(db, through, as_of).values()
            if item["type"] == "withdraw"}


def exclude_withdrawn(db, selected, through, as_of):
    hidden = withdrawn(db, through, as_of)
    if hidden:
        for rev, source in db.execute("SELECT revision, source_id FROM sources"):
            if source in hidden:
                selected.pop(rev, None)


def _validate(db, changes):
    from . import claims, identity

    seen = records(db)
    for item in changes:
        key, kind = item["id"], item["type"]
        if len(captures.encode(item).encode()) > 60000:
            raise Invalid("Each record must fit within 60000 UTF-8 bytes of compact JSON")
        if key in seen:
            raise Invalid("Record IDs are immutable")
        if kind in {"subject", "observation", "review", "pick"}:
            identity.validate(db, seen, item)
        elif kind == "claim":
            claims.validate(db, seen, item)
        else:
            fields = {"issue": {"scope", "text", "affected"},
                      "decision": {"scope", "text", "basis"},
                      "close": {"scope", "issue", "text", "basis"},
                      "withdraw": {"source_id", "text", "basis"}}
            if kind not in fields or set(item) != fields[kind] | {"id", "type"}:
                raise Invalid("Unknown change type or incorrect fields")
            for name in fields[kind] - {"affected"}:
                store.label(item[name], name)
            if kind == "issue":
                if not isinstance(item["affected"], list):
                    raise Invalid("Expected affected claim revisions")
                for ref in item["affected"]:
                    claim = seen.get(store.label(ref, "Claim revision"), {})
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
        seen[key] = item


def propose(db, key, base, changes):
    integrity.check_records(db, full=True)
    store.check_base(db, base)
    request = _request(db, key, base, changes)
    if db.execute("SELECT 1 FROM actions WHERE key=?", (key,)).fetchone():
        raise Invalid("Action key already used")
    _validate(db, changes)
    return request


def receipt(db, key):
    row = db.execute("SELECT * FROM actions WHERE key=?", (key,)).fetchone()
    if not row:
        raise Invalid("Unknown action key")
    return {k: row[k] for k in row.keys() if k != "payload"}


def _commit(db, key, base, changes, digest, route):
    integrity.check_records(db, full=True)
    # Work only on the copy bound to this digest, even for mutable Python inputs.
    changes = parse(captures.encode(changes).encode())
    request = _request(db, key, base, changes)
    if request["route"] != route or request["digest"] != digest:
        raise Invalid("Wrong action route or proposal digest")
    if db.execute("SELECT 1 FROM actions WHERE key=?", (key,)).fetchone():
        old = receipt(db, key)
        if old["digest"] != digest:
            raise Invalid("Action key already used with different input")
        return dict(old, replayed=True)
    store.check_base(db, base)
    integrity.require_index(db)
    _validate(db, changes)
    token = uuid4().hex
    db.execute("SAVEPOINT reconcile")
    try:
        db.execute("""
            INSERT INTO actions(key, base, route, payload, digest, recorded, watermark, committed_snapshot)
            SELECT ?,?,?,?,?,?,count(*),? FROM sources
        """, (key, base, route, captures.encode(changes), digest,
              timestamp(db, datetime.now(timezone.utc)), token))
        for item in changes:
            db.executemany("INSERT INTO dependencies VALUES (?,?,?)", _links(item))
        db.execute("UPDATE kb SET snapshot=?", (token,))
        store.seal(db)
    except BaseException:
        if db.in_transaction:
            db.execute("ROLLBACK TO reconcile")
        raise
    finally:
        if db.in_transaction:
            db.execute("RELEASE reconcile")
    return dict(receipt(db, key), replayed=False)


def apply(db, key, base, changes, digest):
    return _commit(db, key, base, changes, digest, "draft")


def owner(db, key, base, changes, digest, confirmation):
    if confirmation != digest:
        raise Invalid("Owner confirmation does not match the reviewed digest")
    return _commit(db, key, base, changes, digest, "owner")
