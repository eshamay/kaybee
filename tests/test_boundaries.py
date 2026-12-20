"""Import order, transaction ownership and external schema 4 observations.

For the archived writer comparison run python3 -B -m tests.test_boundaries ARCHIVES
using the same verified reader directories as tests.test_compatibility.
"""

import ast
from graphlib import CycleError, TopologicalSorter
from importlib import import_module
import json
from pathlib import Path
import subprocess
import sys
import unittest

from tests.museum import ROOT, workspace

MODULES = ("validation", "evidence", "store", "actions", "integrity", "captures", "journal")


def imports(node):
    """Collect import-time dependencies, including imports inside try/if blocks."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return
    if isinstance(node, ast.ImportFrom):
        if node.level == 1:
            if node.module:
                yield node.module.split(".")[0]
            else:
                yield from (alias.name for alias in node.names)
        elif node.module == "kaybee":
            yield from (alias.name for alias in node.names)
        elif node.module and node.module.startswith("kaybee."):
            yield node.module.split(".")[1]
    elif isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name.startswith("kaybee."):
                yield alias.name.split(".")[1]
    for child in ast.iter_child_nodes(node):
        yield from imports(child)


def check_dependencies(package):
    graph = {p.stem: set(imports(ast.parse(p.read_bytes()))) for p in package.glob("*.py")}
    TopologicalSorter(graph).prepare()
    return graph


def compare(reader, root, original, check):
    """Exercise a write and roll it back, then observe from an independent connection."""
    from tests.test_compatibility import check_read, digest, encode, files, inventory

    actions = import_module(reader.__package__ + ".actions")
    integrity = import_module(reader.__package__ + ".integrity")
    meta = original["kb"][0]
    key = "check"
    changes = [dict(type="issue", id="timing", scope="tour", affected=["clarified"],
                    text="Confirm opening time for the café.")]
    request = dict(kb_id=meta["id"], key=key, base=meta["snapshot"], changes=changes, route="draft")
    expected = digest(encode(request).encode())
    initial = files(root)
    with reader.connection(root) as db:
        before = integrity.validate(db)
        check.assertEqual(actions.propose(db, key, meta["snapshot"], changes)["digest"], expected)

    class Stop(Exception):
        pass

    with check.assertRaises(Stop):
        with reader.connection(root, write=True) as db:
            applied = actions.apply(db, key, meta["snapshot"], changes, expected)
            check.assertFalse(applied["replayed"])
            check.assertEqual(actions.receipt(db, key)["digest"], expected)
            check.assertNotEqual(reader.metadata(db)["snapshot"], meta["snapshot"])
            check.assertEqual(inventory(root, 4), original)
            raise Stop
    check.assertEqual(inventory(root, 4), original)
    check.assertEqual(files(root), initial)
    check_read(reader, root, original, check)
    with reader.connection(root) as db:
        check.assertEqual(integrity.validate(db), before)
    return dict(audit=before, proposal=expected)


class Boundaries(unittest.TestCase):
    def test_cycle_control(self):
        with workspace() as tmp:
            package = Path(tmp)
            (package / "captures.py").write_bytes(b"from .evidence import digest\n")
            (package / "evidence.py").write_bytes(b"from kaybee import captures\n")
            with self.assertRaises(CycleError):
                check_dependencies(package)

    def test_import_graph(self):
        graph = check_dependencies(ROOT / "kaybee")
        self.assertTrue(set(MODULES) <= graph.keys())
        self.assertFalse(graph["validation"])

    def test_fresh_imports(self):
        for module in MODULES:
            with self.subTest(first=module):
                child = subprocess.run(
                    [sys.executable, "-B", "-m", "tests.test_boundaries", "--first", module],
                    cwd=ROOT, capture_output=True, timeout=15)
                self.assertEqual(child.returncode, 0, child.stderr)

    def test_transaction_rollback(self):
        from kaybee import store
        from tests.test_compatibility import build

        with workspace() as tmp:
            root = Path(tmp) / "collection"
            compare(store, root, build(store, root, self), self)


def archived(archives):
    from kaybee import store
    from tests.test_compatibility import build, files, load_readers

    check = unittest.TestCase()
    with workspace() as tmp:
        sys.path.insert(0, tmp)
        reader = load_readers(archives, Path(tmp))[-1]
        root = Path(tmp) / "collection"
        original = build(reader, root, check)
        result = compare(reader, root, original, check)
        check.assertEqual(compare(store, root, original, check), result)
        print(json.dumps(dict(result, files=files(root)), sort_keys=True))


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--first" and sys.argv[2] in MODULES:
        if "kaybee" in sys.modules:
            sys.exit("Expected a fresh interpreter without Kaybee imports")
        for name in dict.fromkeys([sys.argv[2], *MODULES]):
            loaded = import_module("kaybee." + name)
            if Path(loaded.__file__).resolve() != ROOT / "kaybee" / (name + ".py"):
                sys.exit("Unexpected module location")
    elif len(sys.argv) == 2:
        archived(Path(sys.argv[1]))
    else:
        sys.exit("Usage: python3 -B -m tests.test_boundaries ARCHIVES")
