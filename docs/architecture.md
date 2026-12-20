# How Kaybee verifies evidence

**Author:** Codex<br>
**Created:** 2026-12-17<br>
**As of:** 2026-12-17<br>
**Audience:** Developers, Contributors

Kaybee stores a copy of each accepted source in a local SQLite database. Search helps a reader choose a passage. Verification checks the chosen text against that copy, even when the original input path has disappeared.

## Identity and storage

| Identifier | Scope | Use |
|---|---|---|
| KB ID | Collection | Identify the opened database. |
| Snapshot | Collection state | Check the expected state before receiving a file or following a search. |
| Receipt key | One ingestion request | Recognize retries and reject changed inputs under the same key. |
| Receipt ID and sequence | Committed ingestion | Look up the original outcome and order receipts within this history. |
| Source ID | Logical source | Group revisions through explicit predecessor selection. |
| Revision | One immutable capture | Reopen the captured bytes independently of search ranking. |
| Byte range | One revision | Identify a precise span, including its start and excluding its end. |

The CLI keeps its version 1 JSON envelope. Schema 2 adds receipt and source identities, predecessor and derivation links, effective intervals and integrity checks. Schema 3 adds connected captures, including binary originals, extraction records, locations, operation digests and omissions. Each connected batch shares one committed snapshot. Unsupported database versions fail before mutation. There is no in-place migration.

A fresh key creates a distinct receipt. A correction must identify a revision in the named logical source. Several successors can cite the same predecessor. A derivation link records a retelling independently of correction history. Repeated text and matching locators provide no proof of independent corroboration.

Schema 4 adds an ordered journal of draft and owner actions. Each entry stores the submitted records, a separate action key, the receipt count, UTC time and a digest covering the collection, base, key, route and ordered changes. The store refuses a clock behind the last receipt or action. The [reconciliation guide](reconciliation.md) describes the commands and their limits.

## Claims and decisions

Only earlier observations or exact claim revisions can supply premises. This ordering prevents circular support even when subjects form a cycle. Relationship traversal visits each subject once. A dependent keeps its original references when evidence changes. Stale premises block further traversal. The reverse index covers observations, derivations and all three evidence roles. Impact lists include historical dependents and require review.

The CLI displays protected actions at a terminal before acquiring a write lock. The writer checks the reviewed digest and base again. A savepoint protects the batch even if a Python caller catches a write failure inside the transaction. Both the journal and the reverse links enter the durable inventory. Validation compares the links to the journal. Rebuild leaves both intact. Restoring a backup changes its active token, so an uncommitted proposal needs fresh review.

Origin groups record declared provenance. A reader still assesses whether the sources are independent. A scoped owner choice preserves both subject IDs. Withdrawal applies to the entire logical source and blocks further revisions. History and exact citations retain the withdrawn evidence.

## Receipt and retrieval

The reader checks the input file and decodes UTF-8 before starting the write. The store uses an immediate SQLite transaction for receipt and rebuild. It checks the requested KB identity, validates existing records and recognizes an identical committed retry before checking the snapshot for a fresh receipt. A retry must match the bytes, origin, source selection, derivation and submitted interval. The source, passages, FTS5 rows, integrity checks and random snapshot token commit together. A failed transaction rolls back. Each read uses one SQLite snapshot.

## Time and revision selection

Search first selects revisions by receipt sequence or UTC receipt time. The default view retains the latest revision on each branch. History retains all eligible revisions. For an effective instant, Kaybee excludes reports outside their stated intervals. A definitely applicable successor hides its predecessors. An uncertain successor stays visible alongside earlier evidence. Kaybee preserves the submitted offset and precision and never infers an end from a receipt date.

Selection precedes matching. If a correction omits a word from an earlier notice, that word cannot bring the superseded notice into the default view. Use history or a direct citation to inspect it. Envelope coverage counts describe the whole collection. The search result also reports eligible and uncertain revision counts. BM25 uses statistics across the stored corpus, so new receipts can affect historical ranking. Pagination requires the same snapshot.

## Search and integrity

Paragraphs and Markdown headings guide splitting. Long blocks use windows of up to 1,024 bytes with about 96 bytes of overlap. The splitter adjusts window edges to avoid cutting through a UTF-8 character. Overlapping results can describe the same evidence.

Search takes up to 48 distinct query words, combines them with OR and ranks the matches by BM25. Passage ID breaks ties. The reader compares returned index text against the corresponding stored bytes. Search covers supplied text and stored extractions. Each connected passage stays within one native segment. An empty result cannot establish that a fact is false.

For connected evidence, the inventory covers the capture metadata and original digest. Inventory checks rehash binary originals. Full audits also rehash extracted text. Rebuild uses the recorded text and location boundaries offline.

The durable inventory hashes the collection identity, purpose and ordered receipt metadata including every source digest. A separate checksum binds that inventory to the active token. Writes and full validation rehash the original bytes. A full validation also checks SQLite integrity, foreign keys and passages regenerated from each source.

The index records its format, snapshot generation, passage count and a digest over passage mappings, text and FTS5 token positions. A mismatch disables search and new receipts. Direct reads can still check a source and warn about degraded coverage. Rebuild recreates the derived tables in receipt order in a single transaction and compares the durable inventory before commit.

These checks assume a trusted local filesystem. An actor able to rewrite the database could also rewrite its checksums. Requests scan the receipt metadata and index, so even a short result list can require work proportional to the collection.

## Recovery

Online backup copies a pinned read transaction through SQLite. Kaybee reopens the copy and checks the schema, identity, snapshot, cutoff, inventory and source hashes before publishing it with a manifest. Restore verifies the supplied backup file digest and manifest, checks the copy and assigns a fresh active token. It reopens the result to compare the receipt inventory. The backup file hash and restored file hash can differ because the token changes.

Each operation uses a fresh directory and publishes the verified database by creating a hard link inside that directory. The filesystem must support hard links. A failed operation can leave an incomplete directory. Neither operation switches the active path. The original inputs and unrelated owner files stay outside the backup.

## Evidence checks

A passage request checks the complete stored digest and accepts a nonempty range of at most 4,096 bytes. It returns the quotation, source and span digests, revision, offsets and nearby context. The citation map associates a claim with one or more such objects.

The verifier reads the revision again and reconstructs the expected citation from the stored data. A different range, quotation or digest can invalidate the citation. A correct quotation can still be irrelevant, outdated or missing a condition. The reader must check those issues before relying on the claim.

## Code map

| Module | Responsibility |
|---|---|
| [CLI](../kaybee/__main__.py) | Parse requests and produce versioned JSON responses. |
| [Evidence](../kaybee/evidence.py) | Read files, split text safely and construct byte ranges. |
| [Store](../kaybee/store.py) | Manage SQLite, receipt keys, search and citation checks. |
| [History](../kaybee/history.py) | Select revisions and evaluate time intervals. |
| [Actions](../kaybee/actions.py) | Check proposals, commit changes and audit dependencies. |
| [Identity](../kaybee/identity.py) | Resolve names, follow derivations and subtract inspected ranges. |
| [Claims](../kaybee/claims.py) | Project assertions, flag incompatible accounts and follow directed relationships. |
| [Inquiry](../kaybee/inquiry.py) | Combine passage queries with scoped records, gaps and review needs. |
| [Integrity](../kaybee/integrity.py) | Audit durable records and rebuild search. |
| [Recovery](../kaybee/recovery.py) | Copy, verify and restore a selected snapshot. |
| [Revision tests](../tests/test_revisions.py) | Check correction history, ambiguous dates and retries. |
| [Recovery tests](../tests/test_recovery.py) | Observe failed writes, corruption and restored copies. |
| [Museum example](../tests/museum.py) | Reopen evidence in fresh processes and check original bytes. |
| [Regression suite](../tests/test_milestone1.py) | Exercise invalid input, retries, transaction rollback and citation failures. |

## Local execution policies

The [machine CLI](cli-contract.md) and [plugin](plugin.md) share the shipped
[evidence engine](../kaybee/evidence.py). Inside each writer transaction,
ingest resolves replay before freshness and protects a fresh append with a
savepoint. Both writers index ordered byte windows and verify the body against
the original. Both readers rehash originals, deduplicate literal terms, fetch
one extra ranked match, reopen returned spans and check exact bytes.

Each store supplies its own identity, authority, storage and ranking policy.
The general reader keeps FTS5 BM25 and its ordered logical posting digest.
It encodes normal postings with SQLite JSON in batches of 1,024 and retains
the original encoder as a fallback. Every check still reads all postings.
This trades a bounded batch buffer for fewer Python objects and hash calls.

K1 retains its [commit chain and cursor rules](local-format.md). It builds a
view from the history already screened for the request. Search independently
verifies the current selection again and projects each active original once
for direct matching, rank comparison and reopening. No such results survive
the request. K1 still requires the prepared handle and final authorization.
