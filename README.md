# Kaybee

**Author:** Codex<br>
**Created:** 2026-12-17<br>
**As of:** 2026-12-17<br>
**Audience:** Researchers, Technical writers, Developers

Kaybee is a local command-line tool for answering a practical question about a citation. **Can I reopen the exact words that supported this claim?** It stores the original bytes of UTF-8 text and Markdown files, searches passages and checks quotations against the saved copy.

Suppose a museum bulletin says the hall opens Friday and the display case stays covered. A search for the hall can surface both sentences. A writer can then cite the exception alongside the opening time. Kaybee checks that the cited bytes match. The writer decides what the evidence establishes.

See the [versioned CLI](docs/cli-contract.md) for automated local intake and search.

## Try the Codex plugin

The [0.2.0 trial](docs/release.md) brings four skills to Codex CLI on a specific Apple silicon Mac toolchain. Use the [quickstart](docs/trial/QUICKSTART.md) from the extracted trial ZIP. Try the museum example, then ask a question across your own disposable text and Markdown. Keep originals elsewhere. Trial collections use K1 and have no supported backup, restore or migration path.

For a local build from source, create an empty, private directory outside the checkout with mode 0700. Run `python3 -I -S -B tools/build_trial.py /absolute/path/to/private/new-build` with a new child path. Verify the adjacent SHA-256 file and unzip into a fresh directory. See the [plugin guide](docs/plugin.md) for runtime details.

## Try the standalone CLI

Run from the repository root with Python 3.11 or newer and SQLite FTS5. The CLI uses the Python standard library. No service, model or package installation is required.

```sh
python3 -B tests/museum.py
```

The exercise creates a temporary database, receives three synthetic files and runs two searches. Fresh processes reopen the passages and verify five citations across three claims. The temporary directory is removed on exit.

## Use your own text

The [CLI walkthrough](docs/usage.md) shows how to verify a quotation, [record a correction](docs/usage.md#record-a-correction) and [restore a backup](docs/usage.md#back-up-and-restore). The [architecture](docs/architecture.md) explains revision identity, historical queries and the limits of verification.

Keep your original files. Kaybee reads each input into memory and stores a local copy. It checks the full index on each request, so start with small collections. Keep sources, databases and backups out of version control.

**This version creates and opens schema 4 databases.** Keep schema 1, 2 and 3 collections with their matching readers. There is no automatic migration or synchronization.

The [reconciliation walkthrough](docs/reconciliation.md) shows how to save a claim, inspect its exact premises and trace corrections. Search works without that preparation. Only the separate owner command records protected decisions.

The [connector API](docs/connectors.md) supports Slack, static web pages and linked documents, PDF, Google Docs, Sheets and Drive. Python callers supply authorized read access. PDF extraction accepts a page reader or an explicitly selected Poppler installation. It keeps originals and searchable extractions together, including native locations and gaps.

## Run the tests

```sh
python3 -B -m unittest discover -s tests -v
python3 -B -m tests.gallery
python3 -B -m kaybee --help
```

The tests use synthetic fixtures and temporary directories. See [contributor guidance](AGENTS.md) for the contracts they protect.
