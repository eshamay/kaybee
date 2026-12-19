# Kaybee 0.2.0 trial

Ask Codex a question across a few local files, inspect the quoted passages and check how a correction changes your draft. This build adds a local file selector, a foreground request tool and a packaged setup command. The fixed museum example and your trial files use separate collections.

## What to try

- Create a collection and add one UTF-8 file at a time. Record unchanged observations separately. A full replacement gives a source a new revision.
- Ask for a source label, revision, exact quote and byte range. The range starts at the first included byte and ends just after the last byte.
- Request a draft and shorter edit, inspect supporting passages, change one source and ask again. Check that exceptions and unknowns survive shortening.

## Scope

Use the included quickstart on an Apple silicon Mac with Codex CLI 0.178.0 and the pinned Homebrew Python 3.14.6 and SQLite 3.53.4 runtime. The prerequisite check tests the local installation. This ZIP contains no interpreter, hosted model, login or source repository. A fresh profile may need normal Codex sign-in for interactive model use. A hosted model may receive and retain your requests and evidence.

This is a disposable, single-user trial. Keep a separate original of every file. The local selection lasts 24 hours. Start a fresh trial after expiry. Plan for one active request at a time, up to 16 KiB per source, 100 intake events and 1 MiB total received text. One event and 16 KiB are reserved for correction. Repeated observations consume capacity too.

Search uses literal terms. A miss does not establish absence. Quote checks compare bytes. A reader still needs to judge meaning, scope and missing evidence. Drafts are temporary previews and detached copies can become outdated.

Use non-sensitive examples only. There is no assurance of isolation, erasure, backup, recovery after a crash, restore or migration. Deactivation does not erase stored files. Never use this trial as your only copy of a source or draft.
