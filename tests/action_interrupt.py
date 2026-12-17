"""Crash a disposable reconciliation writer without running cleanup code."""

import json
import os
from pathlib import Path
import sys

from kaybee import actions, store


def main(folder, base, digest, stage):
    root = Path(folder) / "active"
    if root.parent.parent != Path(__file__).resolve().parents[1]:
        raise ValueError("Expected a recovery fixture")
    changes = json.loads((root.parent / "changes.json").read_bytes())
    with store.connection(root, write=True) as db:
        actions.apply(db, "batch", base, changes, digest)
        if stage == "before":
            os._exit(71)
    if stage == "after":
        os._exit(71)


if __name__ == "__main__":
    main(*sys.argv[1:])
