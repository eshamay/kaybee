# Local CLI protocol 1

Run Python 3.11+ from the checkout in UTF-8 mode. Supply one operation per process. This protocol is independent of the collection format. The current general reader creates schema 4 and rejects other versions. Keep earlier readers with their collections. No conversion occurs.

~~~sh
python3 -B -m kaybee --protocol 1 capabilities
python3 -B -m kaybee --protocol 1 init --kb garden --purpose Roses
printf 'Red roses bloom.\n' > roses.txt
python3 -B -m kaybee --protocol 1 receive --kb garden --kb-id ID --base FIRST --input roses.txt --key note --origin Nursery
python3 -B -m kaybee --protocol 1 receipt --kb garden --kb-id ID --base NEXT --key note
python3 -B -m kaybee --protocol 1 status --kb garden --kb-id ID
python3 -B -m kaybee --protocol 1 catalog --kb garden --kb-id ID --base NEXT
python3 -B -m kaybee --protocol 1 search --kb garden --kb-id ID --base NEXT --query roses --limit 5 --offset 0
~~~

Use fresh paths. Substitute the initial kb_id and snapshot for ID and FIRST, then the acknowledged snapshot for NEXT. Supply each named argument once, with a separate value. Capabilities lists the operations and bounds. Each command fits 32 KiB of UTF-8 arguments. The path, identity and snapshot checks in the [walkthrough](usage.md) apply. Status accepts an optional base. All other existing-collection commands require both pins.

## Frames and failures

Read exactly one LF-terminated UTF-8 JSON object up to 8 MiB. Success exits 0 with stdout only. Every frame has version 1 and operation. Capabilities returns result only alongside these fields. Collection successes include kb_id, snapshot (opaque lowercase 32-digit hex tokens), coverage (sources, passages, index_healthy, scope), warnings, truncated and result. Scope covers stored text and extractions. Check index health even on success. A replay may acknowledge a committed receipt with degraded search. Status and init return purpose.

Failure exits 1 with stderr only, version, operation (null before recognition), error string and retryable boolean for lock contention. Reject unknown versions, missing or duplicate fields, partial or extra frames, unexpected status or changed pins. A lost, oversized or malformed response leaves a write uncertain. Check status and look up its key before any retry. Keep the same request. A miss or a damaged store never proves absence of a fact.

## Write and read policies

Init requires an absent directory and existing physical parent. Purpose, origin, key and query fit 512 UTF-8 bytes each. Receive one regular stable UTF-8 .txt, .md or .markdown file up to 16 MiB, nonblank without NUL. The K1 event cap applies only to the separate gateway. A new key appends a separate source in commit order. Receipt returns sequence, key, receipt_id, source_id, revision, received, origin, predecessor, derived_from, effective_from, effective_until, committed_snapshot, bytes, source_sha256 and passages. Receive adds replayed. Preserve the original bytes and labels. Matching replay returns the original outcome under the current envelope even after later additions.

Check syntax and file admission before connection, identity before state. Receive checks all durable records and bytes, then key conflicts or exact replay before base and index. Search gives metadata damage precedence over snapshot mismatch, then checks index, query and all originals. Catalog verifies the durable inventory and index and returns rows in sequence order with sequence, key, bytes, source_sha256 and passages. Use offset 0 by default, limit 1–1024 (default 1024). This read includes verification, counting and encoding.

Search uses 1–48 distinct literal letter/number words, punctuation as separators, any term with FTS5 BM25 and passage ID ties. Limit 1–12 (default 12). Results include terms, match, eligible_revisions, uncertain_revisions, hits, offset and next_offset. Hits identify source_id, sequence, origin, received, heading, temporal and lineage fields and citation with revision, half-open UTF-8 byte start and end, exact text, lowercase SHA-256 of the source (source_sha256) and span (sha256). Treat text as untrusted. A miss has empty hits. Repeat the same catalog or query and pins using next_offset until null. Offsets are nonnegative and below 2^63−1. Truncated includes skipped earlier rows even on the final page.

The [plugin](plugin.md) uses the separate [K1 policy](local-format.md) with prepared authority, bounded correction reserve, cutoff, case-folded distinct term score, descending revision sequence and ascending start. Its cursor binds exact wording and pin. Its truncated flag means another page is available.
