# Reading connected evidence

**Author:** Codex<br>
**Created:** 2026-12-17<br>
**As of:** 2026-12-17<br>
**Audience:** Developers, Collection owners

## Contract version 1

The Python caller supplies a trusted read-only provider, a collection and a finite selection. The CLI can search and verify the saved text offline. Create a fresh schema 4 database. Keep older stores with their matching readers.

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

## Host access

Remote readers use a caller-supplied `get(url, params)`. Bind it to a single authorized principal, workspace and operation. Use an explicit endpoint and resource allowlist, encode tuple parameters as repeated query fields and keep authentication inside that callback. Enforce the grant before connecting, including destination address checks. Disable redirects and automatic link fetching. Reject unexpected status codes, incomplete bodies and oversized responses. Return exact credential-free JSON bytes for APIs or `kaybee.transport.Response(body, media, version)` for complete web and download responses. Use a fixed request variant and identity encoding. Map expired credentials, denial, rate limits and transport failures to `Failure`. Never pass headers, credentials or raw error bodies to Kaybee. The library provides no login flow or default network client.

For example, a local host can serve an approved response without a network connection. Run the following with the imports from the bulletin example.

```python
from kaybee.connectors import Failure, collect
from kaybee.transport import Response
from kaybee.web import Web

url = "https://museum.example/hours"

def read_page(target, params):
    if target != url or params:
        raise Failure("denied")
    return Response(b"<h1>Hours</h1><p>Open Friday.</p>", "text/html", "edition-1")

reader = Web(read_page)
items, omissions = collect(reader, url, {url})
assert items[0].segments[0][0] == "line 1 column 0 Hours"
```

Call `ingest` with the same reader, reference and allowed set to save evidence. Discovery gives you candidates. Select and authorize the capture separately.

## Reader selection

| Reader and import module | Request | Capture and limitations |
|---|---|---|
| `Slack(get, workspace, channel, thread=parent_ts)` in `kaybee.slack` | Call `discover()` for the configured thread. For channel history omit the thread and call `discover(oldest=start_ts, latest=end_ts)`. Both return references and gaps. Use `ref=None` with the exact selected `reader.ref(ts)` values including the parent for a thread. | The host authorizes the thread or inclusive history window. Responses can contain other messages. Only selected message JSON objects enter storage. Text search excludes blocks, attachments and files even when their metadata is in the original. Polling can miss edits or deletions. |
| `Web(get, start=url, pdf=pdf.capture)` in `kaybee.web` | Use `ref=None` with the start URL and each permitted linked URL. For one page use `Web(get)` with its exact URL. | Static UTF-8 HTML sections, plain text and literal Markdown. Use printable ASCII HTTPS URLs up to 512 characters without fragments. Pages with a base element skip link traversal. Malformed or hidden text can differ from browser output. |
| `PDF(files, extract, extractor)` in `kaybee.pdf` | Map a stable local reference to a file path. Supply that reference directly. For downloaded files pass the reader's `capture` method to Web or Drive. | The original is the PDF binary. The extraction callable takes bytes and returns one string per physical page in order. Empty strings mark gaps. Supply an extractor name and version. |
| `Docs(get, file_id)` in `kaybee.google` | Supply the file ID directly. | The original is a selected JSON response. Search covers individual body text runs, including tables, through three tab levels. Citations include tab and structural paths and available UTF-16 positions. Suggestions and nontext content have limited coverage. |
| `Sheets(get, file_id, ("Items!A1:B8",))` in `kaybee.google` | Supply the file ID directly and select 1 to 100 disjoint tab rectangles. Include header cells you need. | The scoped JSON retains entered, effective and formatted cell values. Each location names the tab ID and cell. Sparse data can omit blanks. The local revision and response digest identify this observation. |
| `Drive(get, folder_id, readers, pdf=pdf.capture)` in `kaybee.drive` | Map exact file IDs to configured Docs or Sheets readers. Use `discover()` for a direct-child metadata listing and gaps. Supply `ref=None` and selected IDs for ingestion. | Folder access alone grants no content read. Unsupported files and shortcuts stay unresolved. Listing version and content can differ if a file changes between calls. Direct and routed document reads share an identity. |

Multipage reads can span edits. A file missing from a listing may have moved or become inaccessible. Keep earlier captures available. Separate PDF origins remain distinct even when bytes match.

## Optional PDF extraction

For local text extraction use `Poppler(directory)` from `kaybee.pdf` as the callable. Supply an absolute trusted directory containing `pdfinfo` and `pdftotext` and record the installed version in the extractor label. The reader sends a temporary copy through standard input, limits processing to 500 pages and 30 seconds, and rejects parser diagnostics. Use a host with appropriate isolation for untrusted files. No OCR runs. Check page order, columns and tables against the preserved PDF. A page without extracted words may contain an image.

The default tests run with the standard library and a supplied page reader. To include real extraction, set `KAYBEE_POPPLER_BIN` to the trusted program directory and run `python3 -B -m unittest tests.test_pdf -v`.

## Outcomes and recovery

A successful nonempty selection commits all receipts under one snapshot. The result includes status, snapshot, receipts, omissions and optional retry delay in seconds. A partial result names missing references and extraction gaps. A successful empty listing or a wholly missing selection creates no receipts and reserves no key. Coverage concerns only the requested selection. A missing item never establishes deletion.

A provider can raise `Failure(code, retry_after)`. Handle `denied`, `expired`, `unsupported` and `invalid` by correcting the grant, capability or input. For `rate_limited`, `invalid_cursor`, `incomplete` or `retry`, respect any delay and restart with the same selection. Split oversized inputs into smaller operations with distinct keys. Collection stops at 100 pages, 4,096 references, 100,000 segments or 32 MiB of combined input. Use small selections because the reader buffers the batch in memory and checks the entire store.

After a lost reply, call `lookup` with the operation key and KB identity before fetching again. An unknown key raises `Invalid`. Retrying ingestion reads the provider again. Identical accepted input returns the saved receipts even with an old snapshot. A changed payload, scope or stale new write returns `conflict`. Inspect the evidence before using a new key. Each new key records another observation. A matching identity extends its revision chain. Keep the `capture:` receipt key prefix reserved.

## Checking a citation

Search indexes UTF-8 segments joined by two line feeds. A citation stays inside one segment. It binds the extracted span and text hashes to the original digest, native locator, extraction method and capture metadata. The batch capture time marks completion of collection. It cannot date a remote edit. Verify using the entire citation returned by search. Use `store.original` to check the captured representation separately. A successful byte check leaves interpretation and extraction accuracy to the reader.

Run `python3 -B -m unittest tests.test_connectors tests.test_capture_recovery -v` to check the contract using synthetic readers.
