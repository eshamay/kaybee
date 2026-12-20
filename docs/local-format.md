# K1 local evidence format

K1 is the storage layer for [the trial plugin](plugin.md). Use disposable, non-sensitive material only. The earlier command line and readers use their own layouts. K1 assumes one cooperative caller, an unsynced physical directory and a separately retained current selection. Keep your originals. The store and the trial plugin provide no automatic recovery, migration, isolation or power-loss assurance. The [synthetic recovery exercise](local-recovery.md) uses a separate owner API and plaintext disposable copies. It is outside the trial package.

## Trial profiles

The operator creates a fresh collection in a dedicated physical home with owner-only permissions (0700). The trial and fixed Exhibit use distinct directories, `.kaybee-trial` and `.kaybee-synthetic`. Access expires 24 hours after setup. Expiration leaves files intact. This release expects a fresh profile. Keep any old profile with the version that created it.

Select one stable UTF-8 `.txt`, `.md` or `.markdown` file and an explicit source label. Use a physical path without links or parent traversal. The label identifies the source and its origin. Kaybee reads exact bytes, including line endings, at selection and gives the caller an opaque handle. The handle refers to that selection even if the file changes later. Keep it for receipt lookup. An unchanged observation must match both the current content and the representation. Each observation counts toward the limits below.

Use the exact same label for a full replacement. The controller records a correction hold before opening the file. An invalid replacement leaves the old revision intact and blocks current claims. For a known source, select a valid changed replacement with that label and submit its new handle. Check status and search again before relying on the result. A correction with an unknown label leaves an unresolved hold. Preserve the old collection and start a fresh disposable profile in that case. Never edit internal files to remove a hold.

The exact SQLite source ID is pinned in store.SQLITE_SOURCE. Other runtime versions refuse operations. See tests/test_local_store.py for a synthetic call sequence.

## Selection and transactions

`create(root, purpose)` requires an absent leaf or empty directory. Retain the returned selection including its tip outside the store. The only file is `local.sqlite3`, application ID 0x4b31, user version 1. The schema in `kaybee/local/store.py` is exact. A different layout, extra file or journal requires a stop. Preserve the directory. The target is local Apple silicon, CPython 3.14.6, SQLite 3.53.4 and Unicode 16.0.0. Other builds are unqualified.

`apply(selected, base, key, request, guard=...)` requires a synchronous trusted callback that returns exactly True for the frozen request digest immediately before commit. Default denial. Supply a fresh synthetic approval per effect. Keep the returned receipt and advance the selection with `dataclasses.replace(selected, tip=receipt.tip)`. Exact retry uses the **current** selection and **original** base and returns the original receipt, even after later commits. Never move the current selection back on replay. A stale selection fails. Pending means the effect is uncertain. Stop all use and preserve files for reconciliation.

The directory lock covers verification through reply construction. Writers probe read-only, check DELETE, FULL and foreign keys, take BEGIN IMMEDIATE, verify again, append under a savepoint and prohibit further mutations during comparison with the computed successor. A refused change rolls back the outer transaction. A fresh connection must verify the old inventory. Recheck the committed state before returning. No FTS or network access.

## Request and chain

Use a tuple of unique (name, value) pairs. The following list gives the hash order. Supply all named fields, including explicit unknowns. Raw length and identical decoded text are derived. Use only exact built-in types.

- kb, instance, base and key come from the selection and call.
- route (`local`), operation (`add`, `observe` or `correct`), source, predecessor (revision or None), origin, raw (UTF-8 bytes), derived byte length, representation (`text` or `markdown`), reader (`K1/1`), derived decoded text, mapping (`identity`), scope, tier (`supplied`), acquired, effective_from, effective_until, derivations, gaps, limitations, policy (`1`), separate (integer 0 or 1).
- Times are UTC YYYY-MM-DDTHH:MM:SSZ. Effective endpoints may be None for unknown. Intervals include the start and exclude the end. Commit order alone determines knowledge order. Observation clocks may go backward. Gaps and limitations are tuples of labels. Each derivation is a (kind, earlier revision) pair, with kind `copy` or `derived`. A copy must match the declared original bytes. No independence or review credit follows.
- Add uses a new source and no predecessor. A matching origin or digest requires an explicit separate identity choice. Observe names the exact current predecessor and preserves every evidence field. Correct names the current predecessor and explicitly replaces changed evidence. Use a new key even for an unchanged observation. No forks or inferred merges.
- Labels fit 512 UTF-8 bytes. At most 16 edges and 8 KiB framed metadata per request (raw and decoded payloads counted as empty). Each searchable source fits 16 KiB. Charge all events against 100 events and 1 MiB of received bytes. Reserve one slot and 16 KiB for correction. Receipt flags indicate the 80% thresholds and reserve use.

H(tag, fields...) is lowercase SHA-256 over the tuple (`K1`, tag, fields...). Encode None as ASCII n, unsigned integer as i and eight bytes, string as s and UTF-8 byte length and bytes, bytes as b and length and bytes, tuple as t and count and recursive elements. Lengths and counts are four bytes. All numbers use big endian. No text normalization in these frames.

1. Genesis is H("root", kb, instance, purpose, "16.0.0", "K1/1"). The two random identities are 32 lowercase hex characters each.
2. The request digest is H("request", fields above). A new revision is H("revision", request digest). Reuse the head on observe.
3. Receipt ID is H("receipt", sequence starting at 1, key, request digest, revision, UTC observation, integer changed flag).
4. Projection is H("records", windows, positions, derivations), each a tuple in ordinal order. New revisions store windows (ordinal, start, end, heading, text) and positions (ordinal, term, start, end) starting at zero. Reuse stores empty windows and positions. The tip is H("commit", prior tip, receipt ID, projection). The request binds original bytes and all observation fields. The prior tip binds earlier records.

## Synthetic child selections

A verified restore keeps the same KB, purpose and tip. Only the new copy's collection header gets a fresh instance. The externally witnessed selection also carries an ordered tuple of parent segments. Each gives the issuer, inclusive event cutoff and tip at that cutoff. Cutoffs may coincide when no change occurred between restores. Issuers must be distinct. The first issuer supplies genesis. For each event, replay uses the first issuer whose cutoff covers its sequence, or the current instance for a new event. Verify every segment tip against the replay. An ordinary open without the required prefix fails.

The original request, revision and receipt stay unchanged. Search hits and passages identify the instance that issued the revision. Status and session pins identify the current child. Under the cooperative owner lock, switching selection advances the policy epoch. Recover an old result with its original receipt handle under current access. A parent mutation handle cannot submit a child write. The low-level store assumes a trusted current selection and guard. Never grant direct store access to a caller.

For profiles created with the synthetic snapshot hook, status adds `backup_pending` and `last_verified_cutoff`. A pending backup sets `ready` to false and blocks new writes. A null cutoff means no copy was verified. Compare the last verified cutoff with the current event count and check the owner checkpoint for the current instance. Authorized reads remain available subject to correction holds.

## Retrieval

`view(selected, cutoff=None)` pins a complete commit sequence, defaulting to the tip. Zero selects genesis. `search(view, words, cursor=None)` uses 1–48 distinct literal terms from a string, joined by OR. Tokenize runs of Unicode letters and numbers with attached combining marks before casefold and NFC. Offsets always refer to original bytes. Use the first paragraph window containing the first byte of each token. A hit marks an incomplete excerpt when a match extends past it. Rank windows by descending distinct terms, descending revision sequence and ascending window start. Pages contain at most 12 hits. Continue with the returned cursor and identical pins. A miss cannot establish absence.

`cite(view, revision, start, end)` reopens one nonempty half-open UTF-8 range up to 4096 bytes with source and span SHA-256, heading and context. Check the full surrounding wording for negation. Display strings are JSON with markup escaped. Decoding restores the exact text. Treat all content as untrusted. Count repeated uses separately from unique (revision, start, end) spans. Historical results report current standing separately from eligibility at the cut. Neither byte verification nor eligibility establishes meaning, effective applicability or truth.
