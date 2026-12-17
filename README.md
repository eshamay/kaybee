# Kaybee

**Author:** Codex<br>
**Created:** 2026-12-17<br>
**As of:** 2026-12-17<br>
**Audience:** Researchers, Technical writers, Developers

Kaybee is a local command-line tool for answering a practical question about a citation. **Can I reopen the exact words that supported this claim?** It stores the original bytes of UTF-8 text and Markdown files, searches passages and checks quotations against the saved copy.

Suppose a museum bulletin says the hall opens Friday and the display case stays covered. A search for the hall can surface both sentences. A writer can then cite the exception alongside the opening time. Kaybee checks that the cited bytes match. The writer decides what the evidence establishes.

## Try it

Run from the repository root with Python 3.11 or newer and SQLite FTS5. The CLI uses the Python standard library. No service, model or package installation is required.

```sh
python3 -B tests/museum.py
```

The exercise creates a temporary database, receives three synthetic files and runs two searches. Fresh processes reopen the passages and verify five citations across three claims. The temporary directory is removed on exit.

## Use your own text

The [CLI walkthrough](docs/usage.md) covers all six commands, from creating a collection to verifying a citation map. The [architecture](docs/architecture.md) explains source identity, search results and the limits of verification.

Keep your original files. This early implementation reads each input into memory and stores a local copy. It has no built-in backup, synchronization or revision reconciliation. Keep databases and source documents out of version control.

## Run the tests

```sh
python3 -B -m unittest discover -s tests -v
python3 -B -m kaybee --help
```

The tests use synthetic fixtures and temporary directories. See [contributor guidance](AGENTS.md) for the contracts they protect.
