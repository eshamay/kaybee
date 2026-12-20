"""Repeatable passage and selective review trials. Run as python3 -B -m tests.gallery."""

from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

from kaybee import actions, store
from tests.museum import call, workspace
from tests.test_revisions import START, NOON, END

DATA = Path(__file__).with_suffix(".json").read_bytes()
assert sha256(DATA).hexdigest() == "c3b41f3ea98cfc7a84485c38c7b98cde1c881d34e65d07e84d112107fc5722d5"
FIXTURE = json.loads(DATA)
EARLY = "2026-05-03T23:00:00Z"
LATE = "2026-05-05T23:00:00Z"


def commit(root, key, changes, at, *, owner=False):
    with store.connection(root) as db:
        base = store.metadata(db)["snapshot"]
        digest = actions.propose(db, key, base, changes)["digest"]
    with store.connection(root, write=True) as db, patch("kaybee.actions.datetime") as clock:
        clock.now.return_value = datetime.fromisoformat(at)
        if owner:
            return actions.owner(db, key, base, changes, digest, digest)
        return actions.apply(db, key, base, changes, digest)


def observation(db, receipts, key, *, span=None, **fields):
    receipt = receipts[key]
    start, end = span or (0, receipt["bytes"])
    cite = store.passage(db, receipt["revision"], start, end)["citation"]
    return dict(type="observation", id="o-" + key, citation=cite, **fields)


def claim(key, subject, predicate, text, support, **fields):
    return dict(type="claim", id=key, claim=key, scope="visit", subject=subject,
                predicate=predicate, kind="report", text=text, support=support) | fields


def review(db, receipts):
    rows = [dict(type="subject", id=rid, scope="visit", name=name,
                 aliases=aliases, description=desc)
            for rid, name, aliases, desc in (
                ("exhibit", "North Hall", ["Gallery"], "Exhibit register, museum gallery"),
                ("vessel", "North Hall", [], "Vessel register, ship at Pier 6"),
                ("bowl", "Bowl 7", [], "Bowl in the tour leaflet"),
                ("case", "Case 4", [], "Display case"))]
    opening = observation(db, receipts, "S2", span=(0, 24))
    covered = observation(db, receipts, "S2", span=(25, 46))
    rows.extend([
        dict(opening, id="opening"), covered,
        dict(type="review", id="checked", scope="visit", citation=covered["citation"]),
        observation(db, receipts, "S4", group="leaflet", basis="Original tour advertisement"),
        observation(db, receipts, "S5", derived_from="o-S4"),
        observation(db, receipts, "Copy", derived_from="o-S4"),
        claim("C2", "case", "plan", "The bulletin says the case stays covered.",
              ["o-S2"], context=["opening"], value="covered", single=True,
              effective_from=START, effective_until=END),
        claim("C3", "bowl", "advertised", "The tour advertises a view.",
              ["o-S4"], context=["o-S5", "o-Copy"]),
        claim("bridge", "case", "in", "Is this case in the gallery?", [],
              target="exhibit", kind="proposal"),
        dict(type="issue", id="visit", scope="visit", text="Need a dated visitor observation.",
             affected=["C2", "C3"]),
    ])
    if "S3" in receipts:
        rows.extend([
            observation(db, receipts, "S3"),
            claim("C1", "bowl", "in", "An undated report places the bowl in Case 4.",
                  ["o-S3"], target="case"),
            claim("J1", "bowl", "visibility", "A view is uncertain.", ["C1", "C2"],
                  kind="inference", reason="The case could block a view if placement holds.",
                  counter=["C3"]),
        ])
    else:
        rows.append(dict(type="issue", id="placement", scope="visit",
                         text="Missing a placement observation.", affected=["C2"]))
    return rows


def build(root, assisted, branch="base"):
    store.initialize(root, "Exhibit questions")
    receipts = {}
    elapsed, count = 0, 0
    rows = FIXTURE["order"].copy()
    if branch in ("witnesses", "unlinked"):
        rows += FIXTURE["branches"][branch]
    for key, stamp, text in rows:
        if branch == "missing" and key == "S3":
            continue
        opts = {}
        if key == "S2":
            opts.update(effective_from=START, effective_until=END)
        if key in FIXTURE["predecessor"]:
            prior = receipts[FIXTURE["predecessor"][key]]
            opts.update(source_id=prior["source_id"], predecessor=prior["revision"],
                        effective_from=NOON, effective_until=END)
        if key in FIXTURE["derived"]:
            opts["derived_from"] = receipts[FIXTURE["derived"][key]]["revision"]
        with store.connection(root, write=True) as db, patch("kaybee.store.datetime") as clock:
            clock.now.return_value = datetime.fromisoformat(stamp)
            origin = "Notice" if key in ("S2", "S2b") else key
            receipts[key] = store.receive(db, text.encode(), origin, key, store.metadata(db)["snapshot"],
                                          **opts)
            assert store.original(db, receipts[key]["revision"]) == text.encode()
        if not assisted or key not in ("Copy", "S2b", "West"):
            continue
        start = perf_counter()
        with store.connection(root) as db:
            if key == "Copy":
                changes = review(db, receipts)
            elif key == "S2b":
                changes = [observation(db, receipts, key),
                           claim("C2b", "case", "plan", "Uncovering is planned for noon.",
                                 ["o-S2b"], claim="C2", previous="C2", reason="Noon correction",
                                 single=True, value="uncovered", effective_from=NOON,
                                 effective_until=END)]
            else:
                changes = []
                for name, value in [("East", "covered"), ("West", "uncovered")]:
                    changes.extend([observation(db, receipts, name),
                                    claim(name, "case", "observed", f"Witness reports {value}.",
                                          ["o-" + name], value=value, single=True,
                                          effective_from=NOON, effective_until="2026-05-08T19:01Z")])
        commit(root, "review-" + key, changes, stamp[:11] + "22:00:00Z")
        count += len(changes)
        elapsed += perf_counter() - start
    return receipts, count, elapsed


def probe(root, receipts, assisted, question, rewrite, cutoff):
    with store.connection(root) as db:
        base = store.metadata(db)["snapshot"]
    options = ["--history", "--as-of", cutoff, "--base", base]
    if assisted:
        responses = [call(root, "investigate", "--scope", "visit", "--query", question,
                          "--rewrite", rewrite, *options)]
        pages = responses[0]["result"]["passages"].values()
    else:
        responses = [call(root, "search", "--query", q, *options) for q in (question, rewrite)]
        pages = [r["result"] for r in responses]
    assert not any(r["truncated"] for r in responses)
    size = sum(len(json.dumps(r, separators=(",", ":"), ensure_ascii=False).encode()) for r in responses)
    by_rev = {row["revision"]: key for key, row in receipts.items()}
    citations = {hit["citation"]["revision"]: hit["citation"]
                 for page in pages for hit in page["hits"]}
    assert len(citations) <= 12 and size <= 65536
    references = responses[0]["result"].get("references", {})
    extra = [row["citation"] for row in references.values() if "citation" in row]
    if citations:
        with store.connection(root) as db:
            store.check_base(db, base)
            check = store.verify(db, {"claims": [{"claim": question,
                                                  "evidence": [*citations.values(), *extra]}]})
            assert check["verified_citations"] == len(citations) + len(extra)
    return [by_rev[rev] for rev in citations], size


def compare():
    with workspace() as folder:
        for assisted in (False, True):
            root = Path(folder).resolve() / ("assisted" if assisted else "passages")
            receipts, count, elapsed = build(root, assisted)
            print(root.name, count, "extra records", round(elapsed * 1000, 3), "ms extra setup")
            total = 0
            for i, (question, rewrite) in enumerate(FIXTURE["questions"]):
                keys, size = probe(root, receipts, assisted, question, rewrite,
                                   LATE if i == 3 else EARLY)
                total += size
                print(question, keys, size, "bytes")
            print("Six questions", total, "bytes")
            for branch, index, cutoff in (("missing", 2, EARLY),
                                          ("witnesses", 2, "2026-05-08T23:00Z"),
                                          ("unlinked", 3, "2026-05-06T23:00Z")):
                other = root.with_name(root.name + "-" + branch)
                branch_receipts, _, _ = build(other, assisted, branch)
                keys, size = probe(other, branch_receipts, assisted,
                                   *FIXTURE["questions"][index], cutoff)
                print(branch, keys, size, "bytes")


if __name__ == "__main__":
    compare()
