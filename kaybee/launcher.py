"""Isolated, read-only previews of a single local KB."""

import json
from pathlib import Path
import sys


READS = ("status", "receipt", "lookup", "validate", "search", "passage", "verify-citations",
         "action", "resolve", "related", "origins", "record", "coverage", "issues", "impact",
         "investigate")
DEFAULT_BYTES = 8192
MIN_BYTES = 512
MAX_BYTES = 65536


def _failure(operation, message, retryable=False, *, cap=DEFAULT_BYTES):
    reply = dict(version=1, operation=operation, error=message, retryable=retryable)
    line = json.dumps(reply, separators=(",", ":"))
    if len(line) + 1 > cap:  # json.dumps escapes non-ASCII by default.
        reply["error"] = "CAPACITY_LIMIT. Increase --preview-bytes for the full diagnostic"
        line = json.dumps(reply, separators=(",", ":"))
    if hasattr(sys.stderr, "buffer"):
        sys.stderr.buffer.write((line + "\n").encode("ascii"))
    else:
        print(line, file=sys.stderr)
    return 1


def _journal_check(path, invalid):
    # Only in the isolated process, before SQLite has any locks on this file.
    # Opening a WAL database even with mode=ro can create sidecars.
    if not path.is_file() or path.is_symlink():
        raise invalid("Expected a regular Kaybee database")
    with path.open("rb") as source:
        header = source.read(20)
    if header[18:20] != b"\x01\x01" or any(
            path.with_name(path.name + suffix).exists() for suffix in ("-wal", "-shm")):
        raise invalid("Unsupported journal mode. Preserve all files and use the original reader")


def _preview(reply, cap):
    from kaybee import candidates
    from kaybee.evidence import Invalid, display_json

    result = reply["result"]
    if reply["operation"] == "search":
        # Preview truncation signals that more hits can be requested.
        reply["truncated"] = result["next_offset"] is not None
    while True:
        payload = (display_json(reply) + "\n").encode("utf-8")
        if len(payload) <= cap:
            return payload
        if (reply["operation"] in {"issues", "related", "investigate"}
                and (result.get("references") or result.get("claims"))):
            # Keep conflict pairs and their continuation intact. Expand
            # individual records at the same snapshot and cutoff.
            field = "references" if result.get("references") else "claims"
            result["omitted_" + field] = len(result.pop(field))
            reply["truncated"] = True
            reply["warnings"].append(f"Open omitted {field} by ID with record at the same snapshot and cutoff.")
            continue
        if reply["operation"] != "search" or len(result["hits"]) <= 1:
            raise Invalid("CAPACITY_LIMIT. Increase --preview-bytes up to 65536 or request "
                          "a smaller page or byte range")
        # Preserve all warnings, standing and references. Resume at the first
        # withheld hit, even if the original query already had more pages.
        if "omitted_hits" not in result:
            reply["warnings"].append("Repeat this search with --offset next_offset and the same --base.")
            result["omitted_hits"] = 0
        reply["truncated"] = True
        result["hits"].pop()
        for hit in result["hits"]:
            hit.pop("duplicate_of", None)
        candidates.duplicates(result["hits"])
        result["omitted_hits"] += 1
        result["remaining"] += 1
        result["next_offset"] = result["offset"] + len(result["hits"])


def main(argv=None):
    if sys.version_info < (3, 11):
        return _failure(None, "Kaybee requires Python 3.11 or newer")
    try:
        import sqlite3
    except ImportError:
        return _failure(None, "Use a Python build with SQLite and FTS5")
    from kaybee import __main__ as cli, store
    from kaybee.evidence import Invalid, physical

    argv = sys.argv[1:] if argv is None else argv
    if argv in (["--help"], ["-h"]):
        print("Read-only compact v1 previews. Start with status --kb /absolute/path\n"
              "Then use OP --kb /absolute/path --kb-id K --base S [--preview-bytes N]\n"
              f"UTF-8 bytes including newline, {MIN_BYTES} to {MAX_BYTES}, default {DEFAULT_BYTES}.\n"
              "Use OP --help for operation flags and --version for reader and schema.\n"
              + " ".join(READS))
        return 0
    if argv == ["--version"]:
        cli.parser(allow_abbrev=False).parse_args(argv)
    if not argv or argv[0] not in READS:
        return _failure(None, "Expected a read-only preview operation. See launcher.py --help")
    op = argv[0]
    cap = DEFAULT_BYTES
    try:
        options = cli.Parser(prog="launcher.py", add_help=False, allow_abbrev=False)
        options.add_argument("--preview-bytes", action="append", type=int)
        try:
            preview, args = options.parse_known_args(argv)
            requested, = preview.preview_bytes or [DEFAULT_BYTES]
            if not MIN_BYTES <= requested <= MAX_BYTES:
                raise ValueError
            cap = requested
        except ValueError:
            raise Invalid(f"Use one --preview-bytes value from {MIN_BYTES} to {MAX_BYTES}") from None
        if preview.preview_bytes and any(flag == "--help" or flag.startswith("-h") for flag in args):
            raise Invalid("Use --help separately from --preview-bytes")
        flags = [arg.partition("=")[0] for arg in args]
        if any(flags.count(name) > 1 for name in ("--kb", "--kb-id", "--base")):
            raise Invalid("Select one KB and one snapshot")
        parsed = cli.parser(allow_abbrev=False).parse_args(args)
        if parsed.operation != op:
            raise Invalid("Expected one read-only operation")
        if op != "status" or parsed.kb_id is not None or parsed.base is not None:
            if not parsed.kb_id or not parsed.base:
                raise Invalid("Use --kb-id and --base from status")
        if not parsed.kb.is_absolute() or (op == "verify-citations" and not parsed.input.is_absolute()):
            raise Invalid("Use absolute physical paths for --kb and --input")
        store.probe()
        if __name__ == "__main__":
            _journal_check(physical(store.location(parsed.kb)), Invalid)
        payload = _preview(cli.run(parsed), cap)
    except (ValueError, OSError, sqlite3.Error, OverflowError, RecursionError) as exc:
        return _failure(op, *cli._error(exc), cap=cap)
    try:
        sys.stdout.buffer.write(payload)
        sys.stdout.buffer.flush()
    except OSError:
        return _failure(op, "Preview delivery failed. Repeat with the same snapshot")
    return 0


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.exit(main())
