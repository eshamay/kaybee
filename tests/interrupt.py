"""Test worker. Terminate without Python cleanup at a selected boundary."""

import os
from pathlib import Path
import sys
from unittest.mock import patch

from kaybee import integrity, store
from tests.museum import require_workspace


def interrupt(parts):
    yield next(parts)
    os._exit(71)


def main(root, text, base, step):
    root = Path(root)
    require_workspace(root.parent)
    if not (root.parent / "input.txt").samefile(text) or root.name != "active":
        raise ValueError("Expected a recovery test fixture")
    with store.connection(root, write=True) as db:
        if step == "rebuild":
            original = integrity.passages
            with patch.object(integrity, "passages", lambda data: interrupt(original(data))):
                integrity.rebuild(db, base)
        else:
            original = store.passages
            with patch.object(store, "passages", lambda data: interrupt(original(data))
                       if step == "index" else original(data)):
                store.receive(db, Path(text).read_bytes(), "Notice", "lost", base)
            if step == "before":
                os._exit(71)
    if step == "after":
        os._exit(71)


if __name__ == "__main__":
    main(*sys.argv[1:])
