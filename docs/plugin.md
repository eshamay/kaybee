# Kaybee for Codex CLI

[Run the trial](trial/QUICKSTART.md) from an extracted Kaybee 0.2.0 ZIP. The four skills use a foreground local tool to act on a specific collection. [Release notes](release.md) describe limitations. Choose non-sensitive, disposable examples only. Hosted Codex may receive and retain text and evidence. Keep original files separately.

## Install in a fresh profile

Use an Apple silicon Mac with Codex CLI 0.178.0 on PATH and the pinned Homebrew Python 3.14.6 linked to SQLite 3.53.4. Choose an unused directory under `/private/tmp`. From the extracted folder, run each command separately.

```sh
PYTHON=/opt/homebrew/Cellar/python@3.14/3.14.6/Frameworks/Python.framework/Versions/3.14/bin/python3.14
"$PYTHON" -I -S -B marketplace/plugins/kaybee/setup_trial.py --check
"$PYTHON" -I -S -B marketplace/plugins/kaybee/setup_trial.py /private/tmp/kaybee-try
export CODEX_HOME=/private/tmp/kaybee-try/codex
```

The check exercises the packaged runtime and checks the CLI version. Setup registers the local marketplace and adds `kaybee@kaybee-local`. Adding the plugin enables it immediately. The launcher uses the returned installation path and checks that one version is present. It registers the `kaybee` stdio MCP server in this new profile only. Keep the extracted marketplace intact. Leave any partial setup in place and start with a fresh location.

The data lives in the separate `reports` directory under the same trial folder. Setup and the caller run under the same account as Codex. They cannot guarantee isolation, prevent local replacement, erase every copy, restore data or recover an interrupted operation. An expired selection requires a new trial. Neither collection is suitable for important material.

## Prepare locally, submit through Codex

Use the terminal with the profile selected to prepare one change. Use a second terminal with the same `CODEX_HOME`, switch to the trial folder and run `codex --no-daemon`. Select the named skill and explicitly request that it submit the prepared operation. No file paths, approval phrases or JSON are needed in chat.

| Local arguments after `"$PYTHON" "$CODEX_HOME/kaybee.py"` | Request in Codex |
|---|---|
| `exhibit create` or `trial create` | `$kaybee:kaybee-create Submit the prepared create.` |
| `exhibit bulletin`, then `exhibit catalog` | After each selection, request `$kaybee:kaybee-add-source Submit the prepared add.` |
| `trial add LABEL PATH` | `$kaybee:kaybee-add-source Submit the prepared add.` |
| `trial observe LABEL PATH` | Ask the same skill to submit an unchanged observation for the same source. |
| `exhibit correction` or `trial correct LABEL PATH` | Ask the same skill to submit the prepared full replacement. |
| `exhibit select` or `trial select` | Return to an existing collection. Check status before continuing. |

Preparation selects the collection and records one local request. Wait for the receipt before preparing anything else. The caller binds that request to its handle. An identical repeat returns the same receipt. For missing replies, ask for the last receipt first. Stop on an unknown outcome. Never silently switch profiles or retry under a new identity.

For trial files, use one explicit label per source and an ordinary UTF-8 text or Markdown file. See [K1 limits](local-format.md). Preparation of a correction can block current answers before the file is read. If an invalid replacement leaves a hold, supply a valid complete replacement with the exact original label and submit it. If the original label is unknown, a hold may remain unresolved. Keep that trial intact.

Ask `$kaybee:kaybee-ask` a question spanning the reports. Ask for source labels, exact quotations, revision IDs, byte ranges, cutoff, conflicts and unknowns. Ask `$kaybee:kaybee-draft` for a draft and a shorter edit that retain the decisive qualifications. Inspect the [support](local-writing.md) for both. Repeat after a correction. Older detached copies can be stale.

## Request tool reference

The server exposes only `request`. Each call takes `op` plus the fields below. Replies identify the profile and include the checked result. Changes and receipt lookups also return the handle. A tool refusal means the caller did not confirm success.

| Operation | Arguments |
|---|---|
| `create`, `add`, `observe`, `correct` | No extra fields. Local preparation must match. |
| `receipt` | Optional previously returned `handle`, otherwise the last selected handle. |
| `status` | None. Retain `result.pin` for evidence reads. |
| `search` | `pin`, literal `words`, optional `cursor` and integer `cutoff`. Repeat the same words on subsequent pages. |
| `passage` | `pin`, `revision`, UTF-8 byte offsets `start` inclusive and `end` exclusive, optional `cutoff`. |
| `check-citations` | `pin`, complete unmodified passage results in `citations`, optional `cutoff`. |
| `preview` | Current `pin` for the Exhibit visitor message and shorter edit. |
| `preview-draft` | Current trial `pin`, distinct `citations`, `draft`, shorter `short` and nonempty `caveats` list of literal qualifications present in both. |

The caller launches the packaged `run.py` with the pinned isolated interpreter, supplies version 1 and checks each success frame's status, count, byte length and SHA-256. It returns a tool error for incomplete output. Recheck selection and status after each assembly. An exact byte match does not prove that an answer is true. Previews leave reader judgment, delivery and meaning unchecked.

## Disable or remove

Exit Codex. In the preparation terminal, run `"$PYTHON" "$CODEX_HOME/kaybee.py" disable` to stop requests and disable the plugin. Alternatively run `"$PYTHON" "$CODEX_HOME/kaybee.py" remove` to also remove the installed plugin. Both retain the local marketplace registration, reports, profile and original files. Close the trial terminals.

## Build from source

From the checkout root set `OUTPUT` to a fresh absolute physical directory name under a private 0700 folder. Use the same interpreter as above.

```sh
"$PYTHON" -I -S -B tools/build_plugin.py "$OUTPUT"
```

This stages only the marketplace. The builder compares [the inclusion list](../tools/plugin-files.txt), paths, modes, lengths and digests to the sources, then adds the hidden catalog. Never register the checkout. The stage inventory cannot establish what a client installed. For the complete ZIP, see [the bundle builder](../tools/build_trial.py).
