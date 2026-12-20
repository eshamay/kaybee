"""Read-only projections over a single validated snapshot."""

from collections import deque
import json

from . import actions, claims, history, identity, integrity, journal, store
from .evidence import Invalid, display_json
from .validation import digest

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

# Bound scans even when most comparisons produce no finding.
PAIR_LIMIT = 8192


def _page(args, rows):
    start, limit = args.offset, args.limit
    if not 0 <= start < 2**63 - 1 or not 1 <= limit <= 12:
        raise Invalid("Choose a nonnegative offset and a limit of 1 to 12")
    end = start + limit
    return dict(items=rows[start:end], offset=start, total=len(rows), remaining=max(0, len(rows)-end),
                next_offset=end if end < len(rows) else None)


def _impact(db, records, revision):
    # Source revisions and user-chosen record IDs occupy distinct namespaces.
    visible = {}
    for item in records.values():
        for dependent, role, ref in journal.links(item):
            visible.setdefault(ref, []).append((dependent, role))
    queue = deque([(revision, True)])
    found = {}
    while queue:
        ref, source = queue.popleft()
        links = [(rid, role) for rid, role in journal.reverse(db, ref) if rid in records]
        if links != sorted(visible.get(ref, [])):
            raise Invalid("Incomplete or unexpected reverse dependency")
        for rid, role in links:
            if (role == "source") != source or rid in found:
                continue
            found[rid] = dict(id=rid, type=records[rid]["type"], via=ref, role=role)
            queue.append((rid, False))
    return list(found.values())


def _cursor(db, args, position):
    # A consistency check for local paging, never an authorization token.
    meta = store.metadata(db)
    query = [getattr(args, key, None) for key in
             ("operation", "scope", "through", "as_of", "effective_at", "subject", "direction", "depth")]
    binding = ["inquiry-order-1", meta["id"], meta["snapshot"], query, position]
    return ".".join(map(str, position)) + "." + digest(display_json(binding).encode())


def _position(db, args, default):
    cursor = getattr(args, "cursor", None)
    if cursor is None:
        return default
    if not args.base or getattr(args, "offset", 0):
        raise Invalid("Repeat the query with --base and --cursor and omit --offset")
    store.check_base(db, args.base)
    if len(cursor) <= 160 and cursor.isascii():
        parts = cursor.split(".")[:-1]
        if len(parts) == len(default) and all(n.isdecimal() and len(n) <= 19 for n in parts):
            position = tuple(map(int, parts))
            if _cursor(db, args, position) == cursor:
                return position
    raise Invalid("Invalid cursor. Repeat the original query and snapshot or restart")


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
            result.append(dict(type="stale", id=claim["id"], missing=claim["missing"],
                               missing_reasons=claim["missing_reasons"]))
    return result


def _issue_page(db, args, records, projected):
    if not 0 <= args.offset < 2**63 - 1 or not 1 <= args.limit <= 12:
        raise Invalid("Choose a nonnegative offset and a limit of 1 to 12")
    offset, *start = _position(db, args, (args.offset, 0, 0, 1))
    prefix = _issues(records, projected, args.scope)
    items = prefix[offset:offset + args.limit]
    end = offset + len(items)
    more = None
    if end < len(prefix):
        more = (end, 0, 0, 1)
    else:
        # Legacy offsets skip matching results. A cursor resumes at the next
        # pair directly, even across stretches with no matching comparisons.
        skip = max(0, args.offset - len(prefix))
        scanned = 0
        for indices, a, b in claims.candidate_pairs(projected, start):
            if scanned >= PAIR_LIMIT:
                more = (end, *indices)
                break
            if not skip:
                scanned += 1
            flag = claims.compare(a, b)
            if flag is None:
                continue
            if skip:
                skip -= 1
            elif len(items) == args.limit:
                more = (end, *indices)
                break
            else:
                items.append(flag)
                end += 1
        end -= skip
    return dict(items=items, offset=offset, total=None if more else end,
                remaining=None if more else 0, next_offset=end if more and items else None,
                next_cursor=_cursor(db, args, more) if more else None)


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
    if "references" in result and len(display_json(result).encode()) > 64000:
        result.update(truncated=True, omitted_references=len(result.pop("references")),
                      warning="Premise expansion exceeds the byte limit. Follow IDs with record")
    if "claims" in result and len(display_json(result).encode()) > 64000:
        result.update(truncated=True, omitted_claims=len(result.pop("claims")),
                      warning="Expansion exceeds the byte limit. Follow both IDs with record")
    if len(display_json(result).encode()) > 64000:
        # A stale projection can repeat long IDs in three different fields.
        # Keep the immutable record addressable even on a single-item page.
        rows = result.get("assertions", result).get("items", []) + result.get("blocked", [])
        for row in rows:
            if row.get("missing_reasons"):
                reasons = sorted({r for group in row["missing_reasons"].values() for r in group})
                summary = dict(id=row["id"], type=row.get("type", "stale"), stale=True,
                               missing_count=len(row["missing"]), reason_summary=reasons)
                row.clear()
                row.update(summary)
                result.update(truncated=True, warning="Stale details omitted. Follow IDs with record")
    if len(display_json(result).encode()) > 64000:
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
    states = history.standing(db, **cutoff, effective_at=effective)
    projected = {k: v for k, v in claims.project(records, selected, effective, states).items()
                 if v["scope"] == scope}
    if op == "issues":
        page = _issue_page(db, args, records, projected)
        sides = {item[k]: projected[item[k]] for item in page["items"]
                 for k in ("left", "right") if k in item}
        return dict(page, claims=sides, references=_evidence(records, sides.values(), selected),
                    comparison="Exact scope, subject and predicate. Case-sensitive values. "
                               "Only active single-valued claims with possibly overlapping dates. "
                               "Excludes proposals. Different units or value types are incomparable. "
                               "No alias matching or unit conversion.")

    if args.subject is not None:
        subject = records.get(args.subject, {})
        if subject.get("type") != "subject" or subject["scope"] != scope:
            raise Invalid("Use an exact subject ID in this scope. Resolve aliases first")
    if op == "related":
        offset, = _position(db, args, (0,))
        result = claims.related(projected, args.subject, args.direction, args.depth, args.limit,
                                offset=offset, count=False)
        more = result["omitted"]["limit"] is None
        end = offset + len(result["order"])
        return dict(result, offset=offset, total=None if more else end,
                    remaining=None if more else 0,
                    next_cursor=_cursor(db, args, (end,)) if more else None,
                    references=_evidence(records, result["edges"], selected))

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
