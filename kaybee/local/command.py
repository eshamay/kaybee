"""One JSON request per process. Only the owner API can supply approved inputs."""

import json
from pathlib import Path
import re
import sys
import time

from ..evidence import read_file
from ..validation import digest
from . import check, gate, policy, query
from .format import SOURCE, TOTAL, fingerprint, require

_FIELDS = {
    "status": (),
    "search": ("pin", "words"),
    "passage": ("pin", "revision", "start", "end"),
    "check-citations": ("pin", "citations"),
    "check-draft": ("pin", "packet", "draft", "mapping"),
    "preview-draft": ("pin", "citations", "draft", "short", "caveats"),
    **{op: ("handle",) for op in policy.WRITES | {"receipt"}},
}


def _request(data):
    require(type(data) is bytes and len(data) <= policy.MAX_INPUT)
    req = policy.parse(data)
    require(type(req.get("version")) is int and req["version"] == 1)
    op = req["op"]
    require(type(op) is str and op in _FIELDS)
    required = {"version", "op", *_FIELDS[op]}
    allowed = required.copy()
    if op in ("search", "passage", "check-citations"):
        allowed.add("cutoff")
    if op == "search":
        allowed.add("cursor")
        require(type(req["words"]) is str and len(req["words"].encode()) <= 16384)
    require(required <= req.keys() <= allowed)
    if "pin" in req:
        fingerprint(req["pin"])
    if "handle" in req:
        require(type(req["handle"]) is str and re.fullmatch("[0-9a-f]{32}", req["handle"]))
    if "cutoff" in req:
        require(type(req["cutoff"]) is int)
    if "cursor" in req:
        require(type(req["cursor"]) is list)
    policy.screen(req)
    return req


def _read(session, req, trusted):
    selected = session.selected
    events = gate._checked_events(selected)
    hold = session.w["hold"] is not None
    op = req["op"]
    view = query._view(selected, req.get("cutoff", len(events)), events)
    if op == "status":
        used = events[-1].receipt.received_bytes if events else 0
        protection = session.w.get("protection")
        blocked = protection is not None and protection["dirty"]
        extra = {}
        if protection is not None:
            last = protection["last"]
            extra.update(backup_pending=blocked, last_verified_cutoff=last["cutoff"] if last else None)
        return dict(kb=selected.kb, instance=selected.instance, purpose=selected.purpose,
                    tip=selected.tip, pin=session.pin, snapshot=view.pin, cutoff=view.cutoff,
                    ready=not (hold or blocked), correction_pending=hold, verification="full history",
                    sources=sorted({e.fields["source"] for e in events}),
                    coverage="supplied text only, unreviewed", events_remaining=100-len(events),
                    bytes_remaining=TOTAL-used, ordinary_bytes=max(0, TOTAL-SOURCE-used),
                    ordinary_events=max(0, 99-len(events)), warning=hold or blocked
                    or len(events) >= 80 or used * 5 >= TOTAL * 4, **extra)
    require(req["pin"] == session.pin)
    if hold:
        require("cutoff" in req and op in ("search", "passage", "check-citations"))
    if op == "search":
        cursor = tuple(req["cursor"]) if "cursor" in req else None
        page = query.search(view, req["words"], cursor)
        result = dict(page, pin=session.pin, cutoff=view.cutoff, snapshot=view.pin,
                      scope="literal search of heads at cutoff", absence_proved=False,
                      meaning_checked=False)
    elif op == "passage":
        result = query.cite(view, req["revision"], req["start"], req["end"])
    elif op == "check-citations":
        result = check.check_citations(view, req["citations"])
    elif op == "preview-draft":
        require(session.w["policy"]["audience"] == "trial")
        session.recheck("passage", "check-citations")
        result = check.preview_draft(view, req["citations"], req["draft"],
                                     req["short"], req["caveats"], pin=session.pin)
    else:
        require(op == "check-draft" and trusted is not None
                and trusted.authority == session.pin
                and req["packet"]["audience"] == session.w["policy"]["audience"])
        result = check.check_draft(view, req["packet"], req["draft"], req["mapping"],
                                   trusted=trusted)
    if hold:
        # A cut at the most recent stored event is still historical after notice.
        return dict(historical_only=True, warning="Correction pending. No current standing.",
                    as_recorded=result)
    return result


def _frame(result):
    policy.screen(result)
    payload = policy.canonical(result)
    require(len(payload) <= policy.MAX_OUTPUT)
    envelope = dict(version=1, ok=True, result=result, length=len(payload),
                    sha256=digest(payload), count=1)
    # Encode untrusted strings as data, including markup, C1 and bidi controls.
    text = json.dumps(envelope, ensure_ascii=True, separators=(",", ":"))
    escapes = {ord(c): f"\\u{ord(c):04x}" for c in "<>&()'$\x60*#!~|/[]:"}
    text = re.sub(r'"(?:[^"\\]|\\.)*"', lambda m: m[0].translate(escapes), text)
    data = text.encode("ascii") + b"\n"
    require(len(data) <= policy.MAX_OUTPUT)
    return data


def serve(root, data, send, *, trusted=None, clock=time.time_ns):
    """Keep the guard until the final flush. Never send a second partial frame."""
    started = False
    try:
        req = _request(data)
        op = req["op"]
        with gate.locked(root, op, clock=clock) as session:
            require(session.state["pending"] is None)
            if "handle" in req:
                result = session.submit(req["handle"])
                permissions = (op, "receipt")
            else:
                result = _read(session, req, trusted)
                permissions = ((op, "passage", "check-citations")
                               if op == "preview-draft" else (op,))
            frame = _frame(result)
            session.recheck(*permissions)
            if "pin" in req:
                require(req["pin"] == session.pin)
            started = True
            send(frame)
        return 0
    except Exception:
        if not started:
            send(b'{"version":1,"ok":false,"error":"Withheld. Ask the owner to check access and state."}\n')
        return 1


# Exhibit mode can prepare only these supplied reports. Never accept
# an input path, predecessor, replacement text or consent over the wire.
_BULLETIN = b"North Hall opens Friday. Case 4 stays covered."
_CATALOG = b"Bowl 7 is in Case 4."
_NOON = b"Case 4 opens Friday at noon."
_STEPS = {
    "create": ("create", None, None),
    "bulletin": ("add", "Bulletin", _BULLETIN),
    "catalog": ("add", "Catalog", _CATALOG),
    "correction": ("correct", "Bulletin", _NOON),
}
_GAP = "Undated placement and no observed visit"
_WARNING = "We cannot promise a view of Bowl 7."


def _exhibit(session):
    require(session.purpose == "Exhibit" and session.state["pending"] is None)
    events = gate._checked_events(session.selected)
    expected = list(_STEPS.values())[1:]
    require(len(events) <= len(expected))
    for event, (op, source, raw) in zip(events, expected):
        fields = event.fields
        require((fields["operation"], fields["source"], fields["raw"]) == (op, source, raw)
                and fields["scope"] == "visitor" and fields["origin"] == source)
    return events


def prepare(root, step):
    """Local, explicit operator selection for a short-lived synthetic profile."""
    op, source, raw = _STEPS[step]
    gate._private(root.parent.lstat(), True)
    if step == "create":
        gate.provision(root, "Exhibit", expires=time.time_ns() + 86_400_000_000_000,
                       operations=policy.OPERATIONS, synthetic=True)
    with gate.locked(root, op) as session:
        pairs = None
        predecessor = None
        if op != "create":
            events = _exhibit(session)
            if op == "correct" and len(events) != 2:
                # An out-of-order notice is still a correction. Pass no
                # replacement so the gate records the hold and rejects it.
                session.grant(source, None, lambda _: False)
                require(False)
            require(len(events) == list(_STEPS).index(step) - 1)
            if op == "correct":
                predecessor = events[0].receipt.revision
            pairs = tuple(dict(
                route="local", operation=op, source=source, predecessor=predecessor,
                origin=source, raw=raw, representation="text", reader="K1/1", mapping="identity",
                scope="visitor", tier="supplied", acquired="2026-01-02T00:00:00Z",
                effective_from=None, effective_until=None, derivations=(),
                gaps=("Placement date unknown",) if source == "Catalog" else (),
                limitations=("No observed visit",), policy="1", separate=0).items())

        # Reopening a prepared step recovers its handle, never a second grant.
        for key, grant in session.state["grants"].items():
            if grant["op"] == op and grant["fields"].get("source") == source:
                session._check_grant(key, grant)
                require(grant["base"] == session.selected.tip and
                        dict(gate._pairs(grant["fields"])) == dict(pairs))
                return dict(version=1, op=op, handle=key)
        # This explicit local step selects the entire fixed fixture.
        key = session.grant(source, pairs, lambda _: True)
        return dict(version=1, op=op, handle=key)


def _visitor_packet(session, view):
    events = _exhibit(session)
    require(len(events) in (2, 3) and session.w["hold"] is None)
    spans = [(0, 0, 24), (0, 25, 46)] if len(events) == 2 else [(2, 0, 28)]
    spans.append((1, 0, 20))
    citations = [query.cite(view, events[i].receipt.revision, start, end)
                 for i, start, end in spans]
    access = (["but Case 4 is due to stay covered.", "Case 4 should stay covered."]
              if len(events) == 2 else ["Case 4 is scheduled to open Friday at noon.",
                                        "Case 4 is due to open Friday at noon."])
    rules = [dict(id=key, conclusions=["view"], decisive=True, scope="visitor",
                  reason=reason, counter=[], missing=missing, wordings=wordings)
             for key, reason, missing, wordings in (
                 ("access", "Case access limits visibility", [], access),
                 ("uncertainty", _GAP, [_GAP], [_WARNING]))]
    return dict(version=1, kb=view.selected.kb, instance=view.selected.instance,
                tip=view.selected.tip, cutoff=view.cutoff, snapshot=view.pin,
                authority=session.pin, purpose="Exhibit", audience="synthetic", format="plain",
                scope="visitor", effective=None, citations=citations, exclusions=[],
                requirements=rules)


def _visitor_request(packet, short):
    """Build the byte map anew for each variant. Do not reuse checked ranges."""
    data = bytearray()
    ranges, statements, qualifications = [], [], []

    def part(key, text, *supports):
        raw = text.encode()
        ranges.append(dict(start=len(data), end=len(data) + len(raw), sha256=digest(raw),
                           statement=key, role=None if key else "separator"))
        data.extend(raw)
        if key:
            statements.append(dict(
                id=key, scope="visitor", effective=None, kind="report", rationale=None,
                qualifications=[], issues=[], premises=[
                    dict(role="support", span=i, statement=None) for i in supports]))

    last = len(packet["citations"]) - 1
    if last == 2 and not short:
        part("hall", "North Hall plans to open Friday,", 0)
        part(None, " ")
    part("case", packet["requirements"][0]["wordings"][int(short)], last - 1)
    part(None, "\n")
    part("view", _WARNING, last)
    statements[-1].update(kind="inference", rationale="A plan cannot establish a sighting.",
                          qualifications=["access", "uncertainty"], issues=[_GAP])
    statements[-1]["premises"].append(dict(role="support", statement="case", span=None))
    for rule, key in (("access", "case"), ("uncertainty", "view")):
        qualifications.append(dict(id=rule, wording=key, omission=None))
    mapping = dict(packet_sha256=check.sha256_json(packet), draft_sha256=digest(bytes(data)),
                   draft_bytes=len(data), ranges=ranges, statements=statements,
                   qualifications=qualifications)
    mapping["map_sha256"] = check.sha256_json(mapping)
    return dict(version=1, op="check-draft", pin=packet["authority"], packet=packet,
                draft=data.decode(), mapping=mapping)


def _display(result, rendered, output):
    check.confirm_delivery(result, rendered)
    require(output.write(rendered) == len(rendered))
    output.flush()


def viewer(root, *, review, output):
    """Retain one local packet only while the operator is present."""
    with gate.locked(root, "check-draft") as session:
        view = query.view(session.selected)
        packet = _visitor_packet(session, view)
        policy.screen(packet)
        session.recheck("passage", "check-citations", "check-draft")
        if review:
            require(sys.stdin.isatty() and output.isatty())
            print("Exhibit, cutoff", view.cutoff, "· synthetic evidence")
            for span in packet["citations"]:
                print(span["source"], span["revision"], f'[{span["start"]},{span["end"]})',
                      json.dumps(span["text"]))
            for rule in packet["requirements"]:
                print(rule["reason"], *rule["wordings"], sep="\n  ")
            print("Packet SHA-256", check.sha256_json(packet))
            require(input("Independent reader, type REVIEWED to accept this packet and wording. ")
                    == "REVIEWED")
        trusted = check.retain(view, packet, authority=session.pin)
        for short in (False, True):
            # Reconstruct from the local selection, never a host-supplied packet.
            req = _request(policy.canonical(_visitor_request(packet, short)))
            result = _read(session, req, trusted)
            policy.screen(result)
            session.recheck("passage", "check-citations", "check-draft")
            require(trusted.authority == session.pin)
            if review:
                print("\nShort edit" if short else "\nFull message", result["draft_sha256"],
                      flush=True)
                _display(result, req["draft"].encode(), output)
                print("\nByte match only. Check meaning and omissions.", flush=True)
            else:
                # Exercise the same byte comparison without asserting reader consent.
                check.confirm_delivery(result, req["draft"].encode())
                result["reader_reviewed"] = False
                frame = _frame(result)
                require(output.write(frame) == len(frame))
                output.flush()


def _operator(root, step):
    try:
        require(Path("/private/tmp") in root.parent.parents)
        gate._physical(root.parent)
        gate._private(root.parent.lstat(), True)
        if step in ("preview", "review"):
            viewer(root, review=step == "review", output=sys.stdout.buffer)
        else:
            print(json.dumps(prepare(root, step)))
        return 0
    except Exception:
        print("Exhibit withheld. Check the local selection and last receipt.", file=sys.stderr)
        return 1


def _trial_fields(session, source, path):
    """Read only the operator's selection. Retain its exact bytes, not its path."""
    policy.screen((source, path.name))
    suffix = path.suffix.lower()
    require(suffix in (".txt", ".md", ".markdown"))
    events = gate._checked_events(session.selected)
    head = next((e for e in reversed(events) if e.fields["source"] == source), None)
    require((head is None) == (session.operation == "add"))
    raw = read_file(path, limit=SOURCE)
    return tuple(dict(
        route="local", operation=session.operation, source=source,
        predecessor=head.receipt.revision if head else None, origin=source, raw=raw,
        representation="text" if suffix == ".txt" else "markdown",
        reader="K1/1", mapping="identity", scope="trial", tier="supplied",
        acquired=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        effective_from=None, effective_until=None, derivations=(), gaps=(),
        limitations=("Supplied file, applicability unknown",), policy="1", separate=0
    ).items())


def prepare_trial(root, op, source=None, path=None):
    """Prepare one explicit local action. Only its handle crosses the wire."""
    gate._private(root.parent.lstat(), True)
    require(op in policy.WRITES and root.name == ".kaybee-trial")
    if op == "create":
        require(source is None and path is None)
        gate.provision(root, "Disposable trial", expires=time.time_ns() + 86_400_000_000_000,
                       operations=policy.OPERATIONS, synthetic=False)
    with gate.locked(root, op) as session:
        # Never validate or open a correction file until the hold is durable.
        loader = None if op == "create" else lambda: _trial_fields(session, source, Path(path))
        key = session.grant(source, loader, lambda _: True)
        return dict(version=1, op=op, handle=key)


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--exhibit":
        return _operator(Path.home() / ".kaybee-synthetic", sys.argv[2])

    def send(frame):
        require(sys.stdout.buffer.write(frame) == len(frame))
        sys.stdout.buffer.flush()

    root = Path.home() / ".kaybee-synthetic"
    if sys.argv[1:]:
        if sys.argv[1] != "--trial":
            return 1
        root = Path.home() / ".kaybee-trial"
        if len(sys.argv) > 2:
            try:
                print(json.dumps(prepare_trial(root, *sys.argv[2:])))
                return 0
            except Exception:
                print("Selection withheld. Check the profile, source label, file and limits.",
                      file=sys.stderr)
                return 1
    return serve(root, sys.stdin.buffer.read(policy.MAX_INPUT + 1), send)


if __name__ == "__main__":
    raise SystemExit(main())
