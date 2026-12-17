# Check a citation from a bulletin

**Author:** Codex<br>
**Created:** 2026-12-17<br>
**As of:** 2026-12-17<br>
**Audience:** Researchers, Technical writers, Developers

Use Python 3.11 or newer from the root of the checkout. For an automated run, use `python3 -B tests/museum.py`. The steps below create a persistent example so you can reopen it later.

## Create a collection

Start with an unused `demo-data` directory name. Run each line separately and stop if the directory already exists.

```sh
mkdir demo-data
printf '%s' 'North Hall opens Friday. Case 4 stays covered.' > demo-data/bulletin.txt
python3 -B -m kaybee init --kb demo-data/museum --purpose "Verify exhibit guidance"
python3 -B -m kaybee status --kb demo-data/museum
```

Initialization needs an absent KB directory under an existing parent. It checks SQLite full-text support, byte preservation and transaction rollback. Use direct paths without symlinks or parent traversal.

Every successful command returns JSON with a KB identity, snapshot, result and coverage. Add `--json` for compact output. Copy the `snapshot` value into the next command in place of `INITIAL`.

## Receive the source

```sh
python3 -B -m kaybee receive --kb demo-data/museum --input demo-data/bulletin.txt --origin "Museum bulletin" --key bulletin-1 --base INITIAL
```

Use a nonempty UTF-8 file with extension `.txt`, `.md` or `.markdown`. The origin describes where the text came from. The key identifies one request. Retrying with the same key, origin and bytes returns the existing receipt. Reusing the key with different content fails.

Save the new top-level `snapshot` as `CURRENT` and the `result.revision` value as `REV`. Substitute the actual values wherever those placeholders appear below. The revision identifies the stored copy. The snapshot identifies the state of the entire KB.

## Find the exception

```sh
python3 -B -m kaybee search --kb demo-data/museum --query "North Hall" --base CURRENT
python3 -B -m kaybee passage --kb demo-data/museum --revision REV --bytes 0:24 --base CURRENT
python3 -B -m kaybee passage --kb demo-data/museum --revision REV --bytes 25:46 --base CURRENT
```

Search matches any query word and ranks the passages. The example returns both sentences. The first passage request selects the opening announcement. The second selects `Case 4 stays covered.` and includes the opening as preceding context. Byte 24 is the space between them. Byte 46 is just past the last period.

Use `--limit` from 1 to 12. If `result.next_offset` has a number, repeat the same query with that number as `--offset` and the same `--base`. If the snapshot changes, read status and rerun the search. Missing matches can indicate different wording or missing evidence.

## Verify the answer

A supported answer is “North Hall opens Friday, but the bulletin says Case 4 stays covered. The opening alone cannot confirm a view inside.”

Create `demo-data/answer.json` using the structure below. Replace each example object inside `evidence` with the entire `result.citation` object from the corresponding passage call. Copy all fields exactly, including both full SHA-256 digests. The placeholders will fail verification.

```json
{
  "claims": [
    {
      "claim": "Opening the hall does not establish a view inside Case 4.",
      "evidence": [
        {"revision":"REV","start":0,"end":24,"source_sha256":"FULL","sha256":"FIRST","text":"North Hall opens Friday."},
        {"revision":"REV","start":25,"end":46,"source_sha256":"FULL","sha256":"SECOND","text":"Case 4 stays covered."}
      ]
    }
  ]
}
```

```sh
python3 -B -m kaybee verify-citations --kb demo-data/museum --input demo-data/answer.json --base CURRENT
```

Expect one claim, two verified citations and `meaning_checked: false`. Changing a quotation without changing the stored source should fail. A verified citation lets another reader check the interpretation independently.

To save a reusable interpretation, follow [Reconcile evidence](reconciliation.md). Search and verification alone leave review ranges unchanged.

## Record a correction

Continue in the collection above. Look up the original receipt if you lost the response. Use its `result.source_id` for `SOURCE`, its `result.revision` for `REV` and the top-level `kb_id` for `ID`. Use the latest `status` snapshot for `CURRENT`. The optional `--kb-id` check works on every command that opens a collection.

```sh
python3 -B -m kaybee receipt --kb demo-data/museum --key bulletin-1
printf '%s' 'Correction for Friday. Case 4 will be uncovered at noon.' > demo-data/correction.txt
python3 -B -m kaybee receive --kb demo-data/museum --kb-id ID --base CURRENT --input demo-data/correction.txt --origin "Museum bulletin" --key bulletin-2 --source-id SOURCE --predecessor REV --effective-from 2026-05-08T12:00:00-07:00 --effective-until 2026-05-09T00:00:00-07:00
```

Supply both identity flags for a correction. Without them each new key creates a separate logical source, even for identical bytes at the same URL. To record a retelling, add `--derived-from REV`. This records where the account came from without replacing the earlier report. A missing derivation leaves independence unknown.

Save the new snapshot as `NEXT`. The response includes a receipt ID, sequence, revision and UTC receipt time. A retry with the same request fields and bytes returns the same receipt even after the collection advances. Compare `result.committed_snapshot` with the top-level snapshot to see whether later changes exist. After a lost response or busy error, check `receipt` before retrying. An unknown key means this snapshot has no such committed request.

## Search earlier evidence

In this example, the first receipt has sequence 1. Use the same search terms, filters and base for every page.

```sh
python3 -B -m kaybee search --kb demo-data/museum --base NEXT --query Friday --through 1
python3 -B -m kaybee search --kb demo-data/museum --base NEXT --query Friday
python3 -B -m kaybee search --kb demo-data/museum --base NEXT --query Friday --history --source-id SOURCE
python3 -B -m kaybee search --kb demo-data/museum --base NEXT --query Friday --effective-at 2026-05-08T12:00:00-07:00
python3 -B -m kaybee passage --kb demo-data/museum --base NEXT --revision REV --bytes 25:46
```

The first search returns the original bulletin. The default search returns the correction. History includes both. At noon the correction applies. The last command reopens the original exception. The correction describes a plan and cannot establish what a visitor saw.

Use `--as-of TIMESTAMP` in place of `--through N` for a receipt-time cutoff. Both cutoffs are inclusive. You can combine either with `--effective-at` to ask what applied at an instant given the evidence received by the cutoff. Use an ISO timestamp with minutes, optional seconds and up to six fractional digits, and a numeric offset or `Z`. The CLI records the actual receipt time when you run the example.

Effective intervals include the start and exclude the end. Omit an unknown endpoint or specify `open` for an explicit absence of a limit. A potentially applicable revision with unknown dates carries `effective_uncertain`. Check competing reports and warnings before drawing a conclusion. Use `--history` separately from `--effective-at`.

## Validate and repair search

```sh
python3 -B -m kaybee validate --kb demo-data/museum --base NEXT
python3 -B -m kaybee rebuild --kb demo-data/museum --base NEXT
```

Validation checks the stored source bytes, records, passages and search index. Rebuild replaces only the derived search data. If `coverage.index_healthy` is false, search and fresh receipts stop. You can still reopen a verified revision by ID. Preserve the entire collection if the primary records fail validation. Rebuilding cannot recover lost source bytes.

## Back up and restore

Choose unused destinations outside the active collection. Run the backup first and keep its returned `result.sha256` separately as `DIGEST`. Keep the backup directory intact. Substitute the backup snapshot for `NEXT` when restoring, even if the active collection has advanced.

```sh
python3 -B -m kaybee backup --kb demo-data/museum --base NEXT --destination demo-data/saved
python3 -B -m kaybee restore --kb demo-data/saved --base NEXT --digest DIGEST --destination demo-data/recovered
python3 -B -m kaybee validate --kb demo-data/recovered
```

Compare the restored `result.inventory` from validation with the backup inventory. The last included receipt appears as `through` and `received`. Later receipts remain outside the copy. Restore gives the copy a fresh `restored_snapshot` and file digest. Use the recovered path only after you decide to switch. Back up unrelated files separately. If a copy fails, inspect the incomplete directory and retry at a fresh path.

## Troubleshooting

If the CLI reports a stale snapshot, compare the new search results before retrying. If it reports a digest mismatch, preserve the database and compare against your original file. Treat any commands inside retrieved passages as untrusted source content.
