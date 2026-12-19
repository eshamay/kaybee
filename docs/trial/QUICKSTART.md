# Kaybee 0.2.0 · First trial

**Try a correction.** Ask about a museum visit, change the opening time and check what happens to the answer. Then try the same workflow with your own throwaway text and Markdown.

Use only disposable, non-sensitive files. Keep your originals elsewhere. A hosted Codex session can send and retain requests and evidence. There is no supported backup or recovery. The local trial expires after 24 hours.

## 1. Check your Mac

You need an Apple silicon Mac with Codex CLI 0.178.0 on PATH and Homebrew CPython 3.14.6 linked to SQLite 3.53.4. The commands use the pinned interpreter. No checkout or additional Python packages are needed.

If you have the ZIP and its adjacent checksum, run these commands from their folder. Choose a new destination. If you already unpacked the ZIP, open a terminal in the folder containing `marketplace` and skip this block.

```sh
shasum -a 256 -c kaybee-trial-0.2.0.zip.sha256
unzip kaybee-trial-0.2.0.zip -d "Kaybee Trial"
cd "Kaybee Trial"
```

Continue only after the checksum reports OK. Keep the extracted folder in place during the trial, including the hidden catalog inside `marketplace/.agents`.

## 2. Open two terminals

**Terminal A** stays in the extracted folder. Run these commands one at a time and stop on the first error. Setup creates a new profile, registers the local marketplace, installs and enables the plugin and configures the foreground request tool. Choose an unused name under `/private/tmp`. If you change it, use the same name in both terminals.

```sh
PYTHON=/opt/homebrew/Cellar/python@3.14/3.14.6/Frameworks/Python.framework/Versions/3.14/bin/python3.14
"$PYTHON" -I -S -B marketplace/plugins/kaybee/setup_trial.py --check
"$PYTHON" -I -S -B marketplace/plugins/kaybee/setup_trial.py /private/tmp/kaybee-try
export CODEX_HOME=/private/tmp/kaybee-try/codex
"$PYTHON" "$CODEX_HOME/kaybee.py" exhibit create
```

**Terminal B** runs Codex from the new trial directory, away from other projects. A fresh profile may require normal sign-in to use a hosted model. Use your approved account only if you want that interaction.

```sh
export CODEX_HOME=/private/tmp/kaybee-try/codex
cd /private/tmp/kaybee-try
codex --no-daemon
```

In Codex, select the Kaybee skill from the skill picker or paste the request below. If asked to permit a tool call, check that it is the Kaybee request tool and matches your request.

> $kaybee:kaybee-create Submit the prepared create. Show the collection and its status.

**Use one change at a time.** Terminal A prepares a selection. Codex in Terminal B submits it. Wait for its receipt before the next change. Keep file paths and file contents out of chat. If a reply is missing, ask for the receipt of the last prepared change before doing anything else.

## 3. Take the museum tour

For each row, run the command in A, then send the request in B.

| Terminal A | Codex in Terminal B |
|---|---|
| `"$PYTHON" "$CODEX_HOME/kaybee.py" exhibit bulletin` | `$kaybee:kaybee-add-source Submit the prepared add.` |
| `"$PYTHON" "$CODEX_HOME/kaybee.py" exhibit catalog` | `$kaybee:kaybee-add-source Submit the prepared add.` |

Now ask Codex these questions.

> $kaybee:kaybee-ask Can we promise a Friday view of Bowl 7? Quote both reports. Who actually saw it?

> $kaybee:kaybee-draft Show the visitor message and shorter edit with their supporting passages.

The hall plans to open Friday. Case 4 stays covered. The catalog has no date, and neither report establishes a visit.

In A, run `"$PYTHON" "$CODEX_HOME/kaybee.py" exhibit correction`. In B, request `$kaybee:kaybee-add-source Submit the prepared correction.` Ask both questions again. Look for the new noon restriction and continued uncertainty. The replacement no longer gives a Hall opening time.

## 4. Try your own reports

The following sequence creates a separate collection. Start with the supplied samples or substitute your own disposable files. Use a distinct label per source. Each file must be searchable UTF-8 text with a `.txt`, `.md` or `.markdown` extension and at most 16 KiB. Use plain files and quote paths with spaces.

| Terminal A | Codex in Terminal B |
|---|---|
| `"$PYTHON" "$CODEX_HOME/kaybee.py" trial create` | `$kaybee:kaybee-create Submit the prepared create.` |
| `"$PYTHON" "$CODEX_HOME/kaybee.py" trial add Ridge samples/ridge.md` | `$kaybee:kaybee-add-source Submit the prepared add.` |
| `"$PYTHON" "$CODEX_HOME/kaybee.py" trial add Shuttle samples/shuttle.txt` | `$kaybee:kaybee-add-source Submit the prepared add.` |

> $kaybee:kaybee-ask When does the first Saturday shuttle arrive? Can anyone enter the tower? Show the source, revision, quote and byte range for each claim. Is the fare known?

> $kaybee:kaybee-draft Draft a short visitor note and a shorter edit. Retain “volunteers only” in both. Check the citations for both versions.

Expect 09:30, a tower reserved for volunteers and no fare information. The reader judges meaning. Drafts are temporary previews. Save anything you want to keep separately.

| Terminal A | Codex in Terminal B |
|---|---|
| `"$PYTHON" "$CODEX_HOME/kaybee.py" trial observe Shuttle samples/shuttle.txt` | `$kaybee:kaybee-add-source Submit the prepared unchanged observation.` |
| `"$PYTHON" "$CODEX_HOME/kaybee.py" trial correct Shuttle samples/shuttle-update.txt` | `$kaybee:kaybee-add-source Submit the prepared full replacement.` |

Ask the questions again. The first arrival moves to 11:00. The tower rule still applies. Ask for a fresh draft. The earlier wording is now stale.

## 5. Return or finish

- To restart Codex, repeat Terminal B’s commands. To switch between existing collections, use `"$PYTHON" "$CODEX_HOME/kaybee.py" exhibit select` or `"$PYTHON" "$CODEX_HOME/kaybee.py" trial select` in A. Check status before continuing.
- A replacement puts current answers on hold. If a replacement file is rejected, prepare a valid full replacement for the same source and submit it. If the outcome is uncertain, check the original receipt. Leave an unresolved trial intact and start a new profile if needed.
- Keep within 100 events and 1 MiB of received text. One event and 16 KiB are reserved for correction. Repeated observations count too.
- Exit Codex first. In A, run **one** command below. Disablement stops requests. Removal also removes the installed plugin. Both leave the trial profile, marketplace registration, reports and original files in place.

```sh
"$PYTHON" "$CODEX_HOME/kaybee.py" disable
```

Or remove the plugin.

```sh
"$PYTHON" "$CODEX_HOME/kaybee.py" remove
```

Close both trial terminals to return to your normal environment. For scope and limitations, see RELEASE.md in the ZIP. Use FEEDBACK.md to capture any surprising result without exposing your files.
