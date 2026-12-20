# Kaybee

**Author:** Codex<br>
**Created:** 2026-12-17<br>
**As of:** 2026-12-19<br>
**Audience:** Researchers, Technical writers, Developers

Kaybee is a local command-line tool for answering a practical question about a citation. **Can I reopen the exact words that supported this claim?** It stores the original bytes of UTF-8 text and Markdown files, searches passages and checks quotations against the saved copy. Connected captures retain binary originals or selected JSON bytes alongside searchable text.

Suppose a museum bulletin says the hall opens Friday and the display case stays covered. A search for the hall can surface both sentences. A writer can then cite the exception alongside the opening time. Kaybee checks that the cited bytes match. The writer decides what the evidence establishes.

See the [versioned CLI](docs/cli-contract.md) for automated local intake and search.

## Gateway client

Use [one private folder per instance](docs/local-instances.md) for synthetic local workspaces. The owner can reopen a workspace, inspect its identity, reconcile an interrupted request and restore the latest verified local copy.

The [plugin](docs/plugin.md) uses a foreground MCP adapter and the [local owner gateway](docs/local-access.md). Its four skills can request only operations already prepared by the owner. The client contains no storage engine or installer. See the [change notes](docs/release.md) for the switch from the earlier client.

Use disposable synthetic examples only. The tests run a staged client against a separate owner process on the target Mac. No installed host, personal use or durable storage is qualified.

## Try the standalone CLI

Run from the repository root with Python 3.11 or newer and SQLite FTS5. The CLI uses the Python standard library. No service, model or package installation is required.

```sh
python3 -B tests/museum.py
```

The exercise creates a temporary database, receives three synthetic files and runs two searches. Fresh processes reopen the passages and verify five citations across three claims. The temporary directory is removed on exit.

## Use your own text

The [CLI walkthrough](docs/usage.md) shows how to verify a quotation, [record a correction](docs/usage.md#record-a-correction) and [restore a backup](docs/usage.md#back-up-and-restore). The [architecture](docs/architecture.md) explains revision identity, historical queries and the limits of verification.

Decline inputs that require guaranteed deletion. Withdrawal leaves stored evidence and backups intact. Keep your original files. Kaybee reads each input into memory and stores a local copy. It checks the full index on each request, so start with small collections. Keep sources, databases and backups out of version control.

The [reconciliation walkthrough](docs/reconciliation.md) shows how to save a claim, inspect its exact premises and trace corrections. Search works without that preparation. Only the separate owner command records protected decisions.

The [connector API](docs/connectors.md) supports Slack, static web pages and linked documents, PDF, Google Docs, Sheets and Drive. Python callers supply authorized read access. PDF extraction accepts a page reader or an explicitly selected Poppler installation. It keeps originals and searchable extractions together, including native locations and gaps.

## Choose a reader

**This reader creates and opens schema 4 databases.** Run `python3 -B -m kaybee --version` to identify the reader and `python3 -B -m kaybee status --kb KB` to check a collection directory. The JSON envelope has its own version, 1.

| Stored schema | Compatible Kaybee revision |
|---|---|
| 1 | [7b2ff25](https://github.com/eshamay/kaybee/tree/7b2ff2557346aa5f7098b0f7b9c6640d13374f7f) |
| 2 | [b0a2562](https://github.com/eshamay/kaybee/tree/b0a25622a6941e5bb84fc96601b6263be3715139) |
| 3 | [84590a2](https://github.com/eshamay/kaybee/tree/84590a226329d2d41357dd1e0775c1117b014d8a) |
| 4 | This checkout or [33f6f8a](https://github.com/eshamay/kaybee/tree/33f6f8ae03d557d1ba2c90067f95dc42c78d5cb2) |

Keep the original directory intact. For an older collection, open the matching revision in a separate directory and follow its README. A version number alone cannot confirm an intact database. If the layout differs, check a verified backup. Never edit the schema marker. There is no automatic migration or synchronization.

## Preview one collection

For a compact read-only response from another directory, run `python3 -I -B /absolute/path/kaybee/launcher.py status --kb /absolute/path/collection`. Use the actual physical paths. Run the same launcher with `search --kb /absolute/path/collection --kb-id K --base S --query Friday`, substituting the returned KB identity and snapshot. Keep both pins for the whole answer. If either changes, restart the investigation. Each invocation selects one KB.

The default response limit is 8,192 UTF-8 bytes including the final newline. Set `--preview-bytes` from 512 to 65,536. A shortened search reports whole omitted hits and a continuation offset. If a response cannot fit, request a smaller page or raise the limit. Reopen exact quotations before using them. Run the launcher with `--help` for supported reads. Ordinary CLI formatting remains unchanged.

## Run the tests

```sh
python3 -B -m unittest discover -s tests -v
python3 -B -m tests.gallery
python3 -B -m kaybee --help
```

The minimum Python version is 3.11. This reader was exercised on Python 3.14.6 with SQLite 3.53.4. A full run on 3.11 remains unverified. Set `KAYBEE_POPPLER_BIN` to the trusted physical directory containing `pdfinfo` and `pdftotext` without symlink components to include the optional PDF integration test.

The tests use synthetic fixtures and temporary directories. See [contributor guidance](AGENTS.md) for the contracts they protect.
