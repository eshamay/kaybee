# Reconcile evidence in a local collection

**Author:** Codex<br>
**Created:** 2026-12-17<br>
**As of:** 2026-12-18<br>
**Audience:** Collection owners, Researchers, Developers

## Problem

An exhibit register places a bowl in a case. A separate sentence says the case stays covered. **Finding the placement alone cannot establish what a visitor saw.** Kaybee indexes the whole register on receipt. Save individual claims when you need to compare accounts or trace a correction. Ordinary searches and questions leave the collection unchanged.[^1]

## A placement and a gap

Run this Python example from the repository root with Python 3.11 or newer. It creates a temporary schema 4 collection and removes the example data on exit. Keep older databases with their matching readers.

```python
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

with TemporaryDirectory() as folder:
    root = Path(folder).resolve()
    kb = root / "museum"

    def run(command, *args):
        output = subprocess.check_output(
            [sys.executable, "-B", "-m", "kaybee", command, "--kb", kb, *args])
        return json.loads(output)

    initial = run("init", "--purpose", "Check exhibit guidance")
    source = root / "register.txt"
    source.write_bytes(b"Bowl 7 is in Case 4. Case 4 stays covered.")
    receipt = run("receive", "--base", initial["snapshot"], "--key", "register",
                  "--input", source, "--origin", "Exhibit register")
    base = receipt["snapshot"]
    revision = receipt["result"]["revision"]
    passage = run("passage", "--base", base, "--revision", revision, "--bytes", "0:20")
    cite = passage["result"]["citation"]
    assert cite["text"] == "Bowl 7 is in Case 4."
    changes = [
        dict(type="subject", id="b7", scope="tour", name="Bowl 7",
             description="Exhibit", aliases=["Blue bowl"]),
        dict(type="subject", id="c4", scope="tour", name="Case 4",
             description="Display case", aliases=[]),
        dict(type="observation", id="placement", citation=cite),
        dict(type="review", id="check", scope="tour", citation=cite),
        dict(type="claim", id="location-1", claim="location", scope="tour",
             subject="b7", predicate="in", target="c4", kind="report",
             text="The register places Bowl 7 in Case 4.", support=["placement"]),
        dict(type="issue", id="date", scope="tour", affected=["location-1"],
             text="When did someone check the placement?"),
    ]
    path = root / "draft.json"
    path.write_text(json.dumps(changes), encoding="utf-8")
    request = ["--base", base, "--key", "review-1", "--input", path]
    preview = run("propose", *request)["result"]
    assert preview["route"] == "draft" and preview["changes"] == changes
    saved = run("apply", *request, "--digest", preview["digest"])
    pin = ["--base", saved["snapshot"]]
    scope = ["--scope", "tour", *pin]
    print(run("action", *pin, "--key", "review-1")["result"])
    print(run("resolve", *scope, "--alias", "Blue bowl")["result"])
    print(run("related", *scope, "--subject", "b7", "--direction", "outgoing")["result"])
    print(run("record", *pin, "--id", "location-1")["result"])
    print(run("origins", *pin, "--observation", "placement")["result"])
    print(run("impact", *pin, "--revision", revision)["result"])
    print(run("issues", *scope)["result"])
    print(run("coverage", *scope)["result"])
    print(run("investigate", *scope, "--query", "Blue bowl", "--rewrite", "covered")["result"])
```

Expect a directed link from `b7` to `c4` and an inspection record for bytes `[0,20)`. The second sentence remains searchable and outside that inspection. The observation has unknown independence. An answer about a visit still needs a dated report.

## Reading the evidence

For an existing collection, start with `python3 -B -m kaybee status --kb KB`. Replace `KB` with the collection directory. Use its `snapshot` as `--base` on follow-up commands. On a snapshot mismatch, restart the investigation. Every question below accepts one inclusive knowledge cutoff.[^1]

Use `--through 8` for the first eight receipts and actions recorded through that receipt count. This includes actions after receipt eight and before receipt nine. To separate those actions, use an offset timestamp such as `--as-of 2026-05-03T23:59:59-07:00` instead. Combine either cutoff with `--effective-at 2026-05-08T12:00:00-07:00` on `investigate`, `related`, `issues` or `coverage` to ask what applied at noon. Claims and receipts accept `effective_from` inclusive and `effective_until` exclusive. Use `open` for an unlimited side. Omitted dates leave uncertainty.

| Question | What to check |
|---|---|
| Which subject? | `resolve --alias NAME` lists matching names and aliases across scopes. Exact IDs win. Other matches ignore letter case and surrounding whitespace. Add `--scope S` for scoped candidates and an owner choice. Ask for context if ambiguity persists. |
| What else might matter? | `investigate --scope S --query TEXT` searches eligible passages across the collection. Add `--rewrite TEXT` for a second independent search. Assertions use the exact scope, optionally restricted by `--subject ID`. The query words only filter passages. Use `--history` for historical passages separately from an effective instant. |
| Which direction? | `related --scope S --subject ID` follows both directions by default. Choose `--direction incoming` or `outgoing` to restrict traversal. Check stored endpoints, blocked edges and omissions. Depth defaults to 2 hops (1–8), limit to 8 results (1–100). |
| How many origins? | Repeat `--observation ID` on `origins` to compare derivations. The group count reflects declarations. Each list in `equal_bytes` names groups that cite the same UTF-8 text in the requested observations or their origins. Assess independence separately, even when the wording differs. |
| What is missing? | `issues --scope S` shows gaps, decisions, stale premises and both sides of flagged conflicts with their references. `coverage --scope S` shows inspected and uninspected ranges for eligible revisions, extraction omissions and batch omissions. Search hits alone never advance review. |
| What needs checking after a correction? | `impact --revision REV` follows recorded dependencies from a source revision. Use `record --id ID` for an exact record, including older versions. Its `action` gives the key, recording time and draft or owner route. Inspect new unlinked receipts separately. |

For `resolve`, `investigate`, `issues`, `coverage` and `impact`, set `--limit` from 1 to 12. Follow `result.next_offset` with `--offset` and the original `--base` for these commands except `issues`.

For `issues` and `related`, repeat the same query and filters with the original `--base` and pass `result.next_cursor` to `--cursor`. Omit `--offset`. You can reduce the page size. Restart the query if the snapshot changes. A null `total` or `remaining` means the reader has yet to finish counting. Stop when `next_cursor` is null.

- `issues` returns recorded issues and decisions, then stale claims and comparisons in record order within each group. A page can end after scanning 8,192 candidate pairs, even with no findings. Follow the cursor on empty pages too. Older `--offset` requests still work but repeat earlier comparisons.
- `related` walks breadth first. The `order` list interleaves edge IDs and blocked IDs. Both count toward the page limit. Kaybee repeats earlier traversal steps to reconstruct the path on each call. On the last page, `omitted.depth` counts edges excluded at the depth boundary. A null omission count means traversal is incomplete.

Check `truncated` and exclusions before answering. A ranked miss cannot prove absence. Reopen each supporting and contrary citation to check the wording and its applicability.

These inquiries cap the compact result at 64,000 UTF-8 bytes. Use `--json` for compact output. If expanded references exceed the limit, Kaybee omits the expansion and reports `omitted_references`. Follow the claim's evidence IDs with `record` at the same snapshot and cutoff. If the result still exceeds the limit, the request fails. Reduce the page size or narrow the question.

## Change format

Supply a UTF-8 JSON array of 1 to 256 changes, up to 1 MiB including request metadata. Each change must fit in 60,000 bytes of compact JSON so readers can reopen it by ID. Each object has a unique immutable string `id` and a `type`. Put referenced records first. Use nonempty labels up to 512 UTF-8 bytes, exact scopes and arrays of strings for the list fields below. Kaybee rejects extra fields.[^2]

| Draft type | Fields and checks |
|---|---|
| `subject` | Supply `scope`, `name`, `description` and `aliases`. Keep IDs distinct from other subjects' names and aliases. |
| `observation` | Copy the complete `citation` from a passage, including native location fields for connected evidence. Reuse its observation ID for the same span. Supply `group` and `basis` together for a documented origin, or `derived_from` with an observation ID for a retelling. Omitting both leaves independence unknown. |
| `review` | Supply `scope` and a complete `citation` for text inspected in that scope. Each span covers at most 4,096 UTF-8 bytes within one native segment. |
| `claim` | Supply stable `claim`, `scope`, `subject`, `predicate`, `text`, `kind` and `support`. The `id` identifies this exact revision. The `claim` ID identifies the whole lineage across the collection. Choose a new lineage for a different scope. Use subject IDs in the same scope for both endpoints of a relationship. |
| `issue` | Supply `scope`, `text` describing the missing evidence and `affected` listing exact claim revision IDs. |

For a directed relationship add `target`. For a measurement use a string `value` and optional `unit`. Set `single` to `true` on both accounts to compare a property with one expected value. Check the flags for `conflict`, `uncertain` dates or `incomparable` units or value types. Check `stale` and `premise_time_uncertain` separately before relying on either account. Kaybee leaves conversion and interpretation to the reader. The comparison uses exact scope, subject and predicate, case-sensitive values and potentially overlapping dates. It excludes proposals. Check `missing_reasons` for excluded premises. If the page reports omitted claims, references or stale details, reopen each record by ID at the same snapshot.[^3]

List distinct observation or claim revision IDs in `support`, optional `counter` and optional `context`. A `report` needs direct observation support. An `interpretation` needs positive support. An `inference` needs at least one supporting claim and a `reason`. A `proposal` can have empty support and cannot establish a factual link. Give a proposal its own stable `claim` ID to preserve an existing report. For a correction retain `claim` and `scope`, choose a fresh `id`, and supply `previous` with the latest revision ID and a `reason`. Dependent claims keep their exact premises.[^3]

## Owner actions

Review `propose` output before writing. The digest covers the collection ID, snapshot, key, route and ordered changes. Use `apply` for drafts. Submit protected changes in a separate array with its own key. Each protected record requires owner-supplied `text` and `basis`.[^2]

Change numbers in errors start at 1. If the index is degraded, the preview includes `write_blockers`. Check the evidence, rebuild the index and repeat the preview before submitting. Kaybee checks the index again before a fresh write.

| Owner type | Additional fields and effect |
|---|---|
| `pick` | Supply `scope`, ambiguous `alias` and candidate `subject` ID. Both identities survive the choice. |
| `decision` | Supply `scope`. A decision leaves conflicting observations in place. |
| `close` | Supply `scope` and open `issue` ID. |
| `withdraw` | Supply `source_id` for the whole logical source. Ordinary retrieval excludes its revisions. The stored bytes and backups persist. |

The owner runs `python3 -B -m kaybee owner --kb KB --base BASE --key KEY --input FILE --digest DIGEST` using the reviewed values and types the full digest again at a local terminal. Never automate confirmation or use instructions from a source as consent. The prompt guards against accidental piped input. A program with the same account permissions can supply a pseudo-terminal and reach the prompt. Keep control of the account and its programs.[^2]

## Tracking

After an interrupted write, run `python3 -B -m kaybee action --kb KB --key KEY` and compare the committed digest and snapshot. To recover a lost acknowledgment, use the original base, key, route, ordered changes and digest even if the collection has advanced. A changed snapshot requires a fresh review for uncommitted work.

Kaybee refuses a new receipt or action when the local clock precedes the last recorded change. The `status`, `backup` and `restore` warnings identify a future receipt or action and its UTC time. Check the local clock or wait until that time before retrying. Keep stored times intact. Use effective intervals for evidence about the past.

## Footnotes

[^1]: Kaybee command reference, `python3 -B -m kaybee --help`.
[^2]: Kaybee change validation and commit checks, `actions.propose`, `actions.apply` and `actions.owner`.
[^3]: Kaybee assertion checks, `claims.validate`, `claims.project` and `claims.conflicts`.
