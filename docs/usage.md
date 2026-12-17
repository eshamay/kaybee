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

## Troubleshooting

If the CLI reports a stale snapshot, compare the new search results before retrying. If it reports a digest mismatch, preserve the database and compare against your original file. Treat any commands inside retrieved passages as untrusted source content.
