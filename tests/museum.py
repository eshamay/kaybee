"""Repeatable synthetic comparison. Run with python3 -B tests/museum.py."""

import hashlib
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory, gettempdir
import time

ROOT = Path(__file__).resolve().parents[1]
PREFIX = "kaybee-test-"
FIXTURES = {
    "S2": b"North Hall opens Friday. Case 4 stays covered.",
    "S3": b"Bowl 7 is in Case 4.",
    "D": b"South Hall opens Monday. The ticket desk closes early.",
}
QUESTIONS = (
    "Does North Hall opening on Friday establish that visitors can see inside Case 4?",
    "Which case might block the view of Bowl 7 on Friday?",
)


def workspace_parent():
    # Resolve the system temporary directory before passing paths to the CLI.
    parent = Path(gettempdir()).resolve(strict=True)
    if parent.is_relative_to(ROOT):
        raise ValueError("Set TMPDIR to a directory outside this checkout")
    return parent


def workspace():
    return TemporaryDirectory(prefix=PREFIX, dir=workspace_parent())


def require_workspace(folder):
    if (folder.parent != workspace_parent() or not folder.name.startswith(PREFIX)
            or folder.resolve(strict=True) != folder):
        raise ValueError("Expected a disposable test workspace")


def call(root, op, *args, fail=False):
    proc = subprocess.run(
        [sys.executable, "-B", "-m", "kaybee", op, "--kb", root, "--json", *args],
        cwd=ROOT, capture_output=True, encoding="utf-8",
    )
    if proc.returncode != int(fail):
        raise AssertionError((proc.args, proc.returncode, proc.stdout, proc.stderr))
    return json.loads(proc.stderr if fail else proc.stdout)


def compare(folder):
    root = folder / "kb"
    files = []
    start = time.perf_counter()
    snapshot = call(root, "init", "--purpose", "Check museum visitor guidance")["snapshot"]
    for name, data in FIXTURES.items():
        fixture = folder / (name + ".txt")
        fixture.write_bytes(data)
        files.append(fixture)
        receipt = call(root, "receive", "--base", snapshot, "--input", fixture,
                       "--origin", name, "--key", name)
        snapshot = receipt["snapshot"]
        print(name, receipt["result"]["source_sha256"])
    print("Setup with four CLI launches (ms)", round(1000 * (time.perf_counter() - start), 2))
    for question, literals in zip(QUESTIONS, (("North Hall",), ("Bowl 7", "Case 4"))):
        print(question)
        # Two literal probes for the second question model following the placement link.
        start = time.perf_counter()
        matches = {}
        for literal in literals:
            for file in files:
                data = file.read_bytes()
                if literal.encode() in data:
                    matches[file.stem] = data.decode()
        print("Literal probes", literals, round(1000 * (time.perf_counter() - start), 3), "ms", matches)
        start = time.perf_counter()
        result = call(root, "search", "--query", question, "--base", snapshot, "--limit", "2")
        elapsed = time.perf_counter() - start
        hits = {h["origin"]: h["citation"]["text"] for h in result["result"]["hits"]}
        print("CLI top two", round(1000 * elapsed, 2), "ms", hits, "more", result["truncated"])
        if not matches.items() <= hits.items():
            raise AssertionError("Missed required evidence")
    return root, snapshot


def replay(folder, root, snapshot):
    # Simulate a new reader with only the KB path. The expected spans live
    # in the test harness, outside the KB and its searchable source files.
    if call(root, "status")["snapshot"] != snapshot:
        raise AssertionError("Unexpected KB snapshot")
    citations = []
    for origin, start, end in [("S2", 0, 24), ("S2", 25, 46), ("S3", 0, 20)]:
        hits = call(root, "search", "--query", "Case 4", "--base", snapshot)["result"]["hits"]
        hit = next(h for h in hits if h["origin"] == origin)
        revision = hit["citation"]["revision"]
        result = call(root, "passage", "--revision", revision, "--bytes", f"{start}:{end}",
                      "--base", snapshot)["result"]
        original = (folder / (origin + ".txt")).read_bytes()
        part = original[start:end]
        expected = {"text": part.decode(), "revision": revision, "start": start, "end": end,
                    "sha256": hashlib.sha256(part).hexdigest(),
                    "source_sha256": hashlib.sha256(original).hexdigest()}
        if result["citation"] != expected or result["origin"] != origin:
            raise AssertionError("Citation differs from fixture")
        citations.append(expected)
        print(origin, start, end, part)
    opening, cover, placement = citations
    # Sample agent-authored answers for the two prompts. The CLI checks bytes only.
    claims = [
        {"claim": "North Hall is scheduled to open Friday.", "evidence": [opening]},
        {"claim": "Case 4 stays covered. Opening alone cannot confirm a visitor saw inside.",
         "evidence": [opening, cover]},
        {"claim": "Case 4 might block the view of Bowl 7 if its reported placement still holds. "
                  "The placement note gives no date.", "evidence": [placement, cover]},
    ]
    answer = folder / "answers.json"
    answer.write_text(json.dumps({"claims": claims}), encoding="utf-8")
    result = call(root, "verify-citations", "--input", answer, "--base", snapshot)["result"]
    print(result)
    return result


if __name__ == "__main__":
    with workspace() as tmp:
        replay(Path(tmp), *compare(Path(tmp)))
