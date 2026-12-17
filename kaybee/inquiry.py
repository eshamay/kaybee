"""Read-only projections over a single validated snapshot."""

from collections import deque
import json

from . import actions, captures, claims, history, identity, integrity, store
from .evidence import Invalid

COMMANDS = {
    "resolve": "list matching subjects and any scoped choice",
    "related": "follow directed claims from a subject ID",
    "origins": "inspect observation derivations",
    "record": "inspect an exact historical record by ID",
    "coverage": "show inspected and uninspected ranges",
    "issues": "list gaps, decisions, conflicts and stale premises",
    "impact": "find dependents of a source revision",
    "investigate": "search passages and inspect scoped assertions",
}


def _page(args, rows):
    start, limit = args.offset, args.limit
    if not 0 <= start < 2**63 - 1 or not 1 <= limit <= 12:
        raise Invalid("Choose a nonnegative offset and a limit of 1 to 12")
    end = start + limit
    return dict(items=rows[start:end], offset=start, total=len(rows),
                next_offset=end if end < len(rows) else None)


def _impact(db, records, revision):
    # Source revisions and user-chosen record IDs occupy distinct namespaces.
    queue = deque([(revision, True)])
    found = {}
    while queue:
        ref, source = queue.popleft()
        for rid, role in db.execute("""
            SELECT dependent, role FROM dependencies WHERE ref=? ORDER BY dependent, role
        """, (ref,)):
            if (role == "source") != source or rid not in records or rid in found:
                continue
            found[rid] = dict(id=rid, type=records[rid]["type"], via=ref, role=role)
            queue.append((rid, False))
    return list(found.values())


def _issues(records, projected, scope):
    closed = {r["issue"]: r["id"] for r in records.values() if r["type"] == "close"}
    result = []
    for row in records.values():
        if row.get("scope") != scope:
            continue
        if row["type"] == "issue":
            result.append(dict(row, closed_by=closed.get(row["id"])))
        elif row["type"] in actions.PROTECTED:
            result.append(row)
    for claim in projected.values():
        if claim["stale"]:
            result.append(dict(type="stale", id=claim["id"], missing=claim["missing"]))
    return result + claims.conflicts(projected)


def _evidence(records, items, selected):
    """Expand exact premises, preserving contrary and context roles."""
    queue = deque(ref for item in items for role in claims.ROLES for ref in item.get(role, []))
    refs = {}
    while queue:
        rid = queue.popleft()
        if rid in refs:
            continue
        row = records[rid]
        if row["type"] == "observation":
            if row["citation"]["revision"] not in selected:
                refs[rid] = {"type": "observation", "excluded": True}
                continue
            if "derived_from" in row:
                queue.append(row["derived_from"])
        else:
            for role in claims.ROLES:
                queue.extend(row.get(role, []))
        refs[rid] = row
    return refs


def read(db, args):
    result = _read(db, args)
    if "references" in result and len(captures.encode(result).encode()) > 64000:
        result.update(truncated=True, omitted_references=len(result.pop("references")),
                      warning="Premise expansion exceeds the byte limit. Follow IDs with record")
    if len(captures.encode(result).encode()) > 64000:
        raise Invalid("Inquiry exceeds the byte limit. Reduce the page, subject set or references")
    return result


def _read(db, args):
    integrity.check_records(db, full=True)
    op = args.operation
    cutoff = dict(through=args.through, as_of=args.as_of)
    effective = getattr(args, "effective_at", None)
    selected = history.select(db, **cutoff, effective_at=effective)
    records = actions.records(db, **cutoff)
    if op == "record":
        if args.id not in records:
            raise Invalid("Unknown record in this view")
        event = next(row for row in db.execute("SELECT * FROM actions")
                     if any(x["id"] == args.id for x in json.loads(row["payload"])))
        return dict(record=records[args.id], historical=True,
                    action={k: event[k] for k in ("key", "recorded", "route")})
    if op == "impact":
        if args.revision not in history.select(db, **cutoff, history=True):
            raise Invalid("Unknown source revision in this view")
        return _page(args, _impact(db, records, args.revision))
    if op == "origins":
        report = identity.origins(records, args.observation)
        return dict(report, documented_origins=len(report["groups"]), historical=True)
    if op == "resolve":
        result = identity.resolve(records, args.alias, args.scope)
        return dict(_page(args, result["candidates"]), selected=result["selected"],
                    ambiguous=result["ambiguous"])

    scope = store.label(args.scope, "Scope")
    actions.exclude_withdrawn(db, selected, **cutoff)
    if op == "coverage":
        integrity.require_index(db)
        return dict(_page(args, identity.coverage(db, records, scope, selected)), scope=scope,
                    eligible_revisions=len(selected), **cutoff, effective_at=effective)
    projected = {k: v for k, v in claims.project(records, selected, effective).items()
                 if v["scope"] == scope}
    if op == "issues":
        page = _page(args, _issues(records, projected, scope))
        sides = {item[k]: projected[item[k]] for item in page["items"]
                 for k in ("left", "right") if k in item}
        return dict(page, claims=sides, references=_evidence(records, sides.values(), selected))

    if args.subject is not None:
        subject = records.get(args.subject, {})
        if subject.get("type") != "subject" or subject["scope"] != scope:
            raise Invalid("Use an exact subject ID in this scope. Resolve aliases first")
    if op == "related":
        result = claims.related(projected, args.subject, args.direction, args.depth, args.limit)
        return dict(result, references=_evidence(records, result["edges"], selected))

    if args.history and effective:
        raise Invalid("Choose history or an effective instant")
    integrity.require_index(db)
    # Unlinked passages may contain the only exception to a scoped claim.
    probes = {}
    for name, query in (("literal", args.query), ("rewrite", args.rewrite)):
        if query is not None:
            probes[name] = store.search(db, query, args.limit, args.offset, **cutoff,
                                        effective_at=effective, history=args.history)
    matches = [r for r in projected.values()
               if args.subject is None or args.subject in (r["subject"], r.get("target"))]
    page = _page(args, matches)
    pending = [p["next_offset"] for p in [page, *probes.values()] if p["next_offset"] is not None]
    return dict(scope=scope, subject=args.subject, passages=probes, assertions=page,
                references=_evidence(records, page["items"], selected),
                offset=args.offset, next_offset=min(pending, default=None),
                exclusions="Passages span the collection. Assertions use exact scope and active "
                           "revisions. Check issues and coverage separately.",
                **cutoff, effective_at=effective)
