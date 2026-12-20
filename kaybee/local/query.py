"""Pinned reads with a direct byte reconstruction alongside indexed retrieval."""

from dataclasses import dataclass
from collections import Counter

from .. import evidence as engine
from ..evidence import context
from ..validation import digest, evidence
from .format import display, fingerprint, hashed, project, require, tokens
from . import store
from .store import Selection, reading

ORDER = "distinct-desc/revision-desc/start-asc/1"
POLICY = "1"
PAGE = 12


@dataclass(frozen=True)
class View:
    selected: Selection
    cutoff: int
    pin: str


def _view(selected, cutoff, events):
    require(type(cutoff) is int and 0 <= cutoff <= len(events), "Unknown cutoff")
    return View(selected, cutoff, hashed("view", selected.kb, selected.instance,
                                         selected.tip, cutoff, POLICY))


def view(selected, cutoff=None):
    with reading(selected) as (_, events):
        return _view(selected, len(events) if cutoff is None else cutoff, events)


def _heads(events):
    return {e.fields["source"]: e.receipt.revision for e in events}


def _standing(event, snap, events):
    source = event.fields["source"]
    rev = event.receipt.revision
    current = _heads(events).get(source) == rev
    return dict(kb=snap.selected.kb, instance=snap.selected.issuer(event.receipt.sequence),
                tip=snap.selected.tip,
                cutoff=snap.cutoff, revision=rev, sequence=event.receipt.sequence,
                source=source, origin=event.fields["origin"], scope=event.fields["scope"],
                eligible=_heads(events[:snap.cutoff]).get(source) == rev,
                current=current, historical=snap.cutoff < len(events),
                warning=None if current else "Superseded", meaning_checked=False,
                observed=event.receipt.observed,
                **{k: event.fields[k] for k in ("predecessor", "acquired", "effective_from",
                                               "effective_until", "derivations", "tier",
                                               "gaps", "limitations")})


def _window(db, rev, ordinal):
    return db.execute("SELECT ordinal,start,end,heading,body FROM windows "
                      "WHERE revision=? AND ordinal=?", (rev, ordinal)).fetchall()


def _direct(events, terms, projections):
    """Count each token once, even when adjacent windows overlap."""
    results = []
    for event in events:
        windows, positions = projections[event.receipt.revision]
        groups = {}
        ordinal = 0
        for _, word, start, end in positions:
            if word not in terms:
                continue
            while windows[ordinal][2] <= start:
                ordinal += 1
            require(windows[ordinal][1] <= start)
            words, last = groups.setdefault(ordinal, (set(), 0))
            words.add(word)
            groups[ordinal] = (words, max(end, last))
        for i, (words, last) in groups.items():
            results.append((len(words), event.receipt.sequence, windows[i][1], i, last))
    return sorted(results, key=lambda r: (-r[0], -r[1], r[2]))


def _page(db, revisions, terms, offset, take):
    """Run the actual indexed ranking and pagination independently of the scan."""
    if not revisions:
        return []
    ids = ",".join("?" for _ in revisions)
    words = ",".join("?" for _ in terms)
    return db.execute(f"""
        WITH matches AS (
            SELECT e.sequence, p.term, p.end,
              (SELECT min(w.ordinal) FROM windows w WHERE w.revision=p.revision
               AND w.start<=p.start AND w.end>p.start) AS anchor, p.revision
            FROM positions p INDEXED BY terms JOIN events e ON p.revision=e.revision
            WHERE e.changed=1 AND e.revision IN ({ids}) AND p.term IN ({words})
        )
        SELECT count(DISTINCT m.term) AS score, m.sequence, w.start, w.ordinal, max(m.end)
        FROM matches m JOIN windows w ON m.revision=w.revision AND m.anchor=w.ordinal
        GROUP BY m.sequence, w.ordinal, w.start
        ORDER BY score DESC, m.sequence DESC, w.start ASC LIMIT ? OFFSET ?
    """, (*revisions, *terms, take, offset)).fetchall()


def search(view, words, cursor=None):
    require(type(words) is str, "Expected literal query")
    terms = engine.literal_terms((t[0] for t in tokens(words)), "Expected 1 to 48 distinct words")
    offset = 0
    if cursor is not None:
        require(type(cursor) is tuple and len(cursor) == 2 and type(cursor[0]) is int)
        offset, pin = cursor
        require(offset > 0 and offset % PAGE == 0 and type(pin) is str
                and pin == hashed("page", view.pin, words, ORDER, offset), "Changed continuation")
    with reading(view.selected) as (db, events):
        require(view == _view(view.selected, view.cutoff, events))
        heads = set(_heads(events[:view.cutoff]).values())
        active = [e for e in events if e.receipt.changed and e.receipt.revision in heads]
        projections = {}
        for event in active:
            rev = event.receipt.revision
            projections[rev] = project(event.fields["raw"])
            direct = [p for p in projections[rev][1] if p[1] in terms]
            require(store._seek(db, rev, terms) == direct)
        expected = _direct(active, terms, projections)
        require(not offset or offset < len(expected), "Invalid page")

        def ranked(terms, skip, take):
            return _page(db, sorted(heads), terms, skip, take)

        def reopen(row):
            score, seq, start, ordinal, last = row
            event = events[seq - 1]
            rev = event.receipt.revision
            window = projections[rev][0][ordinal]
            require(_window(db, rev, ordinal) == [window])
            _, _, end, heading, text = window
            hit = dict(_standing(event, view, events), start=start, end=end,
                       score=score, heading=heading, text=text, display=display(text),
                       incomplete=last > end, match_end=last)
            return event.fields["raw"][start:end], text, hit

        hits, following = engine.search(terms, offset, PAGE, ranked, reopen, expected=expected)
        more = (following, hashed("page", view.pin, words, ORDER, following)) if following else None
        return dict(hits=hits, cursor=more, total=len(expected), truncated=more is not None)


def cite(view, revision, start, end):
    fingerprint(revision)
    with reading(view.selected) as (db, events):
        require(view == _view(view.selected, view.cutoff, events))
        candidates = [e for e in events[:view.cutoff]
                      if e.receipt.changed and e.receipt.revision == revision]
        require(len(candidates) == 1, "Revision unavailable at cutoff")
        event = candidates[0]
        raw = event.fields["raw"]
        source_hash = digest(raw)
        require(db.execute("SELECT raw,sha FROM originals WHERE revision=?", (revision,)).fetchall()
                == [(raw, source_hash)])
        span = evidence(revision, raw, start, end, source_hash)
        require(span["text"].encode() == raw[start:end] and span["sha256"] == digest(raw[start:end]))
        windows, _ = project(raw)
        heading = ""
        for window in windows:
            if window[1] > start:
                break
            require(_window(db, revision, window[0]) == [window])
            heading = window[3]
        result = _standing(event, view, events)
        result.update(span, **context(raw, start, end), heading=heading, byte_match=True,
                      display=display(span["text"]))
        return result


def counts(citations):
    """Count uses of reopened spans. This does not validate caller-supplied quotations."""
    spans = Counter((c["kb"], c["instance"], c["revision"], c["start"], c["end"])
                    for c in citations)
    return {"uses": sum(spans.values()), "distinct_spans": len(spans)}
