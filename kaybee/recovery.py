"""Verified SQLite copies. Never replace or switch an active KB."""

from contextlib import closing
import hashlib
import json
import os
import sqlite3
from uuid import uuid4

from . import integrity, store
from .evidence import Invalid, read_file


def describe(db):
    report = integrity.validate(db)
    meta = store.metadata(db)
    cutoff = db.execute("SELECT sequence, received FROM sources ORDER BY sequence DESC LIMIT 1").fetchone()
    return {"schema": store.SCHEMA, "kb_id": meta["id"], "snapshot": meta["snapshot"],
            "inventory": report["inventory"], "through": cutoff[0] if cutoff else 0,
            "received": cutoff[1] if cutoff else None}


def checksum(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def copy(db, root, destination, *, restore_digest=None):
    # Caller holds a read transaction throughout validation and online backup.
    info = describe(db)
    original = store.location(root)
    dest = store.location(destination)
    if original.parent in dest.parents:
        raise Invalid("Choose a destination outside the source KB")
    restoring = restore_digest is not None
    if restoring:
        manifest = json.loads(read_file(original.parent / "manifest.json"))
        if manifest != dict(info, sha256=restore_digest) or checksum(original) != restore_digest:
            raise Invalid("Backup digest or manifest mismatch")

    dest.parent.mkdir(mode=0o700)
    scratch = dest.with_name(".copy-" + uuid4().hex)
    # The final database name is absent until verification succeeds. On a
    # crash, inspect the incomplete directory and retry to another fresh path.
    with scratch.open("xb"):
        pass
    try:
        with closing(sqlite3.connect(scratch.as_uri() + "?mode=rw", uri=True)) as target:
            db.backup(target)
        with closing(sqlite3.connect(scratch.as_uri() + "?mode=rw", uri=True)) as target:
            target.row_factory = sqlite3.Row
            target.execute("PRAGMA foreign_keys=ON")
            target.execute("BEGIN IMMEDIATE")
            if target.execute("PRAGMA user_version").fetchone()[0] != store.SCHEMA or describe(target) != info:
                raise Invalid("Copied database does not match the selected snapshot")
            if restoring:
                # Rotate only the active token and its checks. Receipt IDs and
                # committed snapshots stay unchanged across divergent restores.
                new_token = uuid4().hex
                target.execute("UPDATE kb SET snapshot=?", (new_token,))
                store.seal(target)
            target.commit()
        if restoring:
            with closing(sqlite3.connect(scratch.as_uri() + "?mode=ro", uri=True)) as verified:
                verified.row_factory = sqlite3.Row
                verified.execute("BEGIN")
                if describe(verified) != dict(info, snapshot=new_token):
                    raise Invalid("Restored receipt inventory differs from backup")
            result = dict(info, sha256=restore_digest, restored_snapshot=new_token,
                          restored_sha256=checksum(scratch))
        else:
            result = dict(info, sha256=checksum(scratch))
            with (dest.parent / "manifest.json").open("x", encoding="utf-8") as manifest_file:
                json.dump(result, manifest_file, sort_keys=True)
                manifest_file.flush()
                os.fsync(manifest_file.fileno())
        os.link(scratch, dest)
        return result
    finally:
        scratch.unlink(missing_ok=True)
