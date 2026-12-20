"""Foreground owner service for disposable K1 profiles. No installer or daemon."""

from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
import re
import secrets
import select
import socket
import struct
import sys
from threading import RLock
import time

from ..validation import digest
from . import command, gate, policy
from .format import require


_DENIED = b'{"version":1,"ok":false,"error":"Withheld. Ask the owner to check access and state."}\n'


def _peer(sock):
    """Darwin LOCAL_PEERCRED (xucred v0) and LOCAL_PEERPID on a connected stream."""
    require(sys.platform == "darwin" and sock.family == socket.AF_UNIX
            and sock.type == socket.SOCK_STREAM)
    credentials = sock.getsockopt(0, 1, 128)
    require(len(credentials) == 76)
    version, uid = struct.unpack_from("=II", credentials)
    pid = sock.getsockopt(0, 2)
    require(version == 0 and pid > 0)
    return uid, pid


def _receive(sock):
    deadline = time.monotonic() + 5
    data = bytearray()
    while len(data) <= 64:
        sock.settimeout(max(0, deadline - time.monotonic()))
        chunk = sock.recv(65 - len(data))
        if not chunk:
            break
        data.extend(chunk)
    require(re.fullmatch(rb"[a-f0-9]{64}", data))
    return data.decode("ascii")


@dataclass(frozen=True)
class _Ticket:
    request: bytes
    authority: str
    tip: str | None
    grant: str | None
    expires: int
    generation: int
    peer: int


class Gateway:
    """One explicitly started owner process. Never pass this object to the host.

    The deployment predicate, witness, callbacks and clock are trusted owner
    inputs. In synthetic tests they model external controls. A restart drops
    all outstanding tickets. Recover acknowledgments by new receipt requests.
    """

    def __init__(self, root, witness, vault, peer_uid, deployment, *, clock=time.time_ns):
        require(root.name == ".kaybee-owner" and type(peer_uid) is int and peer_uid >= 0)
        require(witness.directory != vault.directory
                and witness.directory not in vault.directory.parents
                and vault.directory not in witness.directory.parents)
        require(callable(deployment))
        self.root, self.witness, self.vault = root, witness, vault
        self.peer_uid, self.deployment, self.clock = peer_uid, deployment, clock
        self._generation = getattr(deployment, "generation", 0)
        self._lock = RLock()
        self._open = True
        self._tickets = {}

    def owner(self, op, **kwargs):
        """Local maintenance only. Callers must keep the lock through use."""
        return gate.locked(self.root, op, protect=self.vault.backup, witness=self.witness,
                           clock=self.clock, **kwargs)

    def disconnect(self):
        with self._lock:
            self._open = False
            self._tickets.clear()

    def cancel(self, handle):
        """Cancel an unused ticket. False means check for a possible effect."""
        with self._lock:
            return self._tickets.pop(handle, None) is not None

    def freeze(self):
        """Withdraw access persistently. A busy refusal requires owner follow-up."""
        self.disconnect()
        with self.owner("status") as session:
            session.freeze()

    def _connected(self):
        try:
            require(self._open and self.deployment() is True
                    and self._generation == getattr(self.deployment, "generation", 0))
        except Exception:
            self.disconnect()
            raise

    def _permitted(self, session, expires):
        self._connected()
        # Verification itself can outlive a short authorization.
        session._authorize(session.operation)
        acl = session.w["policy"]
        require(acl["channel_peer"] == self.peer_uid and type(expires) is int
                and session.w["floor"] < expires <= acl["expires"])
        return True

    def _issue(self, session, req, expires, grant=None):
        with self._lock:
            session.recheck()
            self._permitted(session, expires)
            handle = secrets.token_hex(32)
            require(handle not in self._tickets)
            self._tickets[handle] = _Ticket(
                policy.canonical(req), digest(policy.canonical(session.w["policy"])),
                session.w["tip"], grant, expires, self._generation, self.peer_uid)
            return handle

    def prepare(self, op, source, pairs, consent, *, expires):
        """Owner only. Consent sees the exact K1 digest. Keep the receipt key locally."""
        require(op in policy.WRITES)
        with self._preparing(op, expires) as session:
            return self._prepare(session, source, pairs, consent, expires)

    def _preparing(self, op, expires):
        # The owner can always report a correction, even when the host
        # is disconnected. Withhold the replacement until after the hold.
        access = None if op == "correct" else lambda s: self._permitted(s, expires)
        return self.owner(op, access=access)

    def _prepare(self, session, source, pairs, consent, expires):
        # grant() records correction notice even on failed admission.
        def approve(request):
            self._permitted(session, expires)
            return consent(request) is True and self._permitted(session, expires)

        def load():
            self._permitted(session, expires)
            return pairs() if callable(pairs) else pairs

        key = session.grant(source, load if session.operation == "correct" else pairs, approve)
        grant = digest(policy.canonical(session.state["grants"][key]))
        req = dict(version=1, op=session.operation, handle=key)
        return self._issue(session, req, expires, grant), key

    def select(self, op, source, path, consent, *, expires):
        """Give the owner the exact bytes and metadata together with the request digest."""
        require(op in ("add", "observe", "correct"))
        selection = None

        def load():
            nonlocal selection
            selected = Path(path)
            policy.screen((source, selected.name))
            gate._physical(selected.parent)
            require(selected in selected.parent.iterdir())
            info = selected.lstat()
            gate._private(info)
            fields = command._selected_fields(session, source, selected)
            after = selected.lstat()
            require(gate._private(after) == gate._identity(info)
                    and after.st_ctime_ns == info.st_ctime_ns)
            selection = fields
            return selection

        with self._preparing(op, expires) as session:
            def review(request):
                return consent(dict(request=request, fields=dict(selection),
                                    instance=session.selected.instance, pin=session.pin))

            return self._prepare(session, source, load, review, expires)

    def authorize(self, request, *, expires):
        """Approve a specific read. Draft packet approval and viewing stay local."""
        req = command._request(policy.canonical(request))
        op = req["op"]
        require(op in {"status", "receipt", "search", "passage", "check-citations"})
        with self.owner(op, access=lambda s: self._permitted(s, expires)) as session:
            require(session.state["pending"] is None)
            if "pin" in req:
                require(req["pin"] == session.pin)
            return self._issue(session, req, expires)

    def serve(self, sock):
        """Own and close one accepted socket. Never send a second frame."""
        return self._serve(sock, None)

    def offer(self, sock, handle):
        """Offer exactly one owner-selected ticket on this accepted connection.

        The client can accept the named operation or close. Only a fresh
        connection challenge crosses the wire. Cancel an unaccepted offer.
        """
        try:
            require(type(handle) is str and re.fullmatch("[0-9a-f]{64}", handle))
            return self._serve(sock, handle)
        finally:
            sock.close()
            if type(handle) is str:
                self.cancel(handle)

    def _serve(self, sock, offered):
        started = False
        with sock:
            try:
                peer = _peer(sock)
                require(peer[0] == self.peer_uid)
                if offered is None:
                    handle = _receive(sock)
                else:
                    with self._lock:
                        self._connected()
                        pending = self._tickets[offered]
                        require(pending.peer == peer[0] and self.clock() < pending.expires)
                        op = command._request(pending.request)["op"]
                    challenge = secrets.token_hex(32)
                    sock.settimeout(5)
                    sock.sendall(op.encode("ascii").ljust(16) + challenge.encode("ascii"))
                    require(_receive(sock) == challenge and _peer(sock) == peer)
                    handle = offered
                sock.settimeout(5)
                with self._lock:
                    ticket = self._tickets.pop(handle)
                    self._connected()
                req = command._request(ticket.request)
                op = req["op"]

                def check(session):
                    require(ticket.peer == self.peer_uid and ticket.generation == self._generation
                            and _peer(sock) == peer)
                    return self._permitted(session, ticket.expires)

                def before_access(session):
                    require(session.w["tip"] == ticket.tip and
                            digest(policy.canonical(session.w["policy"])) == ticket.authority)
                    return check(session)

                with ExitStack() as boundary:
                    def guard(session, key, grant):
                        # Serialize channel revocation with the final write guard.
                        if session.state["pending"] is not None:
                            boundary.enter_context(self._lock)
                        require(key == req["handle"] and ticket.grant == digest(policy.canonical(grant)))
                        return before_access(session)

                    with self.owner(op, guard=guard, access=before_access) as session:
                        require(session.state["pending"] is None)
                        if "handle" in req:
                            if op in policy.WRITES:
                                require(req["handle"] not in session.state["receipts"])
                            result = session.submit(req["handle"])
                            permissions = (op, "receipt")
                        else:
                            result = command._read(session, req, None)
                            permissions = (op,)
                        boundary.close()
                        if offered is not None and "handle" in req:
                            # Receipt lookup is a separate owner decision. Keep
                            # the lookup key out of the host and its transcripts.
                            result = result.copy()
                            if "receipt" in result:
                                result["receipt"] = result["receipt"].copy()
                            result.get("receipt", result).pop("key")
                        remaining = memoryview(command._frame(result))
                        # Never wait for a slow reader with an old authorization.
                        # On a partial send, recheck before releasing more bytes.
                        deadline = time.monotonic() + 5
                        sock.setblocking(False)
                        while remaining:
                            wait = deadline - time.monotonic()
                            require(wait > 0 and select.select([], [sock], [], wait)[1])
                            with self._lock:
                                session.recheck(*permissions)
                                check(session)
                                if "pin" in req:
                                    require(req["pin"] == session.pin)
                                require(time.monotonic() < deadline)
                                started = True
                                sent = sock.send(remaining[:65536])
                                require(sent > 0)
                                remaining = remaining[sent:]
                return 0
            except Exception:
                if not started:
                    try:
                        sock.sendall(_DENIED)
                    except OSError:
                        pass
                return 1
