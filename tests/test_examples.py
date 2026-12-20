"""Replay only reviewed offline walkthroughs, always in disposable directories."""

import ast
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import unittest
from unittest.mock import patch

from kaybee import actions, recovery, store
from tests.museum import ROOT, workspace

# Review every block before changing these pins, including imports and file paths.
# The digest binds block order, language and content. Prose is never executed.
REVIEWED = {
    "usage": "303120fc050a473be9afb149b4ebcd2500d48a99f3c1238291d7d620318c4f74",
    "connectors": "4a6c7fb2cd9613f04405710cebf1e89b00385fe0b82aec491e7a65bb4c744b88",
    "reconciliation": "1507d6a361c4d340f67d6db897cd4eeb824a49cf357ca3bb005beef1b43812a7",
}


def blocks(text):
    return re.findall(r"^```(\w+)\n(.*?)^```$", text, re.MULTILINE | re.DOTALL)


def reviewed(name, text):
    samples = blocks(text)
    if sha256(json.dumps(samples).encode()).hexdigest() != REVIEWED[name]:
        raise ValueError(f"Review changed examples in {name}.md before running them")
    return samples


def guide(name):
    return (ROOT / "docs" / (name + ".md")).read_text(encoding="utf-8")


class Examples(unittest.TestCase):
    def setUp(self):
        tmp = workspace()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.env = dict(os.environ, PYTHONPATH=str(ROOT), TMPDIR=tmp.name)

    def invoke(self, *args):
        return subprocess.check_output([sys.executable, "-B", *args], cwd=ROOT,
                                       env=self.env, timeout=60).decode("utf-8")

    def test_changed_flag_stops_before_replay(self):
        changed = guide("usage").replace("--predecessor", "--old-reference", 1)
        with self.assertRaisesRegex(ValueError, "Review changed examples"):
            reviewed("usage", changed)

    def test_usage(self):
        samples = reviewed("usage", guide("usage"))
        values = {}
        citations = []
        searches = []
        inventories = []
        for language, source in samples:
            if language == "json":
                answer = json.loads(source)
                evidence = answer["claims"][0]["evidence"]
                self.assertEqual(len(evidence), 2)
                for expected, actual in zip(evidence, citations, strict=True):
                    for key in ("start", "end", "text"):
                        self.assertEqual(actual[key], expected[key])
                evidence[:] = citations
                (self.folder / "demo-data/answer.json").write_text(json.dumps(answer),
                                                                   encoding="utf-8")
                continue
            self.assertEqual(language, "sh")
            for line in source.splitlines():
                # Use argv only. Implement the reviewed fixture setup without a shell.
                words = shlex.split(line)
                if words == ["mkdir", "demo-data"]:
                    (self.folder / "demo-data").mkdir()
                    continue
                if words[:2] == ["printf", "%s"]:
                    self.assertEqual(words[3], ">")
                    (self.folder / words[4]).write_bytes(words[2].encode())
                    continue
                self.assertEqual(words[:4], ["python3", "-B", "-m", "kaybee"])
                args = [self.folder / w if w.startswith("demo-data/") else values.get(w, w)
                        for w in words[4:]]
                op = args[0]
                if op not in ("init", "status"):
                    self.assertIn("--base", args)
                response = json.loads(self.invoke("-m", "kaybee", *args))
                result = response["result"]
                if op == "init":
                    values.update(INITIAL=response["snapshot"], ID=response["kb_id"])
                elif op == "status":
                    self.assertEqual(response["snapshot"], values["INITIAL"])
                elif op == "receive":
                    if "REV" not in values:
                        values.update(CURRENT=response["snapshot"], REV=result["revision"],
                                      SOURCE=result["source_id"])
                    else:
                        self.assertEqual(result["predecessor"], values["REV"])
                        values.update(NEXT=response["snapshot"], NEW=result["revision"])
                elif op == "receipt":
                    self.assertEqual(result["revision"], values["REV"])
                elif op == "search":
                    searches.append({h["citation"]["revision"] for h in result["hits"]})
                elif op == "passage":
                    citations.append(result["citation"])
                elif op == "verify-citations":
                    self.assertEqual(result, dict(claims=1, verified_citations=2,
                                                  meaning_checked=False))
                elif op in ("validate", "rebuild", "backup", "restore"):
                    inventories.append(result["inventory"])
                    if op == "backup":
                        values["DIGEST"] = result["sha256"]
                    if op == "restore":
                        self.assertNotEqual(result["restored_snapshot"], values["NEXT"])
                        values["RECOVERED"] = result["restored_snapshot"]
        old, new = values["REV"], values["NEW"]
        self.assertEqual(searches, [{old}, {old}, {new}, {old, new}, {new}])
        self.assertEqual(citations[1], citations[2])
        self.assertEqual(inventories, [inventories[0]] * 5)

    def test_gallery_pins_follow_up_reads(self):
        from tests import gallery

        root = self.folder / "gallery"
        store.initialize(root, "Probe")
        with store.connection(root) as db:
            base = store.metadata(db)["snapshot"]
        for assisted in (False, True):
            with patch.object(gallery, "call", wraps=gallery.call) as calls:
                gallery.probe(root, {}, assisted, "bowl", "covered", gallery.EARLY)
            self.assertEqual(calls.call_count, 1 if assisted else 2)
            for invocation in calls.call_args_list:
                self.assertIn("--base", invocation.args)
                self.assertEqual(invocation.args[invocation.args.index("--base") + 1], base)

    def test_withdrawal_retains_originals(self):
        root = self.folder / "collection"
        saved = self.folder / "backup"
        original = b"Friday hours are tentative.\r\n"
        store.initialize(root, "Retention example")
        with store.connection(root, write=True) as db:
            receipt = store.receive(db, original, "Bulletin", "one", store.metadata(db)["snapshot"])
        revision = receipt["revision"]
        with store.connection(root) as db:
            cite = store.search(db, "Friday", 1, 0)["hits"][0]["citation"]
            base = recovery.copy(db, root, saved)["snapshot"]
        # Exercise the library on this disposable collection only.
        changes = [dict(type="withdraw", id="retire", source_id=receipt["source_id"],
                        text="Remove the hours from search", basis="Schedule retired")]
        with store.connection(root, write=True) as db:
            digest = actions.propose(db, "retire", base, changes)["digest"]
            actions.owner(db, "retire", base, changes, digest, digest)
        with store.connection(root) as db:
            self.assertEqual(store.search(db, "Friday", 1, 0)["hits"], [])
            history = store.search(db, "Friday", 1, 0, history=True)
            self.assertEqual(history["hits"][0]["citation"], cite)
            self.assertEqual(store.original(db, revision), original)
        with store.connection(saved) as db:
            self.assertEqual(store.original(db, revision), original)
        before_receipt = guide("usage").split("python3 -B -m kaybee receive", 1)[0]
        self.assertIn("guaranteed deletion", before_receipt.lower())

    def example(self, name, extra=""):
        samples = reviewed(name, guide(name))
        self.assertTrue(all(lang == "python" for lang, _ in samples))
        script = self.folder / (name + ".py")
        script.write_text("\n".join(code for _, code in samples) + extra, encoding="utf-8")
        return self.invoke(script)

    def test_reconciliation(self):
        results = [ast.literal_eval(line) for line in self.example("reconciliation").splitlines()]
        action, resolved, related, record, origins, impact, issues, coverage, investigation = results
        self.assertEqual(action["key"], "review-1")
        self.assertEqual(resolved["items"][0]["id"], "b7")
        edge, = related["edges"]
        self.assertEqual((edge["subject"], edge["target"]), ("b7", "c4"))
        self.assertEqual(record["record"]["id"], edge["id"])
        self.assertEqual(origins["documented_origins"], 0)
        self.assertIn("location-1", {item["id"] for item in impact["items"]})
        self.assertEqual(issues["items"][0]["id"], "date")
        self.assertEqual(coverage["items"][0]["inspected"], [[0, 20]])
        hit = investigation["passages"]["rewrite"]["hits"][0]
        self.assertIn("Case 4 stays covered.", hit["citation"]["text"])

    def test_connectors(self):
        output = self.example("connectors", """
from pathlib import Path
import json
root = Path(__file__).parent / "connected"
store.initialize(root, "Bulletin")
result = save(root)
with store.connection(root) as db:
    hit = store.search(db, "Friday", 1, 0)["hits"][0]
print(json.dumps([result, hit["citation"]]))
""")
        result, citation = json.loads(output)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(citation["revision"], result["receipts"][0]["revision"])
        self.assertEqual((citation["text"], citation["locator"]), ("Open Friday.", "line 1"))

    def test_readme_and_module_map(self):
        samples = blocks((ROOT / "README.md").read_text(encoding="utf-8"))
        self.assertEqual([line for _, sample in samples for line in sample.splitlines()], [
            "python3 -B tests/museum.py",
            "python3 -B -m unittest discover -s tests -v",
            "python3 -B -m tests.gallery",
            "python3 -B -m kaybee --help",
        ])
        self.assertIn("verify-citations", self.invoke("-m", "kaybee", "--help"))
        code_map = guide("architecture").split("## Code map", 1)[1]
        links = set(re.findall(r"\]\(\.\./((?:kaybee|tests)/\w+\.py)\)", code_map))
        for link in links:
            self.assertTrue((ROOT / link).is_file(), link)
        modules = {p.relative_to(ROOT).as_posix() for p in (ROOT / "kaybee").glob("*.py")
                   if p.name != "__init__.py"}
        self.assertFalse(modules - links, modules - links)
        self.assertIn("tests/museum.py", links)
