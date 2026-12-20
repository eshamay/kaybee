"""Scoped names, documented observation lineage and reviewed byte ranges."""

from collections import defaultdict
import json
from unicodedata import normalize

from . import captures, integrity
from .validation import label
from .evidence import Invalid, evidence


def _name(value):
    return normalize("NFC", label(value, "Name").strip().casefold())


def resolve(records, alias, scope=None):
    """Keep every candidate. A scoped pick never settles an unscoped question."""
    key = _name(alias)
    if scope is not None:
        label(scope, "Scope")
    candidates = []
    pick = None
    for record in records.values():
        if scope is not None and record.get("scope") != scope:
            continue
        if record["type"] == "subject":
            if record["id"] == alias:
                return dict(candidates=[record], selected=alias, ambiguous=False)
            if any(_name(name) == key for name in [record["name"], *record["aliases"]]):
                candidates.append(record)
        elif record["type"] == "pick" and scope is not None and _name(record["alias"]) == key:
            pick = record["subject"]
    selected = candidates[0]["id"] if len(candidates) == 1 else pick
    return dict(candidates=candidates, selected=selected,
                ambiguous=len(candidates) > 1 and selected is None)


def _observation(records, identifier):
    record = records.get(label(identifier, "Observation ID"))
    if not record or record["type"] != "observation":
        raise Invalid("Expected an earlier observation")
    return record


def origins(records, ids):
    """Follow stated dependencies only. Equal text says nothing about independence."""
    groups, unknown, derivations = [], [], {}
    by_text = defaultdict(dict)
    for identifier in ids:
        if identifier in derivations:
            continue
        current = _observation(records, identifier)
        cited = current["citation"]["text"]
        chain = []
        while "derived_from" in current:
            chain.append(current["derived_from"])
            current = _observation(records, current["derived_from"])
        derivations[identifier] = chain
        if "group" not in current:
            unknown.append(identifier)
        else:
            group = current["group"]
            if group not in groups:
                groups.append(group)
            # Consider both the requested passage and its declared origin.
            for text in (cited, current["citation"]["text"]):
                by_text[text.encode()][group] = None
    equal = [list(names) for names in by_text.values() if len(names) > 1]
    caution = "Groups are declared. Assess independence separately."
    if equal:
        caution += " Some groups cite identical bytes."
    return dict(groups=groups, unknown=unknown, derivations=derivations,
                equal_bytes=equal, caution=caution)


def _check_span(db, citation):
    if not isinstance(citation, dict):
        raise Invalid("Expected a citation object")
    row = integrity.source(db, citation.get("revision"))
    span = evidence(row["revision"], row["content"], citation.get("start"),
                    citation.get("end"), row["sha256"])
    # Compare canonical JSON too. Python equality alone equates 0 and False.
    if captures.encode(captures.annotate(db, span)) != captures.encode(citation):
        raise Invalid("Citation differs from stored evidence")
    return row


def validate(db, records, change):
    """Check a single change against earlier records, including the current batch."""
    kind = change["type"]
    fields = set(change) - {"id", "type"}
    if kind == "subject":
        if fields != {"scope", "name", "aliases", "description"}:
            raise Invalid("Expected subject scope, name, aliases and description")
        label(change["scope"], "Scope")
        label(change["description"], "Description")
        label(change["name"], "Name")
        if not isinstance(change["aliases"], list):
            raise Invalid("Expected a list of aliases")
        # Exact IDs take priority in resolve, including in unscoped queries.
        # Never let a new ID shadow another subject's name or a reviewed pick.
        identifier = _name(change["id"])
        names = {_name(x) for x in [change["name"], *change["aliases"]]}
        for other in records.values():
            if other["type"] == "subject" and (
                    _name(other["id"]) in names or
                    any(identifier == _name(x) for x in [other["name"], *other["aliases"]])):
                raise Invalid("Subject ID conflicts with another subject's name or alias")
    elif kind == "pick":
        if fields != {"scope", "alias", "subject", "text", "basis"}:
            raise Invalid("Expected pick scope, alias, subject, text and basis")
        for field in fields:
            label(change[field], field)
        matches = resolve(records, change["alias"], change["scope"])
        if not matches["ambiguous"] or change["subject"] not in {
                item["id"] for item in matches["candidates"]}:
            raise Invalid("Choose an unresolved candidate in this scope")
    elif kind == "review":
        if fields != {"scope", "citation"}:
            raise Invalid("Expected review scope and citation")
        label(change["scope"], "Scope")
        _check_span(db, change["citation"])
    elif kind == "observation":
        if fields not in ({"citation"}, {"citation", "group", "basis"},
                          {"citation", "derived_from"}):
            raise Invalid("Expected a citation and optional group with basis or derivation")
        cite = change["citation"]
        row = _check_span(db, cite)
        if any(r["type"] == kind and r["citation"] == cite for r in records.values()):
            raise Invalid("Reuse the existing observation for this span")
        if "group" in change:
            label(change["group"], "Origin group")
            label(change["basis"], "Origin basis")
            if row["derived_from"] is not None:
                raise Invalid("A retelling cannot establish another independent origin")
        if "derived_from" in change:
            parent = _observation(records, change["derived_from"])
            if row["derived_from"] is not None and (
                    parent["citation"]["revision"] != row["derived_from"]):
                raise Invalid("Observation disagrees with receipt derivation")
    else:
        raise Invalid("Unexpected identity change")


def _ranges(segments, reviews):
    """Merge overlaps and subtract from native segments, skipping synthetic separators."""
    inspected = []
    for start, end in sorted(reviews):
        if inspected and start <= inspected[-1][1]:
            inspected[-1][1] = max(inspected[-1][1], end)
        else:
            inspected.append([start, end])
    uninspected = []
    i = 0
    for left, right in segments:
        while i < len(inspected) and inspected[i][0] < right:
            start, end = inspected[i]
            if left < start:
                uninspected.append([left, start])
            left = end
            i += 1
        if left < right:
            uninspected.append([left, right])
    return inspected, uninspected


def coverage(db, records, scope, selected):
    label(scope, "Scope")
    reviews = defaultdict(list)
    for item in records.values():
        if item["type"] == "review" and item["scope"] == scope:
            cite = item["citation"]
            reviews[cite["revision"]].append((cite["start"], cite["end"]))
    revisions = set(selected)
    result = []
    rows = db.execute("""
        SELECT s.revision, length(s.content), c.metadata, first.metadata
        FROM sources s LEFT JOIN captures c USING(revision)
        LEFT JOIN captures first ON first.operation=c.operation AND first.ordinal=0
        ORDER BY s.sequence
    """)
    for revision, length, metadata, batch in rows:
        if revision not in revisions:
            continue
        segments = [(0, length)]
        omissions, batch_omissions = [], []
        if metadata:
            meta = json.loads(metadata)
            segments = [(start, end) for start, end, _ in meta["locations"]]
            omissions = meta["omissions"]
            batch_omissions = json.loads(batch)["batch_omissions"]
        inspected, uninspected = _ranges(segments, reviews[revision])
        result.append(dict(revision=revision, inspected=inspected, uninspected=uninspected,
                           omissions=omissions, batch_omissions=batch_omissions))
    return result
