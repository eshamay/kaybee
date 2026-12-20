"""Qualified assertions, exact premises and bounded directed traversal."""

from collections import defaultdict, deque

from . import history
from .validation import Invalid, label

ROLES = ("support", "counter", "context")
REQUIRED = {"id", "type", "claim", "scope", "subject", "predicate", "text", "kind", "support"}
OPTIONAL = {"target", "value", "unit", "single", "counter", "context", "reason",
            "previous", "effective_from", "effective_until"}


def _bounds(claim):
    return history.interval(claim.get("effective_from"), claim.get("effective_until"))


def _uncertain(claim):
    return claim.get("effective_from") is None or claim.get("effective_until") is None


def validate(db, records, change):
    """Only previously accepted revisions can be premises, including in a batch."""

    if not REQUIRED <= change.keys() <= REQUIRED | OPTIONAL or change["type"] != "claim":
        raise Invalid("Unexpected or missing claim fields")
    for field in change.keys() - {"single", *ROLES}:
        if field in ("effective_from", "effective_until") and change[field] is None:
            continue
        label(change[field], field)
    _bounds(change)
    kind = change["kind"]
    if kind not in ("report", "interpretation", "inference", "proposal"):
        raise Invalid("Unknown claim kind")
    if ("value" in change and "target" in change or "unit" in change and "value" not in change
            or type(change.get("single", False)) is not bool
            or change.get("single") and not {"value", "target"} & change.keys()):
        raise Invalid("Expected one target or value for comparison and units only on values")

    for field in ("subject", "target"):
        if field in change:
            endpoint = records.get(change[field])
            if not endpoint or endpoint["type"] != "subject" or endpoint["scope"] != change["scope"]:
                raise Invalid("Expected an exact subject ID in the claim scope")
    latest = next((r for r in reversed(records.values())
                   if r["type"] == "claim" and r["claim"] == change["claim"]), None)
    if latest is None:
        if "previous" in change:
            raise Invalid("Unknown claim predecessor")
    elif latest["scope"] != change["scope"]:
        raise Invalid("Claim lineage ID already belongs to another scope")
    elif change.get("previous") != latest["id"] or "reason" not in change:
        raise Invalid("Correction requires the latest revision in this scope and a reason")
    elif kind == "proposal" and latest["kind"] != "proposal":
        raise Invalid("Give the proposal a separate claim ID to preserve existing evidence")

    seen, positive = set(), set()
    for role in ROLES:
        refs = change.get(role, [])
        if not isinstance(refs, list):
            raise Invalid("Expected a list of evidence IDs")
        for ref in refs:
            premise = records.get(label(ref, role))
            if not premise or premise["type"] not in ("observation", "claim") or ref in seen:
                raise Invalid("Expected distinct, earlier observations or claim revisions")
            seen.add(ref)
            if premise["type"] == "claim" and premise["scope"] != change["scope"]:
                raise Invalid("Premise scope differs from claim scope")
            if role == "support":
                if premise.get("kind") == "proposal" and kind != "proposal":
                    raise Invalid("A proposal cannot substantiate a claim")
                positive.add(premise["type"])
    if kind != "proposal" and not positive:
        raise Invalid("A claim needs positive support")
    if kind == "report" and "observation" not in positive:
        raise Invalid("A report needs a direct observation")
    if kind == "inference" and ("claim" not in positive or "reason" not in change):
        raise Invalid("An inference needs an exact claim premise and reasoning")


def _active(records, when):
    """A definitely applicable correction hides even non-adjacent ancestors."""
    included, hidden = set(), set()
    for rid, claim in records.items():
        if claim["type"] != "claim":
            continue
        if when:
            left, right = _bounds(claim)
            if left and when < left or right and when >= right:
                continue
        included.add(rid)
        if not when or not _uncertain(claim):
            prev = claim.get("previous")
            while prev and prev not in hidden:
                hidden.add(prev)
                prev = records[prev].get("previous")
    return included - hidden, hidden


def project(records, selected, effective_at=None, standing=None):
    """Fold an ordered knowledge snapshot. Never substitute a newer premise."""
    active, hidden = _active(records, history.instant(effective_at) if effective_at else None)
    projected, stale, uncertain = {}, {}, set()
    for rid, item in records.items():
        if item["type"] == "observation":
            rev = item["citation"]["revision"]
            origin = item.get("derived_from")
            if rev not in selected:
                stale[rid] = (standing[rev]["requested"]["reasons"]
                              if standing is not None else ["excluded_source"])
            elif origin in stale:
                stale[rid] = stale[origin]
            if selected.get(rev) or origin in uncertain:
                uncertain.add(rid)
        elif item["type"] == "claim":
            if rid not in active:
                stale[rid] = ["superseded" if rid in hidden else "outside_interval"]
                continue
            refs = [ref for role in ROLES for ref in item.get(role, [])]
            missing = [ref for ref in refs if ref in stale]
            if missing:
                stale[rid] = sorted({reason for ref in missing for reason in stale[ref]})
            premise_uncertain = not uncertain.isdisjoint(refs)
            if _uncertain(item) or premise_uncertain:
                uncertain.add(rid)
            projected[rid] = dict(item, stale=bool(missing), missing=missing,
                                  missing_reasons={ref: stale[ref] for ref in missing},
                                  premise_time_uncertain=premise_uncertain,
                                  effective_uncertain=rid in uncertain,
                                  traversable=not missing and item["kind"] != "proposal")
    return projected


def compare(a, b):
    """Classify a same-property pair using exact values and half-open intervals."""
    start_a, end_a = _bounds(a)
    start_b, end_b = _bounds(b)
    if start_a and end_b and start_a >= end_b or start_b and end_a and start_b >= end_a:
        return None
    if ("target" in a) != ("target" in b) or a.get("unit") != b.get("unit"):
        flag = "incomparable"
    elif a.get("value", a.get("target")) == b.get("value", b.get("target")):
        return None
    elif _uncertain(a) or _uncertain(b):
        flag = "uncertain"
    else:
        flag = "conflict"
    return {"left": a["id"], "right": b["id"], "type": flag,
            "stale": a["stale"] or b["stale"],
            "premise_time_uncertain": a["premise_time_uncertain"] or b["premise_time_uncertain"]}


def candidate_pairs(projected, start=(0, 0, 1)):
    """Resume at a group and two claim indices in insertion order, including misses."""
    groups = defaultdict(list)
    for claim in projected.values():
        if claim.get("single") and claim["kind"] != "proposal":
            groups[claim["scope"], claim["subject"], claim["predicate"]].append(claim)
    group_index, left, right = start
    for index, group in enumerate(groups.values()):
        if index < group_index:
            continue
        for i in range(left, len(group) - 1):
            for j in range(right if i == left else i + 1, len(group)):
                yield (index, i, j), group[i], group[j]
        left, right = 0, 1


def conflicts(projected):
    """Return all flags for callers that explicitly request the complete list."""
    return [flag for _, a, b in candidate_pairs(projected) if (flag := compare(a, b)) is not None]


def related(projected, subject, direction, depth, limit, *, offset=0, count=True):
    """Replay breadth-first order. Only materialize the requested page."""
    if direction not in ("outgoing", "incoming", "both"):
        raise Invalid("Unknown direction")
    if type(depth) is not int or type(limit) is not int or not 1 <= depth <= 8 or not 1 <= limit <= 100:
        raise Invalid("Choose depth 1 to 8 and limit 1 to 100")
    if type(offset) is not int or offset < 0:
        raise Invalid("Expected a nonnegative traversal offset")
    adjacent = defaultdict(list)
    for edge in projected.values():
        if "target" not in edge:
            continue
        if direction != "incoming":
            adjacent[edge["subject"]].append((edge, "outgoing", edge["target"]))
        if direction != "outgoing":
            adjacent[edge["target"]].append((edge, "incoming", edge["subject"]))

    queue = deque([(subject, 0)])
    visited, seen = {subject}, set()
    edges, blocked, order = [], [], []
    omitted = {"limit": 0, "depth": 0}
    while queue:
        current, distance = queue.popleft()
        for edge, orientation, neighbor in adjacent[current]:
            if edge["id"] in seen:
                continue
            seen.add(edge["id"])
            if distance >= depth:
                omitted["depth"] += 1
                continue
            if edge["traversable"] and neighbor not in visited:
                queue.append((neighbor, distance + 1))
                visited.add(neighbor)
            if offset:
                offset -= 1
                continue
            if len(order) >= limit:
                if not count:
                    return dict(edges=edges, blocked=blocked, order=order, truncated=True,
                                omitted={"limit": None, "depth": None})
                omitted["limit"] += 1
                continue
            order.append(edge["id"])
            if edge["traversable"]:
                edges.append(dict(edge, direction=orientation, hop=distance + 1))
            else:
                blocked.append({"id": edge["id"], "reason": "stale" if edge["stale"] else "proposal",
                                "missing": edge["missing"]})
                if edge["stale"]:
                    blocked[-1]["missing_reasons"] = edge["missing_reasons"]
    return dict(edges=edges, blocked=blocked, order=order,
                truncated=any(omitted.values()), omitted=omitted)
