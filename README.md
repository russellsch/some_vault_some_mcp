# some-vault-some-mcp

MCP server that gives AI models read/write access to Obsidian vaults with semantic search, link graph analysis, canvas manipulation, and incremental indexing.

Built on FastMCP + LanceDB. Embeds notes locally with fastembed (nomic-embed-text-v1.5-Q, 768 dims) by default — no server required. Optionally supports Ollama or OpenAI embeddings. Watches the vault filesystem and re-indexes on change.

Warning: This is a hot vibe coded mess, user beware

[Architecture and request flow](ARCHITECTURE.md)

## What it does

- Hybrid search - vector similarity (70%) + full-text keyword (30%), with overlap boost
- Semantic search - pure embedding-based retrieval
- Exact search - literal substring matching, optional case sensitivity
- Paged Markdown and daily reads, heading outlines and literal lookup
- Targeted edits and context patches, with previews and revision checks
- Read-only split plans and sibling-file splitting with guarded undo
- Shared vaults with identity-specific access, tool discovery and pooled search
- Note CRUD - create, read, append, prepend, move, delete (soft delete to .trash by default)
- Frontmatter parsing - YAML extraction, tag collection (frontmatter + inline #hashtags), property filtering
- Wikilink graph - backlinks, outlinks, orphan detection, broken link detection, BFS neighbor traversal (depth 1-5)
- Canvas CRUD - create, read, add/update/remove nodes and edges, grid auto-layout, dangling edge cleanup
- Daily notes - Moment.js-style date formatting, template support, reads Obsidian's daily-notes config
- Incremental indexing - filesystem watcher with 2s debounce and SHA-256 content change detection
- Atomic writes - temp file + POSIX rename, per-path asyncio locks
- Tool overrides - rename or disable any tool via YAML config (per-agent customization)

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) (for `uvx`)
- Git, only when optional Git autosave is enabled (included in the Docker image)

## Quick start

The server supports two modes. Use `VAULT_PATH` to serve one vault directly. Use `VAULT_CONFIG` for multiple vaults or per-identity permissions, even if the policy contains only one vault.

For multiple agents on a Linux workstation, [run one shared service with systemd](SYSTEMD.md). The setup below starts a single-vault server for one client. After connecting, you can add [shared memory instructions](#suggested-agent-instructions) to your clients.

Add this to your MCP client config (Cursor, Windsurf, Claude Code, etc.):

```json
{
  "mcpServers": {
    "obsidian-vault": {
      "command": "uvx",
      "args": ["some-vault-some-mcp", "serve", "--transport", "stdio"],
      "env": {
        "VAULT_PATH": "/path/to/your/obsidian/vault"
      }
    }
  }
}
```

That's it. `uvx` installs the package from PyPI on first run and keeps it cached.

For alternative embedding providers, add `--from` with extras:

```json
{
  "command": "uvx",
  "args": ["--from", "some-vault-some-mcp[ollama]", "some-vault-some-mcp", "serve", "--transport", "stdio"],
  "env": {
    "VAULT_PATH": "/path/to/your/obsidian/vault"
  }
}
```

Replace `[ollama]` with `[openai]` or `[gpu]` as needed.

### Single-vault SSE setup

If running the server separately (Docker, remote, etc.), use the SSE URL instead:

```json
{
  "mcpServers": {
    "obsidian-vault": {
      "url": "http://localhost:3789/sse"
    }
  }
}
```

### Running directly

```bash
VAULT_PATH=/path/to/vault uvx some-vault-some-mcp serve
```

First run builds a staged index generation and publishes it only after schema,
vector, and full-text validation. Subsequent starts scan content hashes and
publish incremental changes through staged generations too, so the last valid
generation remains available on failure. Readers hold a cross-process shared
lease while materializing results; publication and live cleanup take the
exclusive side, so completed databases retain only the active and previous
generations without dropping an in-flight reader's table.

### CLI flags

```
some-vault-some-mcp serve [--transport sse|stdio|http] [--host 127.0.0.1] [--port 3789] [--navigation-only | --reindex-force]
```

`--reindex-force` builds and validates a replacement generation without dropping
the active index first. It is required when embedding dimensions change. The server
also rebuilds automatically (one time) when it detects an index written by an
older storage format.

Use `serve --navigation-only` to run just note reads, resources, outlines, sections and lookup. This mode skips the embedding provider, database, watcher and split recovery. It never exposes writers. It still honors authentication, vault access rules and tool overrides.

The first run with schema v4 rebuilds older indexes to record source offsets and embedding settings. Ranked search can use a verified generation during a rebuild. If the embedding identity is missing or incompatible, wait for a fresh build. Exact search and live reads remain available. Exact search warns when it skips unreadable notes or notes larger than `VAULT_MAX_SOURCE_BYTES`. Changing vector dimensions still requires `--reindex-force`.

CLI flags override environment variables. Streamable HTTP requires shared mode.

## Shared vaults

The [Linux systemd guide](SYSTEMD.md) includes an installable user unit, a two-vault policy, token generation and client examples for Codex and Claude Code.

The packaged unit selects [Snowflake Arctic Embed M v1.5](https://huggingface.co/Snowflake/snowflake-arctic-embed-m-v1.5) for English retrieval. To select the same model outside systemd, set `FASTEMBED_MODEL=Snowflake/snowflake-arctic-embed-m-v1.5` with the FastEmbed provider. The server adds the model's retrieval instruction to semantic and hybrid queries only. Send ordinary search text. Document embeddings, keyword matching and exact search receive no instruction.

Arctic uses 768 dimensions and a 512-token input limit. Longer chunks can lose their tail during embedding. Changing from Nomic requires a fresh index even though both models use 768 dimensions. The server detects the model change and rebuilds automatically. See [CLI flags](#cli-flags) for changes in vector width.

Set `VAULT_CONFIG` to an operator-controlled YAML file to serve one or more vaults with path-level permissions. Each vault keeps its own index. Use `VAULT_PATH` for the single-vault setup above.

```yaml
index_root: /srv/vault-mcp/indexes
default_vault: work
features:
  canvas: false
vaults:
  work:
    path: /srv/vaults/work
  personal:
    path: /srv/vaults/personal
    features:
      canvas: true
      semantic_search: false
profiles:
  researcher:
    work:
      - {folder: "/", allow: [discover]}
      - {folder: "Research/", allow: [read, create, edit, append, move]}
      - {folder: "Research/Private/", deny: ["*"]}
identities:
  reader:
    token_env: VAULT_READER_TOKEN
    profiles: [researcher]
  capture:
    token_env: VAULT_CAPTURE_TOKEN
    default_vault: personal
    access:
      personal:
        - {note: "Inbox.md", allow: [append]}
```

Profiles share rules between identities. Each rule selects either a recursive folder ending in `/` or one file with its extension. Use `folder: "/"` for the whole vault. Matching grants combine, and a denial wins for its action. `read` also grants discovery, and `discover` alone permits names-only listings. With only `append`, the capture identity can append to the existing inbox and receive an acknowledgment. `operator`, `diagnostics` and `reindex` require root rules. `share` is required for a move that broadens the audience.

To allow larger `get_note` pages for one shared identity, add `max_note_page_bytes: 1048576` alongside its `token_env`. Use an integer from 12288 to 1048576. This can raise the usual response ceiling for explicit `max_bytes` requests. Continuations retain the original budget. Default reads, resources, other tools and source file limits stay unchanged.

Shared `delete_note` moves notes to `.trash` by default. The caller needs `read` and `delete_soft` on the same note. Passing `permanent=true` also requires `delete_hard` on that note. With `VAULT_SOFT_DELETE_IS_PERMANENT=true`, the tool appears only for identities that can permanently delete notes in at least one vault.

**Upgrading shared policies.** Replace `delete` with `delete_soft` in both grants and denials before restarting. Validation rejects the old name. Grant `delete_hard` only where irreversible deletion is intended. Use the new CLI to run `config validate` on the migrated policy before restarting the service.

Finish outstanding splits before changing grants. Undo and finalization require equivalent permissions on the hub and children for every identity. Undo uses `delete_soft` on readable children to move them into the split journal. Finalization uses `read` and `edit` to clean up private journal copies.

### Configure storage and inspect access

Point each vault at an existing local directory. Keep the index, host locks, YAML, overrides and bearer tokens outside all vaults and synced folders. Use private service-owned directories. No enrollment or vault marker is needed. A missing vault stays offline while the others remain available. When the folder returns, refresh `list_vaults` and tool discovery. Reconnect for writes and obtain new cursors and split plans.

Permissions follow the configured path. An empty directory counts as a vault, including a bare mount point. Check removable drives before startup. A replacement directory gets a separate index. Single-vault servers must restart if their root changes. Nested mounts, redirected folders, unmanaged hard links and ambiguous paths can block access.

```sh
export VAULT_CONFIG=/etc/vault-mcp/vaults.yaml
export VAULT_LOCK_DIR=/var/lib/vault-mcp/locks
some-vault-some-mcp config validate
some-vault-some-mcp access list --identity reader
some-vault-some-mcp access explain --identity reader --vault work --path Research/Private/Ideas.md
```

These local, read-only inspection commands use `VAULT_CONFIG`. Add `--human` to `access explain` to see matching rules and their sources, implied actions, privacy and final access. The default output is JSON. A denial can still exit zero, so use `access test` to check expected decisions before deployment.

Provision one private, absolute lock directory on local storage outside every vault. Use that same physical directory for all v2 instances on the host, including single-vault instances, navigation-only launches and containers. Shared mode holds an exclusive lock per physical vault. Single-vault instances take shared locks. Stop older binaries before switching modes, and finish shared recovery and split finalization before handing the vault back to single-vault mode.

### Test permissions before deployment

From the repository root, copy the packaged example into a temporary directory and create the sample notes. Run the remaining examples from that directory.

```sh
test_dir=$(mktemp -d) &&
cp src/some_vault_some_mcp/systemd/vaults.example.yaml "$test_dir/vaults.yaml" &&
cd "$test_dir" &&
mkdir -p work/Projects work/Private personal &&
mkdir -m 700 indexes &&
printf '%s' 'Public sample' > work/Projects/Open.md &&
printf '%s' 'Sample #private' > work/Projects/Restricted.md &&
printf '%s' 'Public sample' > work/Private/Plan.md
```

In `vaults.yaml`, set `index_root` to the absolute path of `indexes` and the two vault paths to the absolute paths of `work` and `personal`. Add this top-level block.

```yaml
privacy:
  excluded_tags: [private]
```

Save the suite below as `permissions.test.yaml` alongside `vaults.yaml`. File cases compare the final action set for an exact existing path, including implied discovery and privacy exclusions. Vault cases compare policy eligibility, which can include grants for future files. Use fictional names and paths in shared examples and CI logs.

```yaml
tests:
  - name: Reader can open the public sample
    identity: claude
    vault: work
    path: Projects/Open.md
    expect: {actions: [discover, read], privacy: visible}

  - name: A protected tag removes the same grants
    identity: claude
    vault: work
    path: Projects/Restricted.md
    expect: {actions: [], privacy: excluded}

  - name: Private folder denies the writer
    identity: codex
    vault: work
    path: Private/Plan.md
    expect: {actions: []}

  - name: Writer has no personal vault access
    identity: codex
    vault: personal
    expect: {accessible: false}

  - name: Writer retains read and write grants
    identity: codex
    vault: work
    path: Projects/Open.md
    expect: {actions: [discover, read, create, edit], privacy: visible}
```

Give every case a unique name. The command validates the whole suite before running any case. Use literal paths without wildcards or basename shortcuts. Action order does not matter, and duplicate actions are invalid.

For Markdown, add `privacy: excluded` alongside `actions: []` to verify that a tag caused the denial. A folder denial alone would fail that check because it skips tag classification. Use `privacy: visible` to verify the readable control when tag filtering applies. If the identity has no tag exclusions, omit `privacy`. File checks always apply the configured exclusions.

Inspect the example policy and the private-folder decision.

```sh
export VAULT_CONFIG="$PWD/vaults.yaml"
some-vault-some-mcp config validate
some-vault-some-mcp access list --identity claude
some-vault-some-mcp access explain --identity codex --vault work --path Private/Plan.md --human
```

Run the batch gate separately. Keep `access test` last so the shell returns its exit status.

```sh
export VAULT_CONFIG="$PWD/vaults.yaml"
some-vault-some-mcp access test permissions.test.yaml
```

Expect five passes and exit `0`. Remove the `Private/` denial from the temporary policy and rerun the gate to see the third case fail with exit `1`. Restore the denial and rename `work/Projects/Open.md` to see both cases for that file become inconclusive and exit `2`. Invalid input and execution errors also exit `2`, which takes precedence when the suite contains both a mismatch and an inconclusive case. Stop deployment on either nonzero status.

### Review eligibility across identities

Run the overview separately from the batch gate.

```sh
some-vault-some-mcp access list --all --human
```

The table reports vault eligibility as `yes`, `no` or `?` and shows storage status separately. It also shows defaults, configured exclusions and path rules. Omit `--human` for JSON. Eligibility means the policy grants some scope. Use `access explain` for a particular path. These checks read local policy and storage. After deploying, verify actual tool access with an authenticated client.

### Connect clients

For direct stdio, start one client with a configured identity.

```sh
VAULT_IDENTITY=reader some-vault-some-mcp serve --transport stdio
```

For concurrent clients, supply a distinct high-entropy bearer token of at least 32 characters in each configured `token_env`, then run one network server.

```sh
some-vault-some-mcp serve --transport http
```

The shared server listens on loopback and exposes both Streamable HTTP at `http://127.0.0.1:3789/mcp` and SSE at `http://127.0.0.1:3789/sse`. Clients send `Authorization: Bearer <token>` on every request, including SSE message posts and reconnects. Single-vault API-key and unauthenticated SSE settings are rejected in shared mode.

For remote clients, put a TLS reverse proxy in front of the loopback listener and set `VAULT_MCP_PUBLIC_ORIGIN` to one HTTPS origin such as `https://vault.example.com`. Preserve the external Host, any Origin header and Authorization. Forward `/mcp`, `/sse` and `/messages/` and allow SSE streams to run without buffering. Keep the upstream listener private. Drain and restart the service after changing policies or tokens. Reconnect with fresh sessions.

### Suggested agent instructions

For a shared knowledge vault, give each client the same short instructions. Adapt the server name, vault ID and note paths to your setup. The example assumes a writable `ai` vault with the listed notes and folders. Create those notes first or substitute existing ones. The server does not create this layout automatically.

```markdown
## Shared memory

Use only `some-vault-mcp` for the `ai` vault. Start each session by reading
`002 Now`. Search for prior work. Consult the vault’s `AGENTS.md` for conventions.

- `001 Projects` — project state, decisions and plans
- `002 Now` — priorities, blockers and open handoffs
- `003 Knowledge` — systems, infrastructure and user preferences
- `004 Agents` — profiles, playbooks and shared lessons
- `daily/` — append substantive session summaries with timestamp, agent and project
- `handoffs/` — transfer unfinished work and link it from `002 Now`

Record milestones, findings, outcomes and next steps proactively. Capture useful
work habits and preferences. Label inferences. Correct stale facts when verified.
Update existing notes first. Use templates and link new notes. Respect read-only
requests. Never store secrets or private material.
```

Append the block once to the appropriate user instructions file. Preserve existing instructions. Use project-level instructions instead if only one project should share this memory.

| Client | Default user instructions |
|---|---|
| [Codex](https://developers.openai.com/codex/guides/agents-md/) | `~/.codex/AGENTS.md` |
| [Antigravity CLI (agy)](https://antigravity.google/docs/rules/?tab=cli) | `~/.gemini/config/AGENTS.md` |
| [Kimi Code](https://moonshotai.github.io/kimi-code/en/customization/agents.html) | `~/.kimi-code/AGENTS.md` |
| [Claude Code](https://code.claude.com/docs/en/memory) | `~/.claude/CLAUDE.md` |
| [Pi](https://github.com/earendil-works/pi/blob/main/packages/coding-agent/docs/configuration.md#context-files) | `~/.pi/agent/AGENTS.md` |

Start a fresh session. Ask which note it should read first and request a read-only summary of that note through MCP. Check the [vault permissions](#shared-vaults) separately. Instructions alone cannot enforce access.

### Routing and features

In shared mode, call `list_vaults()` without arguments to get the vaults your identity can use in one response. If the list exceeds `VAULT_MAX_READ_RESPONSE_BYTES`, the server returns `LIMIT_EXCEEDED`.

Supply `vault` on a tool call to select one explicitly. Omission resolves the identity default, then the server default, then a sole accessible vault when no default is set. An inaccessible or offline default does not redirect a call. Only `search` accepts `vault: "*"`, which searches vaults with readable Markdown. Carry the returned vault ID into follow-up calls. Each identity sees tools it can use in at least one enabled vault.

The six existing features default to enabled in shared mode. Image support defaults to disabled. A vault's `features` value takes precedence over the server's `features` value. Features still require permission.

| Feature | Effect when disabled |
|---|---|
| `canvas` | Hides Canvas tools and omits canvases from file discovery and link resolution. |
| `images` | Omits images from discovery and link resolution and hides image upload and viewing. |
| `daily_notes` | Hides daily tools and the daily resource. Ordinary note access still follows policy. |
| `graph` | Hides graph tools. Vault-wide link maintenance on moves continues. |
| `editing` | Hides `edit_note` and `patch_note`. Literal lookup remains available. |
| `splitting` | Hides new plans and applies. Recovery and authorized split status, undo and finalize remain available. |
| `semantic_search` | Skips embedding and ranked index work. Exact search remains available. |

Tool overrides, including globally disabled tools, and `--navigation-only` still apply. Shared mode derives editing and splitting from its features and uses the `basic-v1` split grammar. The configured embedding provider receives indexed text from each vault with ranked search enabled and receives each ranked query.

## Hide Markdown notes by tag

For a single vault, set `VAULT_EXCLUDED_TAGS=private,medical` for all clients. For shared vaults, add this block to the YAML example above.

```yaml
privacy:
  excluded_tags: [medical]
  profiles:
    researcher:
      excluded_tags: [private]
```

Everyone loses access to notes tagged `medical`. The `reader` identity also loses access to `private` notes through its `researcher` profile. Put `privacy: {excluded_tags: [finance]}` inside an individual vault or identity to narrow that exclusion to that scope. All matching exclusions add up across profiles, identities and vaults. Use bare names in configuration. Restart after changing configuration. Tag changes on disk take effect on the next access.

Use `tags: [private]` in YAML frontmatter or `#private` in prose. Names are case-insensitive and include descendants such as `#private/notes`. The scanner includes headings and link labels and skips code, wikilink targets and Markdown destinations. YAML `tags: #private` is an empty value followed by a comment. Readers subject to exclusions cannot access unclassifiable notes, including malformed metadata, invalid UTF-8 and notes exceeding the source or 8 MiB classification limit.

A hidden note disappears from discovery, graph resolution, daily notes and search. Even blind append is refused. Readable text stays intact, so links and copied details in readable notes can still reveal information. Automatic link maintenance can rewrite targets in hidden notes. Agents cannot add, remove or change protected classifications, even if they can read the note. Make those changes outside MCP. When splitting an authorized note, the hub and every child inherit all its protected tags in frontmatter as needed.

With tag exclusions, index status shows readiness only. The first indexed launch may rebuild an older index before ranked search becomes available.

**The index and embedding provider can receive private note contents.** Choose a provider trusted with the whole vault. Keep the index outside the vault and restrict direct access to files, backups, credentials and other servers. Before changing protection, finish recovery with clients disconnected and check earlier split outputs individually. New exclusions do not retroactively propagate tags to siblings. Stop affected clients before rolling back to a server without tag filtering.

## Optional Git autosave

Git autosave records local snapshots while the server runs. It is disabled by default.
The vault must be the root of an ordinary Git repository with at least one commit.
Linked worktrees, submodules, nested repositories, shallow clones and partial clones are unsupported.

For one vault, set these environment variables and restart the server:

```sh
VAULT_GIT_AUTO_COMMIT=true
VAULT_GIT_AUTO_COMMIT_INTERVAL_SECONDS=300
```

In shared mode, configure each vault separately in `VAULT_CONFIG`:

```yaml
vaults:
  work:
    path: /home/alex/Notes/Work
    git_auto_commit:
      enabled: true
      interval_seconds: 300
```

The interval must be a positive integer within the platform timer range.
The first interval creates a baseline snapshot. Later intervals create snapshots only when eligible content changes.
Autosave includes notes, canvases and attachments from all editing sources.
It runs independently of semantic indexing and stays inactive in navigation-only mode.

Snapshots use `refs/vault-mcp/autosave`. Autosave leaves the working branch, index and manual staging unchanged.
Inspect the local history with:

```sh
git log refs/vault-mcp/autosave
git show refs/vault-mcp/autosave:Notes/Example.md
```

Before enabling autosave, consider what the repository retains:

- Snapshots include private-tag notes and `.obsidian` settings unless Git ignores them. MCP access rules do not limit snapshot contents.
- Ignore rules apply to untracked files. Already tracked files remain eligible, except for mandatory private-state exclusions.
- Server state, transaction files, private staging files and trash are excluded, even if tracked. Symlinks are not followed.
- Deleting a live file does not erase earlier snapshots. Disabling autosave also retains existing snapshots.
- Autosaves are unsigned and use raw file bytes. They bypass Git hooks and filters, including Git LFS filters.
- This feature supports trusted repositories owned by the operator. It does not authenticate history against malicious changes by that operator.

Configure `user.name` and `user.email` for the service account or repository.
Autosave pauses for manual staging, detached HEAD, active Git operations, recovery problems or unsupported repository state.
Each attempt has a five-second budget. Foreground operations can report the normal busy error during capture.
Large vaults that exceed this budget need a different backup method.
External editors do not obey server locks, so a snapshot is not an atomic filesystem backup.

Local server logs report status, the last check, the last successful snapshot and a reason for any pause.
MCP responses do not expose snapshot contents or Git diagnostics.
A lost acknowledgment after publication produces an uncertain outcome until the worker can inspect the ref.
Autosave never removes a stranded Git lock. Inspect such locks locally before removing them.

To disable autosave, set `enabled: false` or `VAULT_GIT_AUTO_COMMIT=false`, then restart the server.
Autosave never initializes repositories, pushes, pulls, restores files or rewrites history.
Ordinary clone and push operations can omit its custom ref. Keep a separate off-device backup.

See the [Git autosave design](docs/git-autosave-design.md) for the capture rules and acceptance checks.

## Environment variables

| Variable | Default | Notes |
|---|---|---|
| `VAULT_EXCLUDED_TAGS` | unset | Comma-separated hidden tags for single-vault clients. Use YAML privacy settings in shared mode. |
| `VAULT_PATH` | (required in single-vault mode) | Absolute path to a single Obsidian vault. |
| `LANCE_DB_PATH` | `./data/vault.lance` | Single-vault vector index path. Use a trusted location outside the vault. Shared mode uses `index_root` from YAML. |
| `VAULT_CONFIG` | unset | Path to the shared vault policy. Unset explicit single-vault root, index, authentication, editing and split settings before enabling. |
| `VAULT_IDENTITY` | unset | Required identity ID for shared stdio. |
| `VAULT_LOCK_DIR` | `~/.local/state/some-vault-mcp/locks` | Common private host directory for vault claims across single-vault and shared processes. |
| `VAULT_MCP_PUBLIC_ORIGIN` | unset | Single HTTPS origin accepted from a reverse proxy in shared mode. |
| `MCP_TRANSPORT` | `sse` | `sse`, `stdio` or, in shared mode, `http` (`streamable-http`). |
| `MCP_HOST` | `127.0.0.1` | Network bind address. Shared mode requires loopback. The single-vault Docker image defaults to `0.0.0.0` within the container. |
| `MCP_PORT` | `3789` | Network port. |
| `EMBEDDING_PROVIDER` | `fastembed` | `fastembed`, `ollama`, `openai`, or `mock` |
| `FASTEMBED_MODEL` | `nomic-ai/nomic-embed-text-v1.5-Q` | The packaged systemd unit sets `Snowflake/snowflake-arctic-embed-m-v1.5`. Without an explicit model on Apple Silicon, auto-detects and uses the non-quantized variant (`v1.5` instead of `v1.5-Q`) since the quantized ONNX ops are x86-optimized |
| `FASTEMBED_DIMENSIONS` | (auto-detected) | Override dimension auto-detection |
| `OLLAMA_URL` | `http://localhost:11434` | Ollama API endpoint (requires `--extra ollama`) |
| `OPENAI_API_KEY` | | Required if provider is `openai` (requires `--extra openai`) |
| `VAULT_API_KEY` | | Enables single-vault Bearer token auth on SSE transport (constant-time compare; covers `/sse` and websocket connections) |
| `VAULT_ALLOW_UNAUTH_SSE` | `false` | In single-vault mode, `true` exempts the `/sse` GET from auth — only for clients that cannot send an `Authorization` header on the SSE stream (Cursor/Claude Code/Claude Desktop all can, so leave `false`) |
| `VAULT_ENABLE_IMAGES` | `false` | In single-vault mode, enable PNG/JPEG discovery, viewing and creation. Shared mode uses the per-vault `images` feature. |
| `VAULT_ENABLE_NOTE_EDITING` | `false` | In single-vault mode, enable `edit_note` and `patch_note`. Lookup is enabled independently. |
| `VAULT_GIT_AUTO_COMMIT` | `false` | Single-vault opt-in for local Git snapshots. Shared mode uses per-vault `git_auto_commit` settings. |
| `VAULT_GIT_AUTO_COMMIT_INTERVAL_SECONDS` | `300` | Positive integer seconds between checks, within the platform timer range. Unset both autosave variables in shared mode. |
| `VAULT_MAX_READ_RESPONSE_BYTES` | `12288` | UTF-8 byte limit for vault lists, note pages and resources, lookup, search, targeted edits and split replies. Minimum 512. |
| `VAULT_MAX_SOURCE_BYTES` | `8388608` | Maximum raw input and output note size. Minimum 1 byte. |
| `VAULT_ENABLE_NOTE_SPLIT_APPLY` | `false` | In single-vault mode, enable split publication only with the grammar setting below. |
| `VAULT_NOTE_SPLIT_GRAMMAR` | unset | In single-vault mode, set `basic-v1` only for a vault that uses the supported syntax. |
| `VAULT_SPLIT_SCAN_MAX_FILE_BYTES` | `16777216` | Maximum individual Markdown or Canvas scan size, from 1 to 67108864 bytes. |
| `VAULT_SPLIT_SCAN_MAX_TOTAL_BYTES` | `536870912` | Aggregate scan limit, from the per-file limit to 4294967296 bytes. |
| `VAULT_SPLIT_SCAN_MAX_FILES` | `50000` | Scan at most this many Markdown and Canvas files, from 1 to 1000000. |
| `VAULT_SOFT_DELETE_IS_PERMANENT` | `false` | `true` disables trash and requires explicit `permanent=true` |
| `VAULT_MCP_OVERRIDES` | | Path to YAML override file. The older variable `some_vault_some_mcp_OVERRIDES` also works. |

## Docker

```bash
docker build -t some-vault-some-mcp .

docker run -p 127.0.0.1:3789:3789 \
  -v /path/to/vault:/opt/vault:ro \
  -v /data:/opt/data \
  -e VAULT_LOCK_DIR=/var/lib/vault-mcp/locks \
  --mount type=bind,src=/var/lib/vault-mcp/locks,dst=/var/lib/vault-mcp/locks \
  some-vault-some-mcp
```

Before either launch, create `/var/lib/vault-mcp/locks` as a private directory writable by UID 1000. Use the same host directory for all instances, including launches outside Docker. Keep it separate from the vaults, `/data`, and the shared policy's `index_root` on the host and inside the container.

The example runs the image in single-vault mode as UID 1000, mounts the vault read-only at `/opt/vault` and persists the index under `/opt/data`. The service user needs read access to the vault and write access to the index directory. Fastembed runs in the container. For writable bind mounts, run the container as the vault file owner and group so replacements can preserve ownership. With a custom `--user`, also supply a writable home, index and host lock directory.

For shared mode, set `VAULT_CONFIG` and mount the YAML read-only. Mount each vault and private writable index root at the paths in the YAML. Use the same `VAULT_LOCK_DIR` environment setting and bind mount as the single-vault example. Shared mode reads its roots and index location from YAML.

The shared network listener is loopback-only in the container's network namespace. Use host networking on Linux, or run the TLS reverse proxy in the same network namespace. A bridge-mode port publication alone cannot reach that listener. Shared container health checks the local service process. Check readiness with an authenticated MCP request.

To use Ollama instead: `docker run ... -e EMBEDDING_PROVIDER=ollama -e OLLAMA_URL=http://ollama:11434 some-vault-some-mcp`

## Tools

### Tool responses and migration

**Breaking change for single-vault clients.** Both modes return one JSON object as MCP text except for successful native image reads. Parse `content[0].text` once. Check `isError` and handle tool errors by `code`. Note text that looks like JSON is still literal Markdown inside `content`.

- **Single-vault mode** (`VAULT_PATH`) always operates on the configured vault. Omit `vault` on every call. The server ignores a supplied `vault` argument, including `"*"`, even on writes. Tools omit `vault` from their schemas and results, including search hits. There is no `list_vaults` tool.
- **Shared mode** (`VAULT_CONFIG`) exposes `list_vaults` and an optional `vault` selector on vault-specific tools. Use the returned vault ID for follow-up calls. Cross-vault searches identify the vault on each hit.
- Replace text parsing with `hits` for searches, `content` for note pages, and the named arrays on listings, such as `notes` or `tags`. Handle write receipts directly, for example `kind: "created"`, `appended: true` or `moved: true`. Check for warnings after a move.

### Search

#### `search`

Find notes by text, meaning, or exact string.

| Param | Type | Default | Notes |
|---|---|---|---|
| `query` | string | (required) | Search query text |
| `mode` | string | `"hybrid"` | `hybrid`, `semantic`, or `exact` |
| `top_k` | int | `10` | Maximum results to return, from 1 to 100 |
| `tags` | string[] | `null` | Pre-filter by tags |
| `folder` | string | `null` | Pre-filter by folder path prefix |
| `case_sensitive` | bool | `false` | Exact mode only - match case |

Search returns `hits` (always an array) and omits default flags: `truncated: true` appears only when hits are omitted, `partial: true` only for known coverage gaps, and `unavailable` only when non-empty. In shared mode, a single-vault search returns `vault` once at the top level; a `vault="*"` search identifies `vault` on each hit. Ranked hits are ordered best first with an integer `score` (`0`–`100`) and `snippet`, plus `title` (when distinct from the filename stem) and `heading` when space permits. Exact hits group matches by file (sorted by path for one vault, or by matching line count descending for `vault="*"`), with flat `{"line", "preview"}` match objects in ascending line order (up to 20 per file) and `matching_lines` only when additional lines were omitted. Narrow a truncated search or use `find_in_note` for more matches in one note.

Direct jumps (`start_byte` plus the enclosing hit's `revision`) appear only when a default first `get_note` page would miss the passage. Open a distant hit with `get_note(path=..., start_byte=..., expected_revision=...)`. A normalized snippet can differ from the original text. If indexed matches could not be verified, retry after reindexing or use exact search.

In shared mode, a wildcard exact search orders notes by total matching lines. A wildcard ranked search omits exact-only vaults from ranking and reports them with reason `disabled`.

### Read

#### `get_note`

Read exact Markdown, including any frontmatter.

| Param | Type | Default | Notes |
|---|---|---|---|
| `path` | string | (required) | Vault-relative path to the note. Extension-agnostic — `todo` and `todo.md` both resolve to `todo.md`. A literal path wins. A bare name can also match a unique basename anywhere in the vault. A supplied folder must match. |

Every response includes `resolved_path` and `content`. Complete reads omit `range`, `source_bytes`, `next_cursor`, and false line-continuation flags, and emit `revision` only when caller tools and policy permit editing that path. Partial page-1 reads and explicit seeks include `revision`, `source_bytes`, and `range`, and omit `next_cursor` once the end is reached; `cursor` continuation pages omit `revision`. To reduce the response budget, pass `max_bytes` between 512 and the server limit. The budget applies to the whole reply. If it cannot hold a character and the required fields, increase it. No request bypasses the source ceiling.

```json
{"path":"Projects/Website.md","max_bytes":4096}
```

For the next page, copy the returned `resolved_path` and `next_cursor`.

```json
{"path":"Projects/Website.md","cursor":"<next_cursor>"}
```

- Concatenate `content` in order until `next_cursor` is absent. Pages preserve the BOM, frontmatter, line endings and UTF-8 text. `range` is a half-open byte interval. `continued_line_start` and `continued_line_end` appear only when true.
- For a direct seek, supply `start_byte` and `expected_revision` on the exact resolved path. A lookup hit gives you `match_range.start_byte` and `revision`. Keep cursors separate from seeks. On `STALE_REVISION` start again.
- `source_bytes` gives the total raw length on partial reads, continuations, and seeks. An error includes `kind: "error"`, `code`, and `message`. MCP resources (`obsidian://note/{path}`, `obsidian://daily`) retain `kind` and `read_tools` for resource-to-tool continuation.

#### `get_note_outline` and `get_note_section`

Call `get_note_outline(path)` for `note_outline` pages of `sections`. A section has a revision-local `section_id`, `level`, `own_range`, `hierarchy_end_byte` and line numbers. Very long heading labels can be omitted with `clipped=true`. The optional `preamble` is read-only.

Use the outline’s `resolved_path`, `section_id` and `revision` as the path, ID and `expected_revision` for `get_note_section`. A `note_section` page contains the exact heading and its own content. Set `include_descendants=true` to inspect the full scope of a section edit. For continuation, repeat the path, ID and subtree choice with `cursor` and omit the revision. Use whole-note pages if heading structure is ambiguous. Potential HTML blocks outside code fences disable section operations and section hints for that note. Literal lookup and unscoped edits still work. Run a full `vault_reindex` to refresh old search hints after upgrading.

#### `list_files`

Enumerate all discoverable Markdown, Canvas and enabled image files. Each entry in `files` has a path and type. Pass `kinds` to narrow the listing (for example `["canvas"]`). Note filters imply Markdown. Repeat the filters with `cursor=next_cursor` to continue. Unfiltered single-vault servers use LanceDB for tags, projects, status and area when available. Shared servers and servers with tag exclusions check visible notes directly. Frontmatter property filtering scans files directly.

| Param | Type | Default | Notes |
|---|---|---|---|
| `folder` | string | `null` | Filter by folder path prefix |
| `tags` | string[] | `null` | Filter by tags (index-backed) |
| `projects` | string[] | `null` | Filter by projects (index-backed) |
| `status` | string | `null` | Filter by status field (index-backed) |
| `area` | string | `null` | Filter by area field (index-backed) |
| `frontmatter_property` | string | `null` | Nonempty key, supplied together with `frontmatter_value` |
| `frontmatter_value` | string | `null` | Case-insensitive match. An empty string matches an empty string |
| `include_content` | bool | `false` | Accepted for compatibility. The MCP listing still displays metadata only. |
| `limit` | int | `50` | Positive maximum number of results |

### Image attachments

Enable `features.images: true` for the intended shared vault, or set `VAULT_ENABLE_IMAGES=true` in single-vault mode. This opts existing path grants into image operations. Put restricted attachments in restricted folders. Markdown tag exclusions apply to notes. `list_files` and image link resolution use discovery grants. `view_image(path)` requires read and returns JSON metadata plus an MCP image content block. Larger originals produce bounded previews. Source limits are 16 MiB and 16 million pixels, with a 1 MiB native result budget.

Use `create_image` to save a static PNG or JPEG of up to 2 MiB with create permission. Supply base64 `data` and either a vault-relative `path` or a single `filename` with a readable `target_note`. The latter follows the vault's Obsidian attachment placement. Creation is exclusive. Use the returned embed with the note editor. After an uncertain upload result, verify the intended original before linking it.

Agents with a local artifact can use the installed CLI to transfer bytes. Configure `VAULT_UPLOAD_URL` with the HTTPS MCP endpoint and `VAULT_UPLOAD_TOKEN` with the calling identity's bearer token in the client environment. HTTP is supported on loopback. For a renamed upload tool, pass its public name with `--tool`.

```sh
some-vault-some-mcp upload-image chart.png --vault work --path Research/charts/chart.png
some-vault-some-mcp upload-image chart.png --vault work --target-note Research/Report.md
```

**Major-version migration.** Replace MCP calls to `list_notes` and `list_canvases` with `list_files` and the desired `kinds`. Replace the `notes` and `canvases` result keys with `files`. Review aliases and disabled-tool settings for the retired names before starting the new server. Disabling the unified browser affects all file kinds. Reverting the server also requires restoring its prior configuration. Saved images and embeds are ordinary Obsidian files.

**Python callers.** The supported client interfaces are the CLI and [MCP tools](#tools). The standalone note, listing, daily, tag, search and canvas read helpers, unused result models and the vault cache have been removed. Canvas and index models remain. Graph functions now accept prefiltered inputs internally. Scripts passing a vault path should use the [graph tools](#link-graph).

Use [`list_files`](#list_files) for notes and canvases, [`get_note`](#get_note) for note content and [`search`](#search) with `mode` set to `exact`, `semantic` or `hybrid`. Follow continuation cursors where provided. This cleanup preserves MCP tool names and response formats.

### Literal lookup and targeted editing

`find_in_note` is read-only and available by default. Disable it independently with `disabled: [find_in_note]` in the override YAML. In single-vault mode, set `VAULT_ENABLE_NOTE_EDITING=true` and restart to opt into `edit_note` and `patch_note`. In shared mode, the `editing` feature enables both tools for authorized callers. These tools work with the live file during indexing.

For example, add these entries to the MCP server's `env` object and restart to allow 32 KiB replies and 16 MiB notes.

```json
{
  "VAULT_ENABLE_NOTE_EDITING": "true",
  "VAULT_MAX_READ_RESPONSE_BYTES": "32768",
  "VAULT_MAX_SOURCE_BYTES": "16777216"
}
```

Use decimal byte counts. Invalid settings stop startup. Responses include JSON escaping and MCP metadata in the byte count. Higher limits can increase memory use and model context consumption.

Leave `FASTMCP_STRICT_INPUT_VALIDATION` unset or false. With editing enabled, the server refuses to start when this setting is true. The SDK can otherwise reject requests before the tool's bounded error handler runs. The new tools validate their own arguments strictly. Use native JSON integers and booleans. Omit unused arguments. Explicit null values fail validation.

#### `find_in_note`

Find a literal passage without loading the whole file into the model's context.

```json
{"path":"Projects/Website.md","query":"- [ ] Review","context_lines":2}
```

The default search ignores case and shows three lines of context on either side. Set `case_sensitive=true` for exact spelling. Use `max_bytes` between 512 and the configured response limit to request a smaller page. A 512-byte budget can be too small for a match with a cursor. The requested size must fit at least one match with its continuation. For each continuation, use the returned `resolved_path` as `path`, keep the query and options unchanged, and set `cursor` to `next_cursor` until it is null. If the revision changes, restart lookup.

The `note_matches` result includes `resolved_path`, `revision`, `query`, `matches`, `next_cursor` and `truncated`. Each match includes a one-based physical line, a verbatim snippet, a clipping flag and edit eligibility. `match_range` is a half-open UTF-8 byte range. Subtract `snippet_start_byte` from both offsets to slice the encoded snippet. `page_start_byte` is the line start. Section IDs and breadcrumbs appear when available. Copy the actual spelling and whitespace into an edit.

#### `edit_note`

Pass a vault-relative path and replace a unique literal in the Markdown body. Use the actual folder path. The `.md` extension is optional.

```json
{"path":"Projects/Website.md","old_string":"- [ ] Review","new_string":"- [x] Review","line":143,"dry_run":true}
```

- Repeat a unique anchor in both strings to insert beside it. Use an empty `new_string` to delete. The old string must be nonempty.
- `line` restricts where the match starts, counting from one and including frontmatter. Incorrect lines never fall back to other locations.
- `section` accepts an exact ATX heading title or breadcrumb such as `Work > Tasks`. Its scope includes the heading and descendants. Ambiguous or unsupported structures fail. Alternatively, supply `section_id` with the lookup's `expected_revision`.
- `replace_all=true` changes every nonoverlapping occurrence in scope. Overlaps fail the whole call. Omit `line` for bulk edits.
- Matching includes code and link text. It never rewrites other notes. Use `update_frontmatter` for YAML.

#### `patch_note`

Apply several line changes in one file. Send the following text as the `patch` string with a `path` argument.

```diff
@@
 ## Progress
-- [ ] Design database
+- [x] Design database
@@
 ## Decisions
+- Use PostgreSQL
```

Begin each hunk with a bare `@@` line. Prefix every line with one space for unchanged context, `-` for removal or `+` for insertion. A prefix alone denotes a blank line. Include unique original lines in every hunk. Omit file headers and line counts. All hunks match the same original body. Missing, ambiguous, overlapping or unchanged hunks abort the patch. Shared context counts as overlap. Use a literal edit to change final-newline state.

#### Preview, conflicts and limits

Both write tools default to applying the change. Use `dry_run=true` to preview. Pass the latest `revision` as `expected_revision` when available. A preview reports `source_revision`, predicted `result_revision`, count and bounded excerpts. Inspect `truncated` before relying on the displayed changes. Resend the same arguments with `dry_run=false` and the preview's `source_revision` as `expected_revision`. A read-only mount supports lookup and preview. Applying requires write access to the directory.

Results contain one JSON text item. Errors include a code and message. On `AMBIGUOUS_MATCH` add context or constrain the target. On `NO_MATCH` read fresh text. On a lost response, repeat the preview with the original precondition. A `STALE_REVISION` error includes `current_revision` for readable, supported notes. If it matches the predicted revision, the desired bytes are present. Otherwise inspect the note before retrying. Blind retries can duplicate insertions.

- Input and resulting files default to 8 MiB each. Replies default to 12 KiB. Combined text arguments have an independent 8 MiB limit. Bulk edits support up to 100,000 occurrences. Patches support up to 128 hunks and 128 MiB of estimated scan work, charged per hunk for the framed body and search pattern.
- Use UTF-8 with LF or CRLF. Writes preserve untouched bytes, the BOM, metadata and permission bits. They refuse malformed or ambiguous metadata boundaries, mixed endings, NUL, symlink paths and hard-linked targets. Lookup can follow allowed in-vault links.
- Use a trusted local vault. An edit checks live bytes and identity before atomic replacement. In-process locks coordinate participating tools. Another editor or sync process can still write after the check. Pause competing writers for unattended bulk work and keep a backup. Restoring an older server does not undo edits.

The locked SSE transport limits each serialized JSON-RPC POST to 4 MiB, including escaping and framing. A preview can fit while the request adding its revision exceeds the HTTP limit. Include the revision in both requests when available. If you receive HTTP 413, shorten the change and preview again. Keep the revision check. Stdio and client-side limits can differ.

### Splitting a note

Use pagination for reading. A physical split changes the vault and is always explicit.

In v2, both split tools place children beside the source note. Remove `destination_folder` from client calls and regenerate any unapplied plans created by v1. Move children separately after splitting if needed.

1. Call `plan_note_split(path, max_bytes=32768)`. This makes no writes. The size is a target. The planner keeps lists, quotes, fences and other indivisible blocks together. Review the hub preview, generated fields, child filenames (`children[].filename`), references and blockers. Repeat the settings with `cursor` until `next_cursor` is null.
2. In single-vault mode, enable apply with both `VAULT_ENABLE_NOTE_SPLIT_APPLY=true` and `VAULT_NOTE_SPLIT_GRAMMAR=basic-v1`, then restart. Shared mode requires the `splitting` feature, authorization for every change and equivalent source and child permissions for each identity. Recheck the plan, then call `apply_note_split` with the identical path and settings, `plan_id` and the plan’s `revision` as `expected_revision`. Replan on `STALE_PLAN`. The source becomes a hub linking to the children. The hub keeps the original frontmatter. Children may copy tags, projects, status and area.
3. Save `split_id`. If a reply is lost, `get_note_split_status()` lists pending IDs and states. Pass `split_id` for the state, `source_path`, `child_count` and recovery advice. A damaged journal may lack verified source and child information. Use the plan for individual child names. Normal startup attempts recovery before serving even if apply was disabled.
4. `undo_note_split(split_id)` requires the unchanged published files and a safe scan of remaining links. `finalize_note_split(split_id)` permanently removes retained private copies and ends undo eligibility. Undo and finalize remain available after disabling apply. The hub and children share hard links with the journal until cleanup, which blocks targeted edits and previews. A replacement such as append can detach a file and prevent undo.

Split status has no cursor. If the server cannot verify the entire list, it warns that results may be incomplete and blocks new splits until inspection succeeds. If a response exceeds `VAULT_MAX_READ_RESPONSE_BYTES`, the server returns `LIMIT_EXCEEDED`. Before writing, apply checks that the individual summary fits and reserves room for a recovery state in the pending list. If needed, inspect a known ID, finish reviewed splits or increase the response limit.

The supported split grammar includes ATX headings, paragraphs, fenced code, lists, quotes, basic inline styling, ordinary links, images and wikilinks. The server cannot detect arbitrary plugin semantics. Unsupported syntax, ambiguous links, inbound anchors, embeds and Canvas file references can block a split. Scans include hidden and excluded folders, apart from Git, trash and transaction storage. Budgets must cover the original and children together. Review the findings before enabling apply.

Native targets are local Linux storage, macOS APFS on Apple Silicon and Windows x64 NTFS. Split publication needs private storage on the vault volume, stable file identities, exclusive rename and hard links. A filesystem or access control policy that cannot preserve those properties can block the operation. The default read-only Docker mount supports reading and planning. Keep a tested backup. These checks cover interrupted processes, without a power-loss guarantee.

**Locally synced folders.** Use fully downloaded files on local storage and one MCP owner per vault. Keep indexes, configuration and host locks outside sync. Exclude `.vault-mcp-stages` and `.vault-mcp-transactions` from synchronization on every peer. These directories can contain private copies and machine-specific recovery data. Check [Syncthing ignore patterns](https://docs.syncthing.net/users/ignoring.html) at the sync root, which may be above the vault. Keep version archives outside agent access. Network shares and simultaneous writable servers on multiple hosts remain unsupported.

For a personal vault with infrequent overlapping edits, you can choose to keep sync active if you accept possible lost updates and conflict copies. Use `expected_revision` for targeted edits. The server checks for external changes close to publication. Another process can still change a file between the final check and the filesystem operation. An offline phone can deliver a conflicting edit later. The [external writer tests](tests/integration/test_external_writers.py) simulate local file operations. They do not certify a sync provider.

- On `STALE_REVISION`, read the note again before deciding whether to retry. Shared mode may retry an append once before publication. The current note must retain the original nonempty content as a prefix. Access checks run again. On `WRITE_OUTCOME_UNCERTAIN`, inspect the live file before retrying to avoid duplicate text.
- Resolve conflict copies manually. They are ordinary files with their own path and tag rules. An older copy can lack the original’s current privacy tags. A link rewrite may touch those copies.
- Peers can see intermediate states of moves and splits. Let changes converge before reorganizing notes. Review split outputs promptly and undo or finalize while the files are unchanged. Concurrent changes can require manual recovery.

For stronger protection, close editors, let peers converge and pause sync before starting a writable server. For recovery, stop competing writers and pause sync through restarts. Resolve pending operations, drain requests and stop the server before resuming sync. Preserve outstanding evidence on any discrepancy. Use `--navigation-only` for limited reads on clean storage.

**Upgrade and recovery.** Finish pending work with its creating version on the original storage first. Stop all instances, including single-vault and container processes. Back up the vault, private service state, journals and lock directory together. Old enrollment records are unused. Indexes rebuild in a storage-specific location. Renew plans and cursors. A missing or changed lock volume cannot prove that a previous owner has stopped. Reconcile it offline before restart. Never use an empty lock directory to force a handoff.

Preserve unidentified files in `.vault-mcp-stages` and any transaction evidence. Compare them with live notes and backups with writers stopped. Save divergent copies outside the sync tree and verify the final version before cleanup. Restoring files may change their identities. If automatic recovery refuses a restore or old journal, reconcile manually into a separate clean tree, rebuild its index, and check an allowed and a denied read before reopening it. Never edit recorded identities or run an older binary against unresolved journals.

During recovery, pause other editors, sync services and writers with open handles. The server coordinates its own writers only. For `RECOVERY_BLOCKED_READ_ONLY`, restart with the original writable mount. For `NEEDS_ATTENTION`, stop writers and preserve the vault and `.vault-mcp-transactions/<split_id>/` together. Inspect the journal, independent `backup`, moved original and any quarantined files. Compare them with live files and your external backup before restoring anything manually. Keep divergent copies. Never delete a pending journal to clear an error.

### Write

Append, prepend and frontmatter updates require valid UTF-8. They preserve the leading byte order mark and unchanged body bytes. New text uses the first line ending in the note, or LF if none exists. Prepend and frontmatter updates refuse unclear YAML boundaries.

#### `create_note`

Create a new note. Fails if it already exists.

| Param | Type | Default | Notes |
|---|---|---|---|
| `path` | string | (required) | Vault-relative path for the new note |
| `content` | string | (required) | Note body text |
| `frontmatter` | string | `null` | JSON string of frontmatter fields, e.g. `'{"title":"My Note","tags":["idea"]}'` |

#### `append_to_note`

Append text to the end of an existing note.

| Param | Type | Default | Notes |
|---|---|---|---|
| `path` | string | (required) | Vault-relative path |
| `content` | string | (required) | Text to append |

#### `prepend_to_note`

Insert text after frontmatter, before the note body.

| Param | Type | Default | Notes |
|---|---|---|---|
| `path` | string | (required) | Vault-relative path |
| `content` | string | (required) | Text to prepend |

#### `update_frontmatter`

Merge key-value pairs into YAML frontmatter. Unlisted keys are preserved. Invalid YAML or a non-mapping value stops the update.

| Param | Type | Default | Notes |
|---|---|---|---|
| `path` | string | (required) | Vault-relative path |
| `properties` | string | (required) | JSON string of key-value pairs, e.g. `'{"status":"done","tags":["review"]}'` |

#### `move_note`

Move or rename a note. Rewrites wikilinks vault-wide by default. Moves are
no-replace operations: an existing distinct destination is never overwritten.
Filesystems without the platform's native exclusive-rename capability are
rejected rather than falling back to an overwriting rename. A separately named
hard-link destination also fails closed because it cannot be removed safely
under a concurrent destination replacement.
With link updates enabled, the server checks existing link targets before moving, including outgoing links in the moved note. It refuses moves that would redirect another note’s links, require a shared path rewrite or depend on an incomplete scan. It rewrites explicit self-links last. The server rejects destinations that the link resolver cannot identify reliably, such as `new#draft` or a path in an excluded folder. Use `update_links=false` to move without rewriting links. Quote wikilinks in YAML, for example `ref: '[[Work]]'`. The server leaves a referrer unchanged and reports it for manual repair if a link could be a YAML list or the destination needs special quoting. Check the result for failed rewrites. A changed referrer or reused move destination can leave links that need manual repair.

| Param | Type | Default | Notes |
|---|---|---|---|
| `old_path` | string | (required) | Current vault-relative path |
| `new_path` | string | (required) | Destination vault-relative path |
| `update_links` | bool | `true` | Rewrite wikilinks in all referencing notes |

#### `delete_note`

Delete a note. By default the server moves it to `.trash` and uses a unique name on collision. If the filesystem cannot guarantee an exclusive move, the delete fails. Use `permanent=true` for irreversible deletion. In shared mode this requires `delete_hard` in addition to `read` and `delete_soft` on the note. When `VAULT_SOFT_DELETE_IS_PERMANENT=true`, omitting `permanent` or passing `false` returns an error and leaves the note unchanged.

| Param | Type | Default | Notes |
|---|---|---|---|
| `path` | string | (required) | Vault-relative path |
| `permanent` | bool | `false` | `true` for hard delete, `false` for soft delete to .trash |

### Daily notes

#### `get_daily_note`

Read today's or a specific date's daily note using Obsidian's folder and date format. Returns the resolved `date`, `resolved_path`, and `content` (plus `revision`, `source_bytes`, `range`, and `next_cursor` as needed). Repeat with `cursor` for the next page. Use `get_note` on the resolved path for direct seeks.

| Param | Type | Default | Notes |
|---|---|---|---|
| `date` | string | `null` | Date string (e.g. `"2024-03-15"`). Omit for today |
| `max_bytes` | int | server ceiling | Request a smaller raw page |
| `cursor` | string | omitted | Continue the same daily note even after midnight |

#### `create_daily_note`

Create a daily note for today or a given date. Fails if one exists. Supply at most one of `content` and `template_path`. Empty strings count as supplied. Templates support the `{{date}}` placeholder.

| Param | Type | Default | Notes |
|---|---|---|---|
| `date` | string | `null` | Date string. Omit for today |
| `content` | string | `null` | Note body text |
| `template_path` | string | `null` | Vault-relative path to a template note |

### Tags

#### `get_tags`

List all unique tags in the vault with per-note usage counts.

| Param | Type | Default | Notes |
|---|---|---|---|
| `sort_by` | string | `"count"` | `count` (descending) or `name` (alphabetical) |

### Link graph

#### `get_backlinks`

Find notes that link to a given note, with one entry per matching source line.

| Param | Type | Default | Notes |
|---|---|---|---|
| `path` | string | (required) | Vault-relative path of the target note |

#### `get_outlinks`

List all outgoing wikilinks from a note. Shows valid, broken, and embed links separately.

| Param | Type | Default | Notes |
|---|---|---|---|
| `path` | string | (required) | Vault-relative path |

#### `find_orphans`

Find disconnected notes - no inbound links, no outbound links, or both.

| Param | Type | Default | Notes |
|---|---|---|---|
| `include_outlinks_check` | bool | `true` | Also report notes with no outgoing links |
| `max_results` | int | `200` | Cap per category |

#### `find_broken_links`

Find wikilinks pointing at notes or canvases that don't exist.

| Param | Type | Default | Notes |
|---|---|---|---|
| `folder` | string | `null` | Limit scan to a folder |
| `max_results` | int | `200` | Positive occurrence limit. Truncated reports omit totals. Increase this limit for more results. |

#### `get_graph_neighbors`

Walk the link graph outward from a note via BFS.

| Param | Type | Default | Notes |
|---|---|---|---|
| `path` | string | (required) | Starting note path |
| `depth` | int | `1` | BFS depth, 1-5 |
| `direction` | string | `"both"` | `inbound`, `outbound`, or `both` |

### Canvas

#### `read_canvas`

Read the full `canvas` object, or supply one ID to get a `node` or `edge` with full text, styles and custom fields. For paged responses, repeat the same arguments with `cursor=next_cursor` until it is null. Join the `text` fields without separators and parse the resulting JSON. Restart if the report changes.

| Param | Type | Default | Notes |
|---|---|---|---|
| `path` | string | (required) | Vault-relative path to .canvas file |
| `node_id` | string | omitted | Node ID from the canvas |
| `edge_id` | string | omitted | Edge ID from the canvas |
| `cursor` | string | omitted | Continuation from the previous page |

#### `create_canvas`

Create a new .canvas file with optional initial nodes/edges. Fails if it already exists.

| Param | Type | Default | Notes |
|---|---|---|---|
| `path` | string | (required) | Vault-relative path for the new canvas |
| `nodes` | string | `null` | JSON array of node objects, e.g. `'[{"type":"text","text":"Hello"}]'` |
| `edges` | string | `null` | JSON array of edge objects |

#### `add_canvas_node`

Add a node (text/file/link/group) to a canvas. Position auto-computed via grid layout if omitted.

| Param | Type | Default | Notes |
|---|---|---|---|
| `canvas_path` | string | (required) | Path to the canvas |
| `node_type` | string | (required) | `text`, `file`, `link`, or `group` |
| `text` | string | `null` | Text content (for text nodes) |
| `file` | string | `null` | Vault-relative file path (for file nodes). For markdown notes the `.md` extension is optional and a bare name resolves Obsidian-style; the full path is stored. Attachments (images/PDFs) must be given with their extension. |
| `url` | string | `null` | URL (for link nodes) |
| `label` | string | `null` | Display label |
| `x` | int | `null` | X position. Auto-placed if omitted |
| `y` | int | `null` | Y position. Auto-placed if omitted |
| `width` | int | `250` | Node width in pixels |
| `height` | int | `60` | Node height in pixels |
| `color` | string | `null` | Obsidian preset `"1"`-`"6"` (red, orange, yellow, green, cyan, purple) or hex `"#FF0000"` |

#### `update_canvas_node`

Update any property of an existing canvas node by ID. Only provided fields are changed.

| Param | Type | Default | Notes |
|---|---|---|---|
| `canvas_path` | string | (required) | Path to the canvas |
| `node_id` | string | (required) | ID of the node to update |
| `x` | int | `null` | New X position |
| `y` | int | `null` | New Y position |
| `width` | int | `null` | New width |
| `height` | int | `null` | New height |
| `color` | string | `null` | Preset `"1"`-`"6"` or hex `"#FF0000"` |
| `text` | string | `null` | New text content |
| `file` | string | `null` | New file reference |
| `url` | string | `null` | New URL |
| `label` | string | `null` | New label |

#### `remove_canvas_nodes`

Remove nodes by ID. Auto-removes dangling edges.

| Param | Type | Default | Notes |
|---|---|---|---|
| `canvas_path` | string | (required) | Path to the canvas |
| `node_ids` | string | (required) | JSON array of node ID strings, e.g. `'["id1","id2"]'` |

#### `add_canvas_edge`

Add an edge between two canvas nodes with full property support.

| Param | Type | Default | Notes |
|---|---|---|---|
| `canvas_path` | string | (required) | Path to the canvas |
| `from_node` | string | (required) | Source node ID |
| `to_node` | string | (required) | Target node ID |
| `from_side` | string | `null` | Anchor side on source: `top`, `bottom`, `left`, `right` |
| `to_side` | string | `null` | Anchor side on target |
| `from_end` | string | `null` | End style on source side (e.g. `arrow`, `none`) |
| `to_end` | string | `null` | End style on target side |
| `color` | string | `null` | Preset `"1"`-`"6"` or hex `"#FF0000"` |
| `label` | string | `null` | Edge label text |

#### `update_canvas_edge`

Update properties of an existing canvas edge by ID. Only provided fields are changed.

| Param | Type | Default | Notes |
|---|---|---|---|
| `canvas_path` | string | (required) | Path to the canvas |
| `edge_id` | string | (required) | ID of the edge to update |
| `from_side` | string | `null` | New source anchor side |
| `to_side` | string | `null` | New target anchor side |
| `from_end` | string | `null` | New source end style |
| `to_end` | string | `null` | New target end style |
| `color` | string | `null` | Preset `"1"`-`"6"` or hex `"#FF0000"` |
| `label` | string | `null` | New label |

#### `remove_canvas_edges`

Remove edges from a canvas by ID.

| Param | Type | Default | Notes |
|---|---|---|---|
| `canvas_path` | string | (required) | Path to the canvas |
| `edge_ids` | string | (required) | JSON array of edge ID strings |

### Index management

#### `vault_index_status`

Check search readiness in `search`. When available, diagnostics also include `files`, `chunks`, `pending` and `degraded`. No arguments.

#### `vault_reindex`

Reindex one note incrementally, or build and atomically publish a new generation
when the path is omitted.

| Param | Type | Default | Notes |
|---|---|---|---|
| `path` | string | `null` | Vault-relative path to reindex a single note. Extensionless paths accept a unique basename. Use an exact `.md` path for a deletion. Omit for full vault |

## MCP resources

- `obsidian://note/{path}` - read a note by path, encoding nested paths as one segment such as `folder%2Fnote.md`
- `obsidian://tags` - all tags
- `obsidian://daily` - today's daily note

Shared mode also exposes vault-qualified forms such as `obsidian://vault/work/note/Research%2FPlan.md`, `obsidian://vault/work/tags` and `obsidian://vault/work/daily`. Use the same vault for a continuation.

Single-vault note and daily resources still return literal body text when it fits. Their generated pages and errors carry `_meta["some-vault-some-mcp/format"]` on the resource content item. Note tool calls use JSON.

Large resources return the first page. Continue through the first tool in `read_tools` with the returned cursor. A whole-note continuation also requires `resolved_path` as `path`.

## Tool name overrides

When you need to change the tool names and descriptions, a YAML file can be used. Create a YAML file, and set `some_vault_some_mcp_OVERRIDES` to its path:

```yaml
tools:
  search:
    name: "vault_search"
    description: "Custom description for this agent"
  get_note:
    name: "read_note"
disabled:
  - get_tags
  - find_orphans
```

Overrides apply at registration time. Useful for per-agent tool namespacing or disabling tools an agent shouldn't use if your agent doesn't support tool disabling.

## How search works

**Hybrid** (default) - runs both semantic and FTS (LanceDB full-text search, BM25-style) at 2x requested top_k, normalizes scores, combines with `semantic * 0.7 + FTS * 0.3`. Results appearing in both get a 1.2x boost. Returns top_k from merged set.

**Semantic** - embeds the query, runs vector similarity search against LanceDB.

**Exact** - scans raw vault files for literal substring matches. Not index-backed. Optional case sensitivity.

All search modes accept tag and folder filters. In single-vault mode without tag exclusions, ranked search uses the index for tag filtering.

Shared ranked search verifies each eligible file's live revision before using indexed chunks. Semantic mode ranks those chunks by cosine similarity. Hybrid mode adds BM25 calculated across the combined eligible corpus using the same weights and boost as above. It ranks before clamping displayed scores to 1.0. Exact mode filters live files and needs no index. A partial result distinguishes incomplete coverage from truncation to fit the response budget.

## Chunking

Splits markdown by heading hierarchy first, then by paragraph for oversized sections. Tracks heading breadcrumbs through the split - a chunk under `# A / ## B / ### C` gets heading field `"A > B > C"`. Metadata header prepended to embedding text: `[Title: X | Section: A > B | Tags: foo, bar]`.

## Wikilink resolution

Matches Obsidian's behavior in 4 steps:
1. Exact relative-path match (case-insensitive)
2. Path-suffix match (if link contains `/`)
3. Basename match with proximity tie-break (deepest shared path prefix with source)
4. Alias match (frontmatter aliases)

First matching step wins.

## Security boundaries

- Tool paths are validated against the vault root and reject `../`, null bytes,
  and static symlink escapes. These pathname checks do not close the concurrent
  symlink-swap race described as SR-04 in `SECURITY_REVIEW.md`.
- `.obsidian`, `.git`, `.trash` and `.vault-mcp-transactions` denied at the tool boundary and excluded from indexing
- Any folder whose name starts with `.` (for example `.claude/`) is skipped by the indexer and by note listings. Add more folder names with `VAULT_EXCLUDED_DIRS=external,archive` or with an `excluded_dirs: [external, archive]` list in the override file. These folders are hidden, not denied: search, listings, backlinks and link rewrites skip them, but a tool call with the exact path still works. The reserved directories above remain inaccessible.
- Bearer token authentication on every shared network request. Single-vault SSE can opt into API-key authentication.
- Docker container runs as non-root
- Frontmatter normalization rejects recursive aliases, excessive depth, excessive
  node or scalar-payload expansion, invalid timestamps, non-string mapping keys,
  and unsupported scalar types. Invalid metadata is discarded while the note
  body remains indexable.

### Index recovery

For systemd deployments, [stop the user service and preserve its private state](SYSTEMD.md#operations-and-upgrades) before manual recovery.

Full rebuilds retain the previous valid generation. In shared mode, keep the service's private state and vault backups together and rebuild the affected index while preserving pending transactions.

In single-vault mode, if a newly published index
must be rolled back, stop every server process using that `LANCE_DB_PATH`, back up
the complete index directory, then swap the `active` and `previous` table names in
`_index_manifest.json`. Write the edited JSON to a sibling temporary file and
atomically replace the manifest; do not edit it in place. Restart the server and
confirm `vault_index_status` reports the expected file and chunk counts. Keep the
backup until search results have been checked. If either named table is missing or
the manifest is malformed, restore the backup instead of deleting tables manually.

## Developing

### Setup

```bash
git clone https://github.com/russellsch/some_obsidian_some_mcp.git
cd some_obsidian_some_mcp
uv sync                           # default (fastembed CPU)
uv sync --extra gpu               # GPU-accelerated embeddings
uv sync --extra ollama            # Ollama provider
uv sync --extra openai            # OpenAI provider
```

### Running from source

```bash
VAULT_PATH=/path/to/vault uv run some-vault-some-mcp serve
```

To use a local checkout in your MCP client config instead of the PyPI package:

```json
{
  "mcpServers": {
    "obsidian-vault": {
      "command": "uv",
      "args": ["run", "--project", "/path/to/some_obsidian_some_mcp", "some-vault-some-mcp", "serve", "--transport", "stdio"],
      "env": {
        "VAULT_PATH": "/path/to/your/obsidian/vault"
      }
    }
  }
}
```

### Tests

```bash
uv run pytest tests/unit           # unit tests (fast, no external deps)
uv run pytest tests/integration    # integration tests (real LanceDB, may download ~130MB model)
uv run pytest                      # everything
```

Test fixtures live in `tests/fixtures/vault/`.

### Releasing

Keep feature PRs unbumped. Run `./scripts/release.sh patch`, `minor` or `major` from `main` to open a release PR. GitHub tags the verified merge before tests and publishes after CI passes. See [the release guide](RELEASING.md).
