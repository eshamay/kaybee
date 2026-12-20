"""Verified SQLite copies. Never replace or switch an active KB."""

from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
import sqlite3
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from . import actions, integrity, store
from .evidence import Invalid, physical, private_file, read_file


def clock_warnings(db):
    # A destination clock varies by host. Keep it out of the portable manifest.
    warning = actions.clock_warning(db, datetime.now(timezone.utc))
    return [warning] if warning else []


def describe(db, *, primary_only=False, health=None):
    if primary_only:
        inventory = integrity.validate_primary(db)
        if health is not None:
            health.update(integrity.index_health(db))
    else:
        report = integrity.validate(db)
        inventory = report["inventory"]
        if health is not None:
            health.update(report["index"])
    meta = store.metadata(db)
    cutoff = db.execute("SELECT sequence, received FROM sources ORDER BY sequence DESC LIMIT 1").fetchone()
    return {"schema": store.SCHEMA, "kb_id": meta["id"], "snapshot": meta["snapshot"],
            "inventory": inventory, "through": cutoff[0] if cutoff else 0,
            "received": cutoff[1] if cutoff else None}


def checksum(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def recover(root, *, expected_id, base):
    """Explicit SQLite rollback on a stopped, separately preserved working copy only."""
    store.label(expected_id, "Expected KB identity")
    store.label(base, "Expected snapshot")
    path = physical(store.location(root))
    journal = physical(path.with_name(path.name + "-journal"))

    def require_isolated():
        if (physical(path.parent / "manifest.json").exists()
                or any(not physical(p).is_file() or p.stat().st_nlink != 1 for p in (path, journal))
                or not all(os.access(p, os.W_OK) for p in (path, journal, path.parent))):
            raise Invalid("Recovery needs a writable working copy without links and its journal")

    require_isolated()
    try:
        with store.connection(root):
            raise Invalid("SQLite did not request recovery")
    except store.PendingRecovery:
        pass

    def rollback(file):
        # Only SQLite interprets or removes its own journal.
        with closing(sqlite3.connect(file.as_uri() + "?mode=rw", uri=True)) as db:
            db.execute("PRAGMA user_version").fetchone()
        with store.connection(file.parent, expected_id=expected_id) as reader:
            store.check_base(reader, base)
            return describe(reader)

    # A spilled page may contain an uncommitted snapshot. Check the expected
    # identity against the recovered state before touching the selected copy.
    with TemporaryDirectory(prefix="kaybee-rollback-", dir=path.parent.parent) as tmp:
        copies = []
        for src in (path, journal):
            dest = Path(tmp) / src.name
            with src.open("rb") as original, private_file(dest) as candidate:
                shutil.copyfileobj(original, candidate)
            copies.append((src, checksum(dest)))
        expected = rollback(store.location(tmp))
        if any(checksum(physical(src)) != digest for src, digest in copies):
            raise Invalid("Files changed during recovery rehearsal")
    require_isolated()
    actual = rollback(path)
    if actual != expected:
        raise Invalid("Recovered inventory differs from the rehearsal")
    return actual


def copy(db, root, destination, *, restore_digest=None, primary_only=False,
         release=False, source_health=None):
    """Release only a dedicated read transaction, never a caller's writer."""
    original = store.location(root)
    dest = store.location(destination)
    if original.parent in dest.parents:
        raise Invalid("Choose a destination outside the source KB")
    if dest.parent.exists():
        raise FileExistsError("Choose a new copy directory")
    if not db.in_transaction or (release and db.total_changes):
        raise Invalid("Expected a dedicated source read transaction")
    # Exercise the actual publication mechanism on this volume before scanning.
    with TemporaryDirectory(prefix=".link-check-", dir=dest.parent.parent) as tmp:
        test = Path(tmp) / "test"
        with private_file(test):
            pass
        os.link(test, test.with_name("linked"))
    info = describe(db, primary_only=primary_only, health=source_health)
    if primary_only:
        info["kind"] = "primary-only"
    restoring = restore_digest is not None
    if restoring:
        manifest = json.loads(read_file(original.parent / "manifest.json"))
        if manifest != dict(info, sha256=restore_digest) or checksum(original) != restore_digest:
            raise Invalid("Backup digest or manifest mismatch")

    dest.parent.mkdir(mode=0o700)
    scratch = dest.with_name(".copy-" + uuid4().hex)
    # The final database name is absent until verification succeeds. On a
    # crash, inspect the incomplete directory and retry to another fresh path.
    with private_file(scratch):
        pass
    try:
        with closing(sqlite3.connect(scratch.as_uri() + "?mode=rw", uri=True)) as target:
            db.backup(target)
        if release:
            db.rollback()
        with closing(sqlite3.connect(scratch.as_uri() + "?mode=rw", uri=True)) as target:
            target.row_factory = sqlite3.Row
            target.execute("PRAGMA foreign_keys=ON")
            target.execute("BEGIN IMMEDIATE")
            if primary_only:
                integrity.discard_index(target)
            copied = describe(target, primary_only=primary_only)
            if primary_only:
                copied["kind"] = "primary-only"
            if target.execute("PRAGMA user_version").fetchone()[0] != store.SCHEMA or copied != info:
                raise Invalid("Copied database does not match the selected snapshot")
            if restoring:
                # Rotate only the active token and its checks. Receipt IDs and
                # committed snapshots stay unchanged across divergent restores.
                if primary_only:
                    integrity.rebuild(target, info["snapshot"])
                new_token = uuid4().hex
                target.execute("UPDATE kb SET snapshot=?", (new_token,))
                store.seal(target)
            target.commit()
        if restoring:
            with closing(sqlite3.connect(scratch.as_uri() + "?mode=ro", uri=True)) as verified:
                verified.row_factory = sqlite3.Row
                verified.execute("BEGIN")
                expected = dict(info, snapshot=new_token)
                expected.pop("kind", None)
                if describe(verified) != expected:
                    raise Invalid("Restored receipt inventory differs from backup")
            result = dict(info, sha256=restore_digest, restored_snapshot=new_token,
                          restored_sha256=checksum(scratch))
        else:
            result = dict(info, sha256=checksum(scratch))
            with private_file(dest.parent / "manifest.json", "x", encoding="utf-8") as manifest_file:
                json.dump(result, manifest_file, sort_keys=True)
                manifest_file.flush()
                os.fsync(manifest_file.fileno())
                created = os.fstat(manifest_file.fileno())
        try:
            os.link(scratch, dest)
        except OSError:
            # A final collision must never remove another file or an edited manifest.
            if not restoring:
                manifest_path = dest.parent / "manifest.json"
                try:
                    current = manifest_path.lstat()
                    if (os.path.samestat(created, current) and current.st_nlink == 1
                            and current.st_mtime_ns == created.st_mtime_ns
                            and read_file(manifest_path) == json.dumps(result, sort_keys=True).encode()):
                        manifest_path.unlink()
                except (OSError, Invalid):
                    pass
            raise
        return result
    finally:
        scratch.unlink(missing_ok=True)
