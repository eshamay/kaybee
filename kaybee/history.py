"""Project receipt history before matching any query words."""

from datetime import datetime, timezone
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
