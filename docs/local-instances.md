# One folder per local Kaybee instance

Use this foreground Python API with synthetic evidence on the [K1 target](local-format.md). The [gateway client](plugin.md) receives an approved operation over a socket. Only the owner process opens a workspace. This source checkpoint has no installer, automatic migration or personal-use mode.

## Exercise the complete path

From a disposable source copy with a private temporary directory outside it, run

```sh
python3 -B -m unittest -v tests.test_instances
```

[The examples](../tests/test_instances.py) use synthetic approvals. They create two distinct folders, submit approved changes, start another owner process, run a staged MCP search and recover a verified copy. The tests need permission to bind Unix sockets. No model session or registration is required.

## Choose and open a workspace

Supply a fresh absolute physical path with an existing trusted parent. Keep the path short enough for the Mac to bind a Unix socket inside it. Use a private, unsynced directory. Reuse, nested instances, path traversal, links and moving the folder to another path are unsupported.

```text
Garden/
  .kaybee-owner/       lock, registry and original collection
  .witness/current     latest selection, policy, pending intent and holds
  .witness-pin         local restart record
  backups/             plaintext snapshots and manifests
  recovered-<id>/      a fresh child after a restore
  gateway.sock         present while the listener is open
```

The owner supplies the expected peer UID and an externally verified deployment predicate. These are trusted inputs. An unconditional test callback cannot establish deployment integrity.

1. Use `Instance.create(path, purpose, expires=deadline, peer_uid=uid, deployment=verified)` from `kaybee.local.instance`. The deadline is an absolute UTC nanosecond value within 24 hours. Creation reserves the folder and initializes the witness. The collection starts empty and still requires an explicit create operation.
2. Use `instance.describe()` to inspect the stable workspace identifier and state. Compare the workspace before approving a request. A selected collection also reports the current store instance, pin, correction hold, backup status and last verified cutoff.
3. Prepare a creation ticket and separate lookup key with `instance.gateway.prepare("create", None, None, consent, expires=expiry)`. The trusted owner must approve the exact request. For subsequent operations follow [owner selection and read authorization](local-access.md). Keep the lookup key outside the client.
4. Use `with instance.listener() as server` to start the foreground endpoint. Pass the absolute address from `server.getsockname()` and the owner UID to the verified adapter launcher. For one expected request accept one connection and use `instance.gateway.offer(connection, ticket)`. Match the intended peer and operation. Repeat with a fresh owner decision per operation. Closing the listener disconnects the gateway and drops unused tickets. Use one owner process per workspace.
5. After restart, call `Instance(path, peer_uid=uid, deployment=verified)` with the original path and current trusted inputs. The owner validates the binding and selection. A previously clean backup is checked again on open. Opening can advance the clock floor and invalidate older sessions. Expiry and revocation survive restart.

## Interrupted requests and local copies

The owner automatically attempts a verified snapshot after creation and each accepted write. Use `instance.backup()` for another copy. A receipt does not establish backup success. Missing or damaged last protection can cause opening to fail. Inspect status on the next open. If backup is pending, writes stay blocked until verified protection succeeds.

If the state is pending, stop ordinary use. Call `instance.reconcile()` as owner. A committed write has one effect and requires a new receipt lookup. Proven absence needs new approval. Preserve journals, damaged originals and all ambiguous results. Never retry an uncertain change.

Use `instance.restore(consent)` for the latest verified snapshot. It disconnects the gateway and requires explicit approval before switching to a new child. Reopen after the attempt. A missing primary may require opening with `maintenance=True` for owner recovery only. The previous files remain. Restore preserves the workspace identity and current policy. The child receives a fresh store identity. See [recovery constraints](local-recovery.md).

Keep the witness and restart record outside snapshot restoration. If either disagrees, a `.witness-updating` marker remains or a socket survives a crash, preserve the folder for owner inspection. Never delete a marker or rebuild a pin to force a match.

**Local limits.** An older copy of the whole folder can rewind both records with the data. Losing the disk can lose all copies. A hidden name offers no confidentiality. The snapshots are unencrypted. Independent storage, key custody, physical crash behavior and isolation from other processes under the same account remain unverified.
