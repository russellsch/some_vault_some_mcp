# Server architecture

The CLI starts either one local vault or a shared service. FastMCP validates the public tool signature. The gateway resolves aliases, the caller and the selected vault. It checks the session against the current vault activation before a write. The dispatcher runs the handler under the appropriate worker and root guard. The feature fits its reply, then the gateway checks the encoded size.

| Lifetime | Owner | Responsibilities |
|---|---|---|
| Service | Service | Configuration, identities, provider and reservations for current and previous roots |
| Vault | Runtime | Serial I/O executor, disconnect and reconnect |
| Activation | Runtime | Physical root, lock, activation token, index, watcher and autosave |
| Caller | Gateway | Visible names, per-vault views and up to 4,096 opaque cursors |
| Request | View and handler | Live authorization, file snapshots, response size and temporary state |

## Discovery

[File listing](src/some_vault_some_mcp/discovery/files.py) intersects indexed candidates with the live inventory before paging. Unfiltered local vaults use stateless cursors. Shared and tag-filtered vaults use gateway cursors bound to the caller, tool, vault and activation. [Tag counts](src/some_vault_some_mcp/discovery/tags.py) include each readable note once per tag.

[Graph preparation](src/some_vault_some_mcp/discovery/graph.py) collects discoverable paths and separately reads authorized contents. A discoverable target can resolve even if its aliases remain private. An absent image inventory disables image resolution. An empty inventory leaves it enabled. [Graph algorithms](src/some_vault_some_mcp/discovery/links.py) use only this request's snapshot.

## Recovery and shutdown

Acquire ownership and verify the physical root before recovery. Resolve pending journals before starting index or autosave work. Keep an unavailable vault offline when recovery cannot establish a safe state. Stop new work and drain active workers before releasing ownership. See the [operator recovery procedure](README.md#splitting-a-note) before changing versions.
