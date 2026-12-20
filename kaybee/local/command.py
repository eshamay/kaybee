"""Owner-side request validation, framing and file selection."""

import json
import re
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
                permissions = (op,)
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


def _selected_fields(session, source, path):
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
        reader="K1/1", mapping="identity", scope="local", tier="supplied",
        acquired=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        effective_from=None, effective_until=None, derivations=(), gaps=(),
        limitations=("Supplied file, applicability unknown",), policy="1", separate=0
    ).items())


if __name__ == "__main__":
    raise SystemExit("Direct requests are unavailable. Use the owner gateway.")
