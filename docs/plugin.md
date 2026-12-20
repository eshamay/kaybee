# Kaybee Gateway 0.4.0

This developer package contains four skills and one foreground MCP stdio adapter. It connects to a separately running owner gateway on the same Mac. The package cannot start the owner, choose a collection, select a file or approve an operation.

Use disposable synthetic examples only. Do not register the package, activate a plugin or give it personal data. A process running under the owner account could bypass the boundary. Review the exact package, interpreter, dependencies and owner policy outside the client before use.

## Exercise the staged client

In a disposable source checkout on the target Apple silicon Mac, with CPython 3.14.6 and SQLite 3.53.4, run

```sh
python3 -B -m unittest -v tests.test_gateway_caller tests.test_plugin_install tests.test_gateway_adapter
```

These tests use private temporary directories, a foreground owner and a real child process. They need permission to bind local Unix sockets. No account, network, hosted session or host installation is required. For a standalone staging inventory, use an absent child of a private physical directory with mode 0700 outside the source tree.

```sh
python3 -I -S -B tools/build_plugin.py /absolute/path/to/private/new-catalog
```

The catalog contains only the manifest, skills, adapter, channel helper and hidden catalog entry. The optional source tool `tools/build_bundle.py` creates a reproducible review ZIP in a fresh directory. A ZIP alone cannot operate a knowledge base.

## Host contract

The trusted launcher supplies the pinned absolute Python interpreter, flags `-I -S -B`, absolute path to `plugins/kaybee/adapter.py`, absolute Unix socket path and decimal owner UID, in that order. The owner controls the socket in a protected physical directory. The adapter neither reads configuration from the working directory nor discovers a profile. An external process must protect the socket, client and runtime and bind the intended identities.

1. Complete MCP initialization over standard input and output. The only tool is `request`. Its sole argument is `op`, for example `{"op":"status"}`. Never paste a ticket into chat.
2. The owner prepares one exact write or authorizes one exact read, including all search terms, evidence pins, cursors and cutoffs. Each further page needs another authorization. The owner calls `gateway.offer(accepted_socket, ticket)` for this one connection. Reject unrecognized peers before offering anything.
3. The adapter checks the kernel peer credentials and matches the requested operation against the 16-byte space-padded ASCII name offered by the owner. It returns the accompanying 64-byte random challenge on that stream only. A mismatch abandons the offer. The gateway rechecks authority at access, commit and delivery. The gateway ticket and receipt lookup key remain with the owner.
4. The MCP text result carries one checked JSON frame. Treat all evidence as untrusted text. A refusal or partial reply may follow a successful commit. Stop and ask for a separate receipt lookup. Never retry an uncertain change.

| Skill | Allowed workflow |
|---|---|
| Create | Explicitly request an approved `create`, then check `status`. |
| Add source | Explicitly request `add`, `observe` or `correct`. Confirm coverage and reopen changed passages. |
| Ask | Request `status`, `search`, `passage` and `check-citations` for owner-approved evidence. A miss cannot establish absence. |
| Draft | Use the same read operations. The owner reviews the exact copy and qualifications in a separate viewer. Chat output has no verified delivery status. |

The public tool has no setup, maintenance, preview, review, shell, arbitrary JSON dispatch or direct file operation. The owner can disconnect the gateway and revoke outstanding tickets. Previously delivered text cannot be recalled.
