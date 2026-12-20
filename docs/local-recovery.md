# Owner recovery exercises for K1

Use this API only with disposable synthetic evidence on the [K1 runtime](local-format.md#selection-and-transactions). The module runs from the source checkout. The gateway client and its skills have no maintenance commands.

**All copies here are plaintext.** The controller, witness and storage run under one account. A successful exercise proves neither encrypted custody nor recovery after losing that account, the witness or the device. Durable use would require separately managed encrypted storage, independent recovery access, a protected current checkpoint and recovery tests through the deployed owner interface. Keep original files and owner writing separately.

## Configure the synthetic owner

Use one fresh synthetic profile with its own external lock and current permissions for status, receipt, search, passage and the intended writes. Create an empty physical sibling directory owned by the operator with mode 0700. Pass its absolute path to `kaybee.local.recovery.Vault(directory)`. Keep profile, collection and snapshot paths separate. The controller refuses links and requires private files. All cooperating writers must use the same profile and lock.

Pass `protect=vault.backup` to `gate.locked(root, operation, protect=vault.backup)` from the initial create grant onward, including submission, reconciliation and activation. Use sessions only inside the lock context. The owner process supplies the trusted protection callback and consent function. Session publication and activation hooks are internal to this controller. Never expose them, a live session or its mutable state through a model, tool or caller-controlled callback. The same account can bypass these cooperative checks by editing files or running arbitrary code. The [synthetic examples](../tests/test_local_recovery.py) show the call order. A successful write returns its durable receipt separately from the result of copying it.

| Owner task | Call under the controller lock |
|---|---|
| Verify a fresh full snapshot before an upgrade or retry a failed copy | In a status session, call `vault.backup(session)`. Check the resulting checkpoint before proceeding. |
| Diagnose damaged projections | In a status session, call `vault.repair(session, destination)` with a new sibling path. Inspect the returned selection on the isolated clone. |
| Diagnose an interrupted append with a rollback journal | In a receipt session with the recorded intent, call `recover_journal(session, destination)` for a fresh sibling path. Preserve the original database, journal and pending intent. |
| Restore the latest verified state | In a status session, call `vault.restore(session, consent)`. The owner callback must approve the exact activation digest by returning `True`. If the original collection is missing, the owner must explicitly open this status session with `maintenance=True`. |

## Check protection separately from the receipt

The owner holds the controller lock while checking the live collection, writing a full database snapshot and separate manifest, then reading the copy back through `vault.read(snapshot_id)` and independently verifying it. Each attempt uses fresh paths `<id>/local.sqlite3` and `<id>.json`. The manifest binds the database hash, collection, issuer lineage, cutoff, tip, event and original hashes, receipts, coverage and search checks. Verification replays the whole chain and checks keys, positions, direct term seeks and reverse links. On a nonempty collection it also compares the ranked results for one current word against a scan and probes a miss. This sample cannot establish relevance or exhaustive query coverage.

Under lock, inspect `session.w["protection"]`. Its `last` checkpoint gives the verified snapshot ID, database and manifest hashes, instance, tip and event cutoff. An initial `None` means there is no verified copy. The flag `encrypted` is always false. Copies accumulate without rotation. Budget for all retained databases, manifests, active files, journals and recovery clones. Verification includes repeated full scans and reads an entire snapshot into memory.

A committed change is exposed until copy verification and checkpoint publication finish. If `dirty` is true, preserve all files and keep new writes blocked. Read the original receipt if currently permitted. Retry an explicit backup of the verified current state. A previously verified snapshot can be used again only if its hashes, instance, lineage, cutoff, receipts and tip still match the current checkpoint. If the latest state cannot be proved, report the last verified cutoff and the gap. Never silently select an older snapshot.

## Diagnose before switching

Ordinary opens reject unexpected files, including journals. For a pending operation with a clean layout, the owner can use `session.reconcile()` under a receipt lock to check the exact intent without submitting it again. With a journal, only SQLite on the fresh diagnostic copy may handle rollback. An incomplete header, possible multi-database journal or unverified result requires a stop. A verified pre-state or matching one-effect post-state on the copy leaves the original pending. Preserve incomplete attempts. Use a new destination for each attempt and stop on ambiguous outcomes.

Repair requires a verified current snapshot. It compares the active collection header, original bytes and ordered events to that snapshot, then rebuilds windows, positions, edges and indexes on a fresh database. Primary damage requires restore from a known good copy. Neither repair nor journal diagnosis switches the active collection or gives a clone write authority.

Restore prepares a new instance and verifies the unchanged issuer prefix before activation. The owner approves under the stable profile lock. The controller advances the authority epoch and snapshots the child. Current permissions, expiration and correction holds remain outside the copy. Recheck the selected instance, protection status and current pin after any interruption. Preserve mismatched registry and witness files for owner review. Never derive permission from the restored database.

After activation, use the receipt handle for a lost reply, and check the quotation at its original cutoff and issuer. Compare current search and historical standing before drafting again. Old pins, prepared mutations and stale drafts require fresh review. Keep the parent and every failed copy intact.
