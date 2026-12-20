"""Bounded machine interface for the local reader."""
from argparse import Namespace
import json
from pathlib import Path
import sqlite3
import sys

from . import integrity
from .validation import Invalid

FIELDS = {
    "capabilities": "",
    "init": "kb purpose",
    "status": "kb kb-id",
    "receive": "kb kb-id base origin input key",
    "receipt": "kb kb-id base key",
    "catalog": "kb kb-id base",
    "search": "kb kb-id base query",
}
LIMITS = dict(source_bytes=16 << 20, reply_bytes=8 << 20, catalog=1024, search=12)


def request(op, argv):
    required = set(FIELDS[op].split())
    optional = {"base"} if op == "status" else set()
    if op in ("catalog", "search"):
        optional.update(("offset", "limit"))
    options = {}
    for flag, value in zip(argv[::2], argv[1::2], strict=True):
        name = flag[2:]
        if (not flag.startswith("--") or name not in required | optional
                or name in options or not value):
            raise Invalid("Unexpected, empty or repeated argument")
        options[name] = value
    if not required <= options.keys():
        raise Invalid("Missing required argument")
    args = Namespace(operation=op, base=None, source_id=None, predecessor=None,
                     effective_from=None, effective_until=None, derived_from=None,
                     through=None, as_of=None, history=False, effective_at=None)
    for name, value in options.items():
        setattr(args, name.replace("-", "_"), Path(value) if name in ("kb", "input") else value)
    if op == "receive":
        args.input_limit = LIMITS["source_bytes"]
    if op in ("catalog", "search"):
        args.limit = int(options.get("limit", LIMITS[op]))
        args.offset = int(options.get("offset", 0))
    return args


def catalog(db, args):
    if not 1 <= args.limit <= LIMITS["catalog"] or not 0 <= args.offset < 2**63 - 1:
        raise Invalid("Invalid catalog page")
    integrity.check_records(db, full=True)
    health = integrity.require_index(db)
    rows = db.execute("""
        SELECT s.sequence, s.receipt_key AS key, length(s.content) AS bytes,
               s.sha256 AS source_sha256, count(p.id) AS passages
        FROM sources s LEFT JOIN passages p ON p.revision=s.revision
        GROUP BY s.sequence ORDER BY s.sequence LIMIT ? OFFSET ?
    """, (args.limit + 1, args.offset)).fetchall()
    return dict(rows=list(map(dict, rows[:args.limit])), offset=args.offset,
                next_offset=args.offset + args.limit if len(rows) > args.limit else None), health


def frame(obj):
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"


def main(argv, run):
    op = None
    try:
        if argv[:1] != ["1"]:
            raise Invalid("Unsupported protocol")
        if len(argv) < 2 or argv[1] not in FIELDS:
            raise Invalid("Unknown operation")
        op = argv[1]
        if sum(len(a.encode()) + 1 for a in argv) > 32768:
            raise Invalid("Arguments too long")
        args = request(op, argv[2:])
        if op == "capabilities":
            reply = dict(version=1, operation=op, result=dict(operations=list(FIELDS), limits=LIMITS))
        else:
            reply = run(args)
            if op in ("init", "status"):
                reply["result"] = dict(purpose=reply["result"]["purpose"])
        data = frame(reply)
        if len(data) > LIMITS["reply_bytes"]:
            raise Invalid("Reply too large. Check status and receipt before retry")
    except (ValueError, OSError, sqlite3.Error, OverflowError) as exc:
        code = getattr(exc, "sqlite_errorcode", 0) & 255
        message = str(exc) if isinstance(exc, Invalid) else "Invalid arguments or local operation failed"
        sys.stderr.buffer.write(frame(dict(version=1, operation=op, error=message,
                                           retryable=code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED))))
        return 1
    sys.stdout.buffer.write(data)
    return 0
