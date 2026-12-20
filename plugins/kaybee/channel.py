"""Thin client for a single owner-approved request on a connected local stream."""

from hashlib import sha256
import json
import os
import re
import socket
import struct
import sys
import time


def _check(condition):
    if not condition:
        raise ValueError("Response withheld")


def _unique(pairs):
    result = dict(pairs)
    _check(len(result) == len(pairs))
    return result


def _peer(sock, owner_uid):
    _check(sys.platform == "darwin" and sock.family == socket.AF_UNIX
           and sock.type == socket.SOCK_STREAM and type(owner_uid) is int)
    credentials = sock.getsockopt(0, 1, 128)
    _check(len(credentials) == 76 and struct.unpack_from("=II", credentials) == (0, owner_uid))
    pid = sock.getsockopt(0, 2)
    _check(pid > 0)
    return pid


def consume(address, owner_uid, op):
    """Use an owner offer on this one stream. A mismatch abandons the offer."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(5)
        sock.connect(address)
        pid = _peer(sock, owner_uid)
        deadline = time.monotonic() + 5
        offer = bytearray()
        while len(offer) < 80:
            sock.settimeout(max(0, deadline - time.monotonic()))
            part = sock.recv(80 - len(offer))
            _check(part)
            offer.extend(part)
        _check(offer[:16] == op.encode("ascii").ljust(16) and _peer(sock, owner_uid) == pid)
        return request(sock, owner_uid, offer[16:].decode("ascii"))


def request(sock, owner_uid, handle):
    """Take ownership of the socket. Never retry an interrupted operation."""
    with sock:
        # Darwin peers are no longer queryable after EOF. Authenticate
        # before releasing the handle and retain this single connection.
        identity = os.fstat(sock.fileno())
        _peer(sock, owner_uid)
        _check(type(handle) is str and re.fullmatch("[a-f0-9]{64}", handle))
        sock.settimeout(30)
        sock.sendall(handle.encode("ascii"))
        sock.shutdown(socket.SHUT_WR)
        limit = 4 * 1024 * 1024
        with sock.makefile("rb") as stream:
            data = stream.read(limit + 1)
        _check(len(data) <= limit and data.endswith(b"\n") and data.count(b"\n") == 1)
        frame = json.loads(data.decode("ascii"), object_pairs_hook=_unique)
        _check(type(frame) is dict and set(frame) == {
            "version", "ok", "count", "length", "sha256", "result"})
        _check(frame["ok"] is True and type(frame["result"]) is dict
               and all(type(frame[k]) is int for k in ("version", "count", "length"))
               and frame["version"] == frame["count"] == 1)
        raw = json.dumps(frame["result"], ensure_ascii=False, sort_keys=True,
                         allow_nan=False, separators=(",", ":")).encode()
        _check(frame["length"] == len(raw) and frame["sha256"] == sha256(raw).hexdigest())
        _check(os.path.samestat(identity, os.fstat(sock.fileno())))
        return frame
