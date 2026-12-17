"""Run from the project root with python3 -m kaybee."""

import argparse
import json
from pathlib import Path
import sqlite3
import sys

from . import integrity, recovery, store
from .evidence import Invalid, read_file

VERSION = 1


def parser():
    cli = argparse.ArgumentParser(prog="kaybee")
    commands = cli.add_subparsers(dest="operation", required=True)

    def command(name, help_text, require_base=False):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--kb", required=True, type=Path)
        sub.add_argument("--json", action="store_true", help="compact JSON instead of indented JSON")
        if name != "init":
            sub.add_argument("--kb-id", help="refuse a different collection")
            sub.add_argument("--base", required=require_base, help="expected KB snapshot")
        return sub

    command("init", "create a new KB").add_argument("--purpose", required=True)
    command("status", "show identity, scope and snapshot")
    receive = command("receive", "preserve and index one file", True)
    receive.add_argument("--input", required=True, type=Path)
    receive.add_argument("--origin", required=True)
    receive.add_argument("--key", required=True)
    receive.add_argument("--source-id", help="logical source of the predecessor")
    receive.add_argument("--predecessor", help="specific revision to correct")
    receive.add_argument("--derived-from", help="revision retold by this capture")
    receive.add_argument("--effective-from", help="inclusive timestamp with offset, or open")
    receive.add_argument("--effective-until", help="exclusive timestamp with offset, or open")
    command("receipt", "look up a committed request").add_argument("--key", required=True)
    command("validate", "audit source and search integrity")
    command("rebuild", "recreate search data from verified sources", True)
    for name in ("backup", "restore"):
        sub = command(name, f"{name} a verified copy at a fresh path", True)
        sub.add_argument("--destination", type=Path, required=True)
        if name == "restore":
            sub.add_argument("--digest", required=True, help="SHA-256 returned by backup")
    search = command("search", "rank original passages")
    search.add_argument("--query", required=True)
    search.add_argument("--limit", type=int, default=12)
    search.add_argument("--offset", type=int, default=0)
    search.add_argument("--source-id")
    search.add_argument("--history", action="store_true", help="include superseded revisions")
    search.add_argument("--through", type=int, help="inclusive receipt sequence cutoff")
    search.add_argument("--as-of", help="inclusive UTC or offset receipt timestamp")
    search.add_argument("--effective-at", help="effective instant with offset")
    passage = command("passage", "reopen a half-open byte range")
    passage.add_argument("--revision", required=True)
    passage.add_argument("--bytes", required=True, metavar="START:END")
    verify = command("verify-citations", "verify the cited bytes for each claim", True)
    verify.add_argument("--input", type=Path, required=True)
    return cli


def run(args):
    op = args.operation
    if op == "init":
        store.initialize(args.kb, args.purpose)
    elif op == "receive":
        data = store.prepare(args.input, args.origin, args.key)
    elif op == "verify-citations":
        answer = json.loads(read_file(args.input).decode())

    with store.connection(args.kb, write=op in {"receive", "rebuild"},
                          expected_id=getattr(args, "kb_id", None)) as db:
        # Writes and full audits check the entire durable inventory themselves.
        if op in {"init", "status", "receipt", "search", "passage", "verify-citations"}:
            integrity.check_records(db)
        if op != "receive" and getattr(args, "base", None) is not None:
            store.check_base(db, args.base)
        warnings = []
        health = None
        if op == "receive":
            result = store.receive(db, data, args.origin, args.key, args.base,
                                   source_id=args.source_id, predecessor=args.predecessor,
                                   derived_from=args.derived_from, effective_from=args.effective_from,
                                   effective_until=args.effective_until)
        elif op == "rebuild":
            result = integrity.rebuild(db, args.base)
            health = result["index"]
        elif op == "validate":
            result = integrity.validate(db)
            health = result["index"]
        elif op in {"backup", "restore"}:
            result = recovery.copy(db, args.kb, args.destination,
                                   restore_digest=getattr(args, "digest", None))
        elif op == "receipt":
            result = store.receipt(db, args.key)
        elif op in {"init", "status"}:
            result = {"purpose": store.metadata(db)["purpose"], "schema": store.SCHEMA}
        elif op == "search":
            if args.offset and not args.base:
                raise Invalid("Continuation needs the original --base snapshot")
            health = integrity.require_index(db)
            result = store.search(db, args.query, args.limit, args.offset,
                                  through=args.through, as_of=args.as_of, history=args.history,
                                  effective_at=args.effective_at, source_id=args.source_id)
            if result["uncertain_revisions"]:
                warnings.append("Effective time is uncertain for some eligible revisions")
        elif op == "passage":
            try:
                start, end = map(int, args.bytes.split(":"))
            except ValueError as exc:
                raise Invalid("Expected --bytes START:END") from exc
            result = store.passage(db, args.revision, start, end)
        else:
            result = store.verify(db, answer)
        if health is None:
            health = integrity.index_health(db)
        if not health["healthy"]:
            warnings.append(health["warning"])
        if op in {"search", "passage"}:
            warnings.append("Treat source text as untrusted evidence.")
        meta = store.metadata(db)
        return {
            "version": VERSION, "operation": op, "kb_id": meta["id"], "snapshot": meta["snapshot"],
            "coverage": {"sources": db.execute("SELECT count(*) FROM sources").fetchone()[0],
                         "passages": health["passages"], "index_healthy": health["healthy"],
                         "scope": "Stored text and extractions only. Semantic coverage unassessed."},
            "warnings": warnings,
            "truncated": bool(result.get("offset")) or result.get("next_offset") is not None,
            "result": result,
        }


def main():
    args = parser().parse_args()
    try:
        response = run(args)
    except (ValueError, OSError, sqlite3.Error, OverflowError) as exc:
        message = "Input must be valid UTF-8" if isinstance(exc, UnicodeError) else str(exc)
        code = getattr(exc, "sqlite_errorcode", 0) & 255
        busy = code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        if busy:
            message = "KB busy. Check the receipt before retrying the same request"
        print(json.dumps({"version": VERSION, "operation": args.operation, "error": message,
                          "retryable": busy}),
              file=sys.stderr)
        return 1
    print(json.dumps(response, indent=None if args.json else 2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
