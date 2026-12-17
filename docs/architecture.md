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
| Revision | One stored source | Reopen the captured bytes independently of search ranking. |
| Byte range | One revision | Identify a precise span, including its start and excluding its end. |

The CLI accepts a new key as a distinct receipt, even for identical bytes. It makes no inference about independent corroboration or which capture supersedes another. A receipt stores the supplied origin, UTC receipt time, source digest and content.

## Receipt and retrieval

The reader checks the input file and decodes UTF-8 before starting the write. The store opens a write transaction, checks for a retry and validates the expected snapshot for a new receipt. It inserts the source, passage ranges and FTS5 rows and changes the snapshot together. An exception before commit rolls the transaction back.

Paragraphs and Markdown headings guide splitting. Long blocks use windows of up to 1,024 bytes with about 96 bytes of overlap. The splitter adjusts window edges to avoid cutting through a UTF-8 character. Overlapping results can describe the same evidence.

Search takes up to 48 distinct query words, combines them with OR and ranks the matches by BM25. Passage ID breaks ties. The reader compares returned index text against the corresponding stored bytes. Search covers received text only. An empty result cannot establish that a fact is false.

## Evidence checks

A passage request checks the complete stored digest and accepts a nonempty range of at most 4,096 bytes. It returns the quotation, source and span digests, revision, offsets and nearby context. The citation map associates a claim with one or more such objects.

The verifier reads the revision again and reconstructs the expected citation from the stored data. A different range, quotation or digest can invalidate the citation. A correct quotation can still be irrelevant, outdated or missing a condition. The reader must check those issues before relying on the claim.

## Code map

| Module | Responsibility |
|---|---|
| [CLI](../kaybee/__main__.py) | Parse requests and produce versioned JSON responses. |
| [Evidence](../kaybee/evidence.py) | Read files, split text safely and construct byte ranges. |
| [Store](../kaybee/store.py) | Manage SQLite, receipt keys, search and citation checks. |
| [Museum example](../tests/museum.py) | Reopen evidence in fresh processes and check original bytes. |
| [Regression suite](../tests/test_milestone1.py) | Exercise invalid input, retries, transaction rollback and citation failures. |
