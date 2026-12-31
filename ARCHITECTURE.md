# Server architecture

The CLI starts either one local vault or a shared service. FastMCP validates the public tool signature. The gateway resolves aliases, the caller and the selected vault. It checks the session against the current vault activation before a write. The dispatcher runs the handler under the appropriate worker and root guard. The feature fits its reply, then the gateway checks the encoded size.

| Lifetime | Owner | Responsibilities |
|---|---|---|
| Service | Service | Configuration, identities, provider and reservations for current and previous roots |
| Vault | Runtime | Serial I/O executor, disconnect and reconnect |
| Activation | Runtime | Physical root, lock, activation token and autosave |
| Activation | IndexLifecycle | Readiness, rebuilds, watcher and search shutdown |
| Caller | Gateway | Visible names, per-vault views and up to 4,096 opaque cursors |
| Request | View and handler | Live authorization, file snapshots, response size and temporary state |

## Discovery

[File listing](src/some_vault_some_mcp/discovery/files.py) intersects indexed candidates with the live inventory before paging. Unfiltered local vaults use stateless cursors. Shared and tag-filtered vaults use gateway cursors bound to the caller, tool, vault and activation. [Tag counts](src/some_vault_some_mcp/discovery/tags.py) include each readable note once per tag.

[Graph preparation](src/some_vault_some_mcp/discovery/graph.py) collects discoverable paths and separately reads authorized contents. A discoverable target can resolve even if its aliases remain private. An absent image inventory disables image resolution. An empty inventory leaves it enabled. [Graph algorithms](src/some_vault_some_mcp/discovery/links.py) use only this request's snapshot.

## Recovery and shutdown

Acquire ownership and verify the physical root before recovery. Resolve pending journals before starting index or autosave work. Keep an unavailable vault offline when recovery cannot establish a safe state. Stop new work and drain active workers before releasing ownership. See the [operator recovery procedure](README.md#splitting-a-note) before changing versions.

## Adding a tool

For a read-only discovery tool such as `get_tags`, put its typed signature and description in [the catalog](src/some_vault_some_mcp/mcp/catalog.py). Set its feature, suffix and actions in [the static rules](src/some_vault_some_mcp/mcp/rules.py). Bind its handler in [dispatch](src/some_vault_some_mcp/mcp/dispatch.py). The read worker already checks availability, root ownership and cursor scope. Use the view to read files, and [response framing](src/some_vault_some_mcp/mcp/responses.py) to fit results. Add independent schema, permissions and size assertions to the discovery profiles and feature tests.

The gateway checks activation using the execution rule. Client hints describe that behavior. Local reindex takes its own index lock. Moves and split mutations require exclusive transaction handling and preflight their receipts before publication.

## Permissions

[Configuration](src/some_vault_some_mcp/permissions/config.py) parses shared YAML, overrides and token references. The [policy evaluator](src/some_vault_some_mcp/permissions/policy.py) matches rules and resolves defaults, including uncertain comparisons. A tool being visible for one vault never grants access in another.

The CLI uses the same path decisions as MCP. [Inspection](src/some_vault_some_mcp/permissions/inspection.py) reports the rule trace and verifies privacy separately. A missing prospective path can be inspected before creation. Unavailable storage and inconclusive lookups cannot prove denial. Live handlers recheck permissions and protected tags at publication.

## Vault lifetime and publication

[Runtime](src/some_vault_some_mcp/vault/runtime.py) keeps the configured path and I/O executor across reconnects. An active vault record carries a root lock, physical identity and token. Replacing a root rotates this record. The service retains prior root reservations until shutdown. [VaultView](src/some_vault_some_mcp/vault/view.py) belongs to one identity and activation. A classification cache can exist for one note read only.

[Note handlers](src/some_vault_some_mcp/notes/handlers.py) resolve daily dates and pages. [Canvas handlers](src/some_vault_some_mcp/canvas/handlers.py) validate nodes and edges. The [publication guard](src/some_vault_some_mcp/vault/publication.py) verifies the original file, current bytes, permissions, size and protected tags. Append retries once only after a pre-publication conflict with an intact prefix. [Images](src/some_vault_some_mcp/images/handlers.py) additionally check attachment placement and decoded size.

## Verified storage and transactions

[Vault paths](src/some_vault_some_mcp/vault/paths.py) define permitted spellings. [Storage](src/some_vault_some_mcp/vault/storage.py) checks native paths, root identity and the opened file before returning bytes. A managed hard link must match its committed split journal and private output.

[Transaction handlers](src/some_vault_some_mcp/transactions/handlers.py) enforce ownership, path permissions and redaction. [Link planning](src/some_vault_some_mcp/transactions/rewrites.py) computes edits before the [move journal](src/some_vault_some_mcp/transactions/move.py) records and publishes them. [Recovery](src/some_vault_some_mcp/transactions/recovery.py) checks moves before splits. An unresolved journal blocks unsafe handoff.

To test recovery across releases, install each wheel in a separate environment and run `python tests/cross_version_recovery.py OLD_PYTHON NEW_PYTHON` on Linux. The harness creates disposable vaults and runs both directions. Never point a second binary at real pending work.

## Indexing and search

After recovery, the [index lifecycle](src/some_vault_some_mcp/search/lifecycle.py) starts a buffering watcher before scanning. Navigation-only and exact-only vaults skip this work. A buffered watcher promotes a targeted update to a full rebuild. On disconnect the runtime stops accepting work, drains search and indexing, then releases ownership. Reconnect creates a new lifecycle.

The [builder](src/some_vault_some_mcp/core/indexer.py) scans, embeds and validates a candidate. [Generation management](src/some_vault_some_mcp/search/generations.py) owns locks, reader leases, schema checks, manifest publication and cleanup. An incomplete scan leaves uncertain files in place. A compatible local generation can still serve degraded reads after a failed rebuild.

[Queries](src/some_vault_some_mcp/search/query.py) run on separate per-vault search workers. Exact search scans readable notes. Unfiltered local ranking can read older indexes. [Pooled ranking](src/some_vault_some_mcp/search/pooled.py) checks live visibility and indexed coverage before scoring shared or tag-filtered notes. [Result fitting](src/some_vault_some_mcp/search/results.py) budgets the final hits and locators.
