"""Owner-side review of transient plain text. No wire entry or persisted approval."""

import json

from . import check, gate, policy, query
from .format import require


_FORMS = frozenset(name + suffix
                   for name in ("visitor", "tutorial", "executive", "engineering")
                   for suffix in ("", "-edit"))


def _authorize(session, pin):
    require(type(session) is gate.Session and type(session.lock) is int
            and session.operation == "check-draft" and not session.maintenance)
    session.recheck("passage", "check-citations", "check-draft")
    protection = session.w.get("protection")
    require(session.pin == pin and session.w["policy"]["audience"] == "synthetic"
            and session.w["hold"] is None and session.state["pending"] is None
            and (protection is None or not protection["dirty"]))


def _current(session):
    selected = session.selected
    events = gate._checked_events(selected)
    return query._view(selected, len(events), events)


def _review(session, pin, approve, form, record):
    # Do not lend the callback a reference to the retained or checked values.
    raw = policy.canonical(record)
    copy = json.loads(raw)
    policy.screen(copy)
    _authorize(session, pin)
    require(approve(form, copy) is True and policy.canonical(copy) == raw,
            "Review withheld or changed")
    _authorize(session, pin)


class Viewer:
    """Create only in a trusted owner process, under a single live draft lock.

    The trusted callback must explicitly accept ('packet', packet) before any
    edits and (form, result) for each exact wording and its support. Show all
    strings as inert data. Approval is separate from structural verification.
    In-process code and callbacks are trusted, with no identity isolation here.
    """

    def __init__(self, session, packet, approve):
        require(callable(approve) and type(packet) is dict)
        pin = packet.get("authority")
        _authorize(session, pin)
        require(packet.get("audience") == session.w["policy"]["audience"])
        trusted = check.retain(_current(session), packet, authority=pin)
        _review(session, pin, approve, "packet", json.loads(trusted.canonical))
        self._session = session
        self._trusted = trusted
        self._approve = approve

    def deliver(self, session, form, draft, mapping, output):
        """Write only to a fresh trusted private binary buffer with getvalue().

        Discard the buffer on any error, including a partial write or expired
        authorization. Only its exact bytes on success have a checked delivery.
        Neither the meaning nor any subsequent display or chat copy is verified.
        """
        require(session is self._session and type(form) is str and form in _FORMS)
        pin = self._trusted.authority
        _authorize(session, pin)
        packet = json.loads(self._trusted.canonical)
        result = check.check_draft(_current(session), packet, draft, mapping,
                                   trusted=self._trusted)
        result.update(form=form, packet=packet)
        _review(session, pin, self._approve, form, result)

        rendered = result["draft"].encode()
        check.confirm_delivery(result, rendered)
        require(output.getvalue() == b"")
        _authorize(session, pin)
        written = output.write(rendered)
        require(type(written) is int and written == len(rendered))
        output.flush()
        check.confirm_delivery(result, output.getvalue())
        _authorize(session, pin)
        return dict(result, delivery_checked=True)
