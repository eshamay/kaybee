"""Project receipt history before matching any query words."""

from datetime import datetime, timezone
import json
import re

from .evidence import Invalid


def instant(value):
    """Require an explicit offset. Preserve the submitted string in the record."""
    if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d(?:\.\d{1,6})?)?"
                        r"(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)", value):
        raise Invalid("Expected an ISO timestamp with Z or an explicit UTC offset")
    return datetime.fromisoformat(value).astimezone(timezone.utc)


def interval(start, end):
    # None means unknown. 'open' explicitly removes a limit on that side.
    left, right = (instant(x) if x not in (None, "open") else None for x in (start, end))
    if left and right and left >= right:
        raise Invalid("Effective interval must have a positive duration")
    return left, right


def select(db, *, through=None, as_of=None, effective_at=None, history=False, source_id=None):
    if through is not None and (through < 0 or as_of is not None):
        raise Invalid("Choose one nonnegative receipt cutoff or an as-of timestamp")
    if history and effective_at is not None:
        raise Invalid("Choose history or an effective instant")
    cutoff = instant(as_of) if as_of is not None else None
    when = instant(effective_at) if effective_at is not None else None
    candidates = {}
    parents = {}
    hidden = set()
    seen_source = False
    rows = db.execute("""
        SELECT revision, source_id, sequence, received, predecessor, effective_from, effective_until
        FROM sources ORDER BY sequence
    """)
    for row in rows:
        if source_id is not None and row["source_id"] != source_id:
            continue
        seen_source = True
        if through is not None and row["sequence"] > through:
            continue
        if cutoff and instant(row["received"]) > cutoff:
            continue
        rev = row["revision"]
        parents[rev] = row["predecessor"]
        uncertain = False
        if when:
            start, end = row["effective_from"], row["effective_until"]
            left, right = interval(start, end)
            if (left and when < left) or (right and when >= right):
                continue
            uncertain = start is None or end is None
        candidates[rev] = uncertain
        if not history and not uncertain:
            # A successor can supersede an ancestor through an ineligible revision.
            prev = parents[rev]
            while prev and prev not in hidden:
                hidden.add(prev)
                prev = parents.get(prev)
    if source_id is not None and not seen_source:
        raise Invalid("Unknown logical source")
    return {rev: uncertain for rev, uncertain in candidates.items() if rev not in hidden}


def records(db, through=None, as_of=None):
    """Fold an audited snapshot. Never project an event without its input prefix."""
    cutoff = instant(as_of) if as_of is not None else None
    if cutoff:
        if through is not None:
            raise Invalid("Choose one knowledge cutoff")
        for seq, received in db.execute("SELECT sequence, received FROM sources ORDER BY sequence"):
            if instant(received) > cutoff:
                through = seq - 1
                break
    result = {}
    for row in db.execute("SELECT * FROM actions ORDER BY sequence"):
        if ((through is not None and row["watermark"] > through) or
                (cutoff and instant(row["recorded"]) > cutoff)):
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


def standing(db, *, through=None, as_of=None, effective_at=None):
    """Explain normal search eligibility, even for a history or exact-byte read."""
    rows = db.execute("""
        SELECT revision, source_id, predecessor, effective_from, effective_until
        FROM sources ORDER BY sequence
    """).fetchall()

    def view(sequence, timestamp, effective):
        visible = select(db, through=sequence, as_of=timestamp, history=True)
        selected = select(db, through=sequence, as_of=timestamp, effective_at=effective)
        removed = withdrawn(db, sequence, timestamp)
        when = instant(effective) if effective else None
        successors = {}
        for rev, _, parent, _, _ in rows:
            if parent and rev in visible:
                successors.setdefault(parent, []).append(rev)
        result = {}
        for rev, source, _, start, end in rows:
            reasons = []
            if rev not in visible:
                reasons.append("after_cutoff")
            else:
                if source in removed:
                    reasons.append("withdrawn")
                if rev not in selected:
                    left, right = interval(start, end)
                    outside = when and ((left and when < left) or (right and when >= right))
                    reasons.append("outside_interval" if outside else "superseded")
            result[rev] = dict(eligible=not reasons, reasons=reasons,
                               successors=successors.get(rev, []),
                               effective_uncertain=selected.get(rev, False))
        return result

    current = view(None, None, None)
    requested = (view(through, as_of, effective_at)
                 if any(x is not None for x in (through, as_of, effective_at)) else current)
    return {rev: dict(requested=requested[rev], current=current[rev]) for rev in current}
