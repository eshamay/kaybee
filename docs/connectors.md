# Reading connected evidence

**Author:** Codex<br>
**Created:** 2026-12-17<br>
**As of:** 2026-12-17<br>
**Audience:** Developers, Collection owners

## Contract version 1

The Python caller supplies a trusted read-only provider, a collection and a finite selection. The CLI can search and verify the saved text offline. Create a fresh schema 3 database. Keep older stores with their matching readers.

```python
from kaybee import store
from kaybee.connectors import Capture, Page
from kaybee.ingest import ingest, lookup

class Bulletin:
    api = 1
    listing = False

    def read(self, ref, cursor, allowed):
        data = b"Open Friday."
        item = Capture(ref, "sample:notice", "Notice", "text/plain", data,
                       "literal/1", (("line 1", data.decode()),))
        return Page((item,))

def save(root):
    with store.connection(root) as db:
        info = store.metadata(db)
    result = ingest(root, Bulletin(), "notice", allowed={"notice"}, key="visit-1",
                    base=info["snapshot"], kb_id=info["id"])
    if result["status"] != "complete":
        return result
    landed = lookup(root, "visit-1", info["id"])
    with store.connection(root) as db:
        revision = landed["receipts"][0]["revision"]
        assert store.original(db, revision) == b"Open Friday."
    return result
```

Implement `read(ref, cursor, allowed)` with `api = 1` and a boolean `listing`. Only listing providers accept `ref=None`. Each provider instance carries its own authorization for the listing. The frozen allowed set identifies expected references. For direct input only the named reference is expected. Check every nested request against the grant before fetching. Verify the response identity and selection. Never use a link, title or matching bytes to expand access.

Return a `Page(items, cursor, omissions)` with tuples for items and omissions. End with a null cursor. Each capture includes an exact grant reference, namespaced identity including selection, route description, media type, original bytes, extractor version and ordered pairs of native locator and text. Supply optional upstream `version` and `omissions`. Keep labels and omissions free of secrets. The host must exclude credentials before handing over any data. The reader rejects recognizable credential patterns and suppresses provider exception text. A pattern check cannot detect every secret.

## Outcomes and recovery

A successful nonempty selection commits all receipts under one snapshot. The result includes status, snapshot, receipts, omissions and optional retry delay in seconds. A partial result names missing references and extraction gaps. A successful empty listing or a wholly missing selection creates no receipts and reserves no key. Coverage concerns only the requested selection. A missing item never establishes deletion.

A provider can raise `Failure(code, retry_after)`. Handle `denied`, `expired`, `unsupported` and `invalid` by correcting the grant, capability or input. For `rate_limited`, `invalid_cursor`, `incomplete` or `retry`, respect any delay and restart with the same selection. Split oversized inputs into smaller operations with distinct keys. Collection stops at 100 pages, 4,096 references, 100,000 segments or 32 MiB of combined input. Use small selections because the reader buffers the batch in memory and checks the entire store.

After a lost reply, call `lookup` with the operation key and KB identity before fetching again. An unknown key raises `Invalid`. Retrying ingestion reads the provider again. Identical accepted input returns the saved receipts even with an old snapshot. A changed payload, scope or stale new write returns `conflict`. Inspect the evidence before using a new key. Each new key records another observation. A matching identity extends its revision chain. Keep the `capture:` receipt key prefix reserved.

## Checking a citation

Search indexes UTF-8 segments joined by two line feeds. A citation stays inside one segment. It binds the extracted span and text hashes to the original digest, native locator, extraction method and capture metadata. The batch capture time marks completion of collection. It cannot date a remote edit. Verify using the entire citation returned by search. Use `store.original` to check the captured representation separately. A successful byte check leaves interpretation and extraction accuracy to the reader.

Run `python3 -B -m unittest tests.test_connectors tests.test_capture_recovery -v` to check the contract using synthetic readers.
