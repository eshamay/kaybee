"""Read-only checks of supplied K1 citations and temporary plain-text drafts."""

from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
import json
import re
import unicodedata

from ..validation import Invalid, boundary, digest
from . import query
from .format import fingerprint, name, require, timestamp, tokens
from .store import reading


def _canonical(value):
    try:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False,
                          separators=(",", ":")).encode()
    except (TypeError, ValueError, RecursionError) as exc:
        raise Invalid("Invalid JSON value") from exc


def sha256_json(value):
    return digest(_canonical(value))


def _fields(record, keys):
    require(type(record) is dict and record.keys() == set(keys.split()), "Unexpected fields")


def _array(values, *, required=False):
    require(type(values) is list and (not required or values), "Expected list")
    return values


def _labels(values, *, required=False):
    for value in _array(values, required=required):
        name(value)
    require(len(set(values)) == len(values), "Duplicate label")
    return set(values)


def _index(records, fields):
    result = {}
    for record in _array(records):
        _fields(record, fields)
        key = name(record["id"])
        require(key not in result, "Duplicate identifier")
        result[key] = record
    return result


def _span(index, citations):
    require(type(index) is int and 0 <= index < len(citations), "Unknown citation")
    return citations[index]


def check_citations(view, citations):
    """Return reconstructed citations, including standing at both cutoffs."""
    checked = []
    for item in _array(citations, required=True):
        require(type(item) is dict)
        actual = query.cite(view, item.get("revision"), item.get("start"), item.get("end"))
        # Wire arrays represent K1 tuples. JSON also distinguishes true from 1.
        encoded = _canonical(actual)
        require(_canonical(item) == encoded, "Citation changed")
        checked.append(json.loads(encoded))
    return dict(citations=checked, **query.counts(checked), meaning_checked=False)


def _plain(text):
    require(type(text) is str and all(c in "\t\r\n" or unicodedata.category(c)
            not in ("Cc", "Cf", "Cs") for c in text), "Invalid draft text")


def preview_draft(view, citations, draft, short, caveats, *, pin):
    """Bind both previews to one freshly checked set of current passages.

    Supplied caveats are literal text checks. They cannot establish that the
    author chose all necessary exceptions or represented them faithfully.
    """
    fingerprint(pin)
    checked = check_citations(view, citations)
    require(checked["uses"] == checked["distinct_spans"])
    require(all(c["eligible"] and c["current"] and not c["historical"]
                for c in checked["citations"]))
    _plain(draft)
    _plain(short)
    require(len(short.encode()) < len(draft.encode()))
    for phrase in _labels(caveats, required=True):
        require(next(tokens(phrase), None) is not None)
        # Do not count "no" inside "now" as a preserved qualification.
        literal = re.escape(phrase)
        if phrase[0].isalnum():
            literal = r"(?<!\w)" + literal
        if phrase[-1].isalnum():
            literal += r"(?!\w)"
        require(re.search(literal, draft) and re.search(literal, short))
    result = dict(pin=pin, snapshot=view.pin, cutoff=view.cutoff, draft=draft, short=short,
                  caveats=caveats, reader_reviewed=False, delivery_checked=False,
                  warning="Preview only. Review meaning, exceptions and omissions.",
                  **checked)
    result["preview_sha256"] = sha256_json(result)
    return result


@dataclass(frozen=True)
class _Review:
    view: query.View
    authority: str
    canonical: bytes
    packet_sha256: str
    requirements_sha256: str


def _requirements(packet):
    return _index(packet["requirements"],
                  "id conclusions decisive scope reason counter missing wordings")


def retain(view, packet, *, authority):
    """For a trusted controller after reader review. Never call on a draft request."""
    canonical = _canonical(packet)
    packet = json.loads(canonical)
    _fields(packet, "version kb instance tip cutoff snapshot authority purpose audience "
                    "format scope effective citations exclusions requirements")
    fingerprint(authority)
    selected = view.selected
    require(type(packet["version"]) is int and packet["version"] == 1
            and packet["kb"] == selected.kb and packet["instance"] == selected.instance
            and packet["tip"] == selected.tip and packet["snapshot"] == view.pin
            and type(packet["cutoff"]) is int and packet["cutoff"] == view.cutoff
            and packet["authority"] == authority and packet["purpose"] == selected.purpose
            and packet["format"] == "plain", "Wrong packet")
    name(packet["audience"])
    name(packet["scope"])
    if packet["effective"] is not None:
        timestamp(packet["effective"])
    _labels(packet["exclusions"])
    citations = check_citations(view, packet["citations"])
    require(citations["uses"] == citations["distinct_spans"], "Duplicate selection")
    require(all(not item["historical"] for item in citations["citations"]),
            "Drafting requires the current snapshot")
    for rule in _requirements(packet).values():
        require(type(rule["decisive"]) is bool and rule["scope"] == packet["scope"])
        _labels(rule["conclusions"], required=True)
        _labels(rule["wordings"], required=True)
        name(rule["reason"])
        _labels(rule["missing"])
        for index in _array(rule["counter"]):
            _span(index, packet["citations"])
        require(len(set(rule["counter"])) == len(rule["counter"]))
    return _Review(view, authority, canonical, digest(canonical), sha256_json(packet["requirements"]))


def _rendered(draft, mapping, statements):
    _plain(draft)
    data = draft.encode()
    require(type(mapping["draft_bytes"]) is int and mapping["draft_bytes"] == len(data)
            and mapping["draft_sha256"] == digest(data), "Draft changed")
    position = 0
    rendered = {}
    previous_quote = False
    for part in _array(mapping["ranges"], required=True):
        _fields(part, "start end sha256 statement role")
        start, end = part["start"], part["end"]
        require(type(start) is int and type(end) is int and start == position
                and position < end <= len(data) and boundary(data, end, -1) == end,
                "Invalid draft coverage")
        fragment = data[start:end]
        require(digest(fragment) == part["sha256"], "Changed range")
        text = fragment.decode()
        key, role = part["statement"], part["role"]
        if key is not None:
            require(role is None and type(key) is str and key in statements
                    and key not in rendered and text.strip(), "Invalid statement range")
            is_quote = statements[key]["kind"] == "quote"
            # Even a visible ellipsis can hide a negation. Layout, or punctuation
            # relabelled as a statement, must never separate quoted fragments.
            require(not (previous_quote and is_quote), "Use one contiguous quotation")
            require(is_quote or next(tokens(text), None) is not None, "Missing statement text")
            previous_quote = is_quote
            rendered[key] = text
        elif role == "separator":
            require(all(c in " \r\n\t" for c in text), "Invalid separator")
        elif role == "layout":
            require(all(c in "#|-:>*+[]().,;!?" for c in text), "Invalid layout")
        else:
            require(role == "greeting" and start == 0 and text in ("Hello,", "Hi,"))
        position = end
    require(position == len(data) and rendered and rendered.keys() == statements.keys(),
            "Incomplete draft map")
    return rendered


def _positive(span, packet):
    require(span["eligible"] and span["current"] and span["scope"] == packet["scope"],
            "Ineligible positive premise")
    instant = packet["effective"]
    if instant is not None:
        first, last = span["effective_from"], span["effective_until"]
        require((first is None or first <= instant) and (last is None or instant < last),
                "Outside effective interval")


def _check_origins(view, statements, citations):
    """A current retelling can still depend on a displaced original."""
    derived = set()
    for statement in statements.values():
        for edge in statement["premises"]:
            if edge["role"] in ("support", "basis") and edge["span"] is not None:
                span = citations[edge["span"]]
                if span["derivations"]:
                    derived.add(span["revision"])
    if derived:
        with reading(view.selected) as (_, events):
            heads = {e.fields["source"]: e.receipt.revision for e in events}
            current = set(heads.values())
            # Validated K1 links always point back, so one forward pass suffices.
            for event in events:
                if any(parent not in current for _, parent in event.fields["derivations"]):
                    current.discard(event.receipt.revision)
            require(derived <= current, "Superseded origin")


def _premises(statement, statements, packet, rendered, uses):
    """Resolve all roles, including contrary and contextual dependencies."""
    kind = statement["kind"]
    require(kind in ("quote", "report", "inference", "proposal"), "Unknown kind")
    require(statement["scope"] == packet["scope"] and statement["effective"] == packet["effective"],
            "Changed applicability")
    if kind in ("inference", "proposal") or statement["rationale"] is not None:
        name(statement["rationale"])
    edges, dependencies, counters, positive = set(), set(), set(), []
    for edge in _array(statement["premises"], required=True):
        _fields(edge, "role span statement")
        role, index, key = edge["role"], edge["span"], edge["statement"]
        require(role in ("support", "basis", "counter", "context"), "Unknown premise role")
        if role in ("support", "basis"):
            require(role == ("basis" if kind == "proposal" else "support"))
            positive.append(index)
        if key is None:
            span = _span(index, packet["citations"])
            uses.append(span)
            if role in ("support", "basis"):
                _positive(span, packet)
            if role == "counter":
                counters.add(index)
        else:
            require(index is None and type(key) is str and key in statements,
                    "Unknown statement premise")
            if role in ("support", "basis"):
                require(kind in ("inference", "proposal") and statements[key]["kind"] != "proposal",
                        "Expected a factual premise")
            dependencies.add(key)
        identity = (role, index, key)
        require(identity not in edges, "Duplicate premise")
        edges.add(identity)
    require(positive, "Missing positive premise")
    if kind == "quote":
        require(len(positive) == 1 and packet["citations"][positive[0]]["text"] == rendered,
                "Quotation must match one complete citation")
    return dependencies, counters


def _qualifications(packet, mapping, statements, rendered, counters):
    rules = _requirements(packet)
    outcomes = _index(mapping["qualifications"], "id wording omission")
    require(outcomes.keys() == rules.keys(), "Missing qualification result")
    applicable = {key: set() for key in statements}
    for key, rule in rules.items():
        for target in rule["conclusions"]:
            require(target in statements and set(rule["counter"]) <= counters[target]
                    and set(rule["missing"]) <= set(statements[target]["issues"]),
                    "Missing conclusion, counterevidence or issue")
            applicable[target].add(key)
        wording = outcomes[key]["wording"]
        omission = outcomes[key]["omission"]
        if wording is None:
            require(not rule["decisive"], "Decisive qualification omitted")
            name(omission)
        else:
            require(omission is None and type(wording) is str and wording in rendered
                    and rendered[wording] in rule["wordings"], "Missing approved wording")
    for key, statement in statements.items():
        require(_labels(statement["qualifications"]) == applicable[key],
                "Wrong qualification links")


def check_draft(view, packet, draft, mapping, *, trusted):
    """Verify structure against a separately retained packet. Save nothing."""
    require(type(trusted) is _Review and trusted.view == view
            and _canonical(packet) == trusted.canonical
            and digest(trusted.canonical) == trusted.packet_sha256, "Missing or changed review")
    packet = json.loads(trusted.canonical)
    require(sha256_json(packet["requirements"]) == trusted.requirements_sha256)
    mapping = json.loads(_canonical(mapping))
    _fields(mapping, "packet_sha256 draft_sha256 draft_bytes ranges statements qualifications map_sha256")
    map_sha256 = mapping.pop("map_sha256")
    require(sha256_json(mapping) == map_sha256 and mapping["packet_sha256"] == trusted.packet_sha256,
            "Changed map or packet")
    statements = _index(mapping["statements"],
                        "id kind scope effective premises qualifications issues rationale")
    rendered = _rendered(draft, mapping, statements)
    graph, counters, uses = {}, {}, []
    for key, statement in statements.items():
        _labels(statement["issues"])
        graph[key], counters[key] = _premises(statement, statements, packet, rendered[key], uses)
    try:
        TopologicalSorter(graph).prepare()
    except CycleError:
        raise Invalid("Circular premise") from None
    _qualifications(packet, mapping, statements, rendered, counters)
    checked = check_citations(view, packet["citations"])
    _check_origins(view, statements, checked["citations"])
    return dict(draft=draft, draft_sha256=mapping["draft_sha256"], map_sha256=map_sha256,
                packet_sha256=trusted.packet_sha256, snapshot=view.pin,
                qualifications=mapping["qualifications"], blocked_statements=[],
                statements=mapping["statements"], ranges=mapping["ranges"],
                citations=checked["citations"], **query.counts(uses),
                meaning_checked=False, delivery_checked=False)


def confirm_delivery(result, delivered_bytes):
    """Compare with the controller's original check result before exact display."""
    require(type(delivered_bytes) is bytes and delivered_bytes == result["draft"].encode()
            and digest(delivered_bytes) == result["draft_sha256"], "Rendered text changed")
    return True
