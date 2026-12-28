# Optional Git autosave

Implementation of the B4 design is authorized. The interval default and attempt budget retain their proposed values.

The design baseline is `7b801ee6c5049a002035d4fbf32ac07b9160fb79`.
B4 supersedes the original current-branch design. Autosave keeps snapshots in a dedicated local Git ref.

## Terms

| Term | Meaning |
| --- | --- |
| Autosave ref | The local Git reference `refs/vault-mcp/autosave`. It identifies the latest published snapshot. |
| Direct ref | A Git reference that holds an object ID. A symbolic ref names another ref. |
| OID | A Git object identifier. |
| Tree | A Git object that records file names, modes and content references. |
| Snapshot commit | A Git commit object that records an eligible tree and its autosave metadata. |
| Real index | The repository index that records tracked paths and staging for ordinary Git operations. |
| Private index | A temporary Git index used to construct a snapshot tree. |
| Vault gate | The exclusive `RootLock` operation gate that coordinates capture with mutations and recovery. |
| Compare-and-swap (CAS) | A ref update that succeeds only if the old value matches the expected value. |
| Commit command | The command that completes a prepared Git ref transaction and publishes the snapshot. |
| Reconcile the outcome | Inspect the autosave ref to determine whether an attempted publication occurred. |

## Operator behavior

### G01. Opt-in and schedule

The operator enables autosave separately for each vault. Autosave is disabled by default.
`interval_seconds` shall be a positive integer within the platform timer range. The proposed default is 300 seconds.

The server lifecycle owns one background worker for the enabled vault.
While the server runs, the worker shall check the vault at the configured interval.
The worker shall skip immediate snapshots at startup and shutdown. It shall skip missed intervals.

At the first eligible interval, the worker shall create one baseline snapshot if the autosave ref is absent.
This includes a clean working tree or an empty eligible tree.
After a baseline exists, an unchanged eligible tree shall produce no snapshot.

### G02. Supported repositories

Use Git to detect the repository. The presence of a `.git` directory alone is insufficient.
Require a non-bare worktree with an existing `HEAD` commit.
The worktree root shall equal the resolved vault root.

V1 supports ordinary standalone repositories.
For a linked worktree, submodule, nested repository or parent repository, pause with an explicit reason.
Never initialize a repository.
If Git is missing or the vault is outside a repository, the worker may retry at the next interval.

### G03. Local history and inspection

The worker shall store snapshot commits at `refs/vault-mcp/autosave`.
The first snapshot commit shall have no parent. Each later snapshot commit shall have the previous snapshot as its sole parent.

The worker shall leave `HEAD`, branches, the real index, working files and user staging unchanged.
The operator can inspect snapshots with these commands.

```sh
git log refs/vault-mcp/autosave
git show refs/vault-mcp/autosave:path
```

Autosave shall provide no automatic restore tool. It shall perform no push, pull, checkout, reset, pruning or history rewriting.
An ordinary clone or push might omit this custom ref. Treat this local history as on-device retention.

### G04. Snapshot contents

The worker shall include eligible new, modified and deleted content from all editing sources.
This includes changes already present when the operator enables autosave.
The operator controls snapshot scope independently of MCP caller visibility and tag filters.

Apply normal Git ignore rules to untracked files. Keep tracked files eligible unless a hard exclusion applies.
Always exclude the following paths, including when tracked.

- `.git`, `.trash`, `.vault-mcp-transactions` and `.vault-mcp-stages` at every depth.
- Legacy move journals.
- Configured server databases and state.

Do not traverse symlinks, nested Git repositories or submodules.
If the autosave history already contains forbidden server state, pause and leave the history intact.

### G05. Retention and privacy

Before opt-in, document that autosave retains the entire eligible vault.
This includes private-tag notes and `.obsidian` settings unless ignore rules exclude them.
Document that permanent deletion leaves earlier Git snapshots intact.

Support trusted operator-owned repositories only.
Keep filenames, raw Git stderr, paths and snapshot contents from unauthorized MCP clients.

## Capture and publication

### G06. Build the eligible tree

#### Git command rules

Use Git tree and commit plumbing. Pass arguments as arrays and use NUL-delimited paths.
Use a sanitized Git environment and explicit repository, worktree and index locations.
Disable hooks for every command, including reference-transaction hooks.
Disable Git replacement objects and lazy object fetching for every command.
Reject partial or shallow repositories and repositories with missing required objects.
Never use shell interpolation.

The trusted operator-owned repository assumption excludes adversarial Git metadata changes by the same OS user.
Support ordinary concurrent Git operations. Preserve normal manual commit behavior.

#### Enumerate and capture files

1. Validate the identities of the vault root, Git repository metadata and private temporary directories.
   Check for path aliases as part of validation.
2. Read the real index only to determine tracked paths and staging.
   Enumerate untracked paths with normal Git ignore semantics.
   Complete this enumeration before selecting the private index.
3. Select a disposable private index outside the vault. Begin with an empty index.
4. For each eligible source, apply the verified descriptor procedure below before writing its blob.
   Skip symlinks without dereferencing them. Preserve executable modes.
5. Use the private index to build the full eligible tree.
   Preserve the bytes on disk with raw Git blobs.
   Do not run clean or smudge filters, text conversion, external diff, LFS commands or hooks.

#### Verify and read each source

1. Open each source through the existing confined, descriptor-relative storage primitives with no-follow behavior.
   Reject symlink ancestors and unmanaged hard links.
2. Allow a managed split hard link only if the journaled inode, opened descriptor identity and link count all agree.
   Extend the existing managed-link check to accept and verify the opened descriptor identity.
   A path-only Boolean is insufficient.
3. Read bytes from the verified descriptor. Never reopen a path after validation.
4. After reading, recheck descriptor metadata before blob insertion.
   Path substitution shall never let a check validate a different open file.

### G07. Commit identity and cleanup

Use configured Git identity. If identity is absent, pause.
Create unsigned snapshot commits and bypass commit hooks. Document both behaviors before opt-in.

Start the commit message with `vault: snapshot` followed by a UTC timestamp.
Do not put filenames or note text in the message.

Before dispatch of the commit command, a failure shall leave the autosave ref unchanged.
After dispatch, follow G08 to reconcile an uncertain outcome.
A failure shall never roll back published history or change the real index or working files.
Remove temporary indexes. Unreachable objects from failed attempts may remain for normal Git maintenance.

### G08. Validate history and publish

#### Validate the current ref

1. Read the autosave ref without following symbolic refs. Require a direct ref if one exists.
   Record its previous OID.
2. If the ref is absent, prepare a baseline under the missing-ref precondition.
3. If the ref exists and its tip has no cached validation, validate the complete history.
   Require valid, complete trees without hard-excluded paths.
   Require a parentless first commit and exactly one parent on each later commit.
   Require matching version and vault identity throughout the chain.
4. Cache validation only within the process and only while the verified tip stays unchanged.
5. If history is malformed or foreign, pause.

Every snapshot commit shall include the version marker `Vault-MCP-Autosave: 1`.
Record the stable physical vault identity from the existing root identity machinery and the captured source `HEAD` OID.

The marker establishes structural provenance under the trusted operator assumption. It provides no authentication.
Malicious same-user forgery and deliberate external deletion or rewind of the autosave ref are unsupported.
Detection of these actions requires a second history ledger. The autosave ref remains authoritative.
Do not claim rollback detection.

#### Publish a complete snapshot

1. If the ref exists, compare the captured tree with the previous snapshot's tree.
   Publish only if the tree changed. Publish the baseline when the ref is absent.
   If a read or enumeration fails, abandon capture without publishing.
2. While holding the vault gate, finish the identity and recovery checks before prepare.
3. Start a ref transaction through `git update-ref --stdin` with `no-deref`.
   Use the exact old OID for CAS or require a missing ref on first creation.
4. Send `prepare`. While Git holds the ref lock, revalidate that the ref is direct if present.
   Never follow a symbolic ref. Never overwrite an unexpected value observed during an attempt.
   Abort the transaction if validation fails.
5. After prepare, release the vault gate before sending the commit command.
   The transaction publishes an already complete, immutable tree. Perform no further vault reads.
6. If the deadline expires before commit dispatch, abort the prepared transaction without publication.
   Otherwise, send `commit` to publish.

#### Reconcile an uncertain outcome

After commit dispatch, a timeout, shutdown, subprocess failure or lost acknowledgment can leave the outcome uncertain.

1. Terminate and reap the Git subprocess as appropriate.
2. Read the direct autosave ref again. Validate its marker and tree.
3. Report success if the ref identifies this snapshot.
4. Report no publication only if you establish that this transition did not occur.
5. Otherwise, retain `outcome-unknown` status and pause.
   Reconcile on restart or during operator inspection.

Never roll back the ref. A lost acknowledgment alone cannot establish definite failure.
Use the ref as the publication authority. Do not keep a separate success database.

If the parent dies, the Git child may still publish the complete snapshot.
The child cannot publish a partial tree. Git ref locking and CAS serialize the child against a new worker.
This protection also applies after `RootLock` is released.

On restart, treat the valid current ref as the committed outcome. Compare trees before retrying.
If a crash strands a ref lock, pause for operator inspection. Never delete or break the lock automatically.

## Coordination and status

### G09. Vault coordination and attempt budget

Use existing `RootLock` mutation and recovery coordination in single and shared modes.
Hold the vault gate from validation through tree construction and ref prepare.
Use the same exclusive gate that prevents multi-file mutations.
Hold the single-vault writer lock needed to exclude ordinary writers.
Skip a busy vault. Do not rely on the Markdown indexing watcher.

Validate activation, vault root identity and Git repository identity at entry and before publication.
Complete the checks that require vault reads before prepare, as specified in G08.

Start only after successful recovery. Stay inactive in navigation-only mode.
Pause if recovery reports warnings or transactions remain nonterminal.
Stable retained split backups alone need not block snapshots.
Stop and join the worker before releasing the vault lock.

Bound each attempt to a proposed total budget of 5 seconds, including subprocesses.
If the attempt times out before commit dispatch, abort without publication.
If it times out after dispatch, follow G08 to reconcile the outcome.
After repeated timeouts, expose a paused or error state.
V1 does not support vaults that exceed the budget. A staged capture design is needed to support those vaults.

Document that foreground operations can return their normal busy error while the worker holds the vault gate.
Preserve the busy error. Do not transparently replay foreground writes.

### G10. Courtesy checks and external edits

Pause during a merge, rebase, cherry-pick, revert or bisect.
Pause if `HEAD` is detached, staging is nonempty or the worker cannot determine any required state.
These checks are best effort. The private index and separate ref protect staging during concurrent manual Git operations.

Abandon capture if the worker observes a change to `HEAD`, the real index or the root during capture.
Abandon capture if a file disappears, a read fails or the worker observes a file change while reading.

External editors can write without taking MCP locks. A snapshot records best-effort file content.
It provides no atomic filesystem backup or guarantee of detecting every external multi-file edit or change-and-revert race.

### G11. Concurrency, retries and shutdown

Use existing cross-process vault locking to allow one capture at a time per physical repository.
Prepared publication may overlap a later capture.
Git ref transactions serialize publication. CAS with the exact old OID rejects stale candidates.
Each worker shall run at most one attempt at a time. Use no separate coordinator.

Apply finite time limits to every subprocess and to the whole attempt.
On timeout or shutdown, terminate and reap the worker's subprocesses.
Never kill unrelated processes. Release locks in `finally`.

Retry on the next interval. Repeated errors shall cause neither a busy loop nor an MCP crash.

When the operator disables autosave, stop new attempts.
Before returning, drain or terminate any in-flight attempt.
Report any uncertain outcome. Do not promise cancellation after commit dispatch.
Keep existing snapshots and leave working files unchanged.

### G12. Operator diagnostics

Expose these status labels to the operator.

- `disabled`
- `unsupported/not-repo`
- `idle`
- `running`
- `paused/error`

Report the last successful snapshot OID and time, the last check, and the reason.
Keep detailed diagnostics local. Do not create a caller-visible repository access path.
V1 has no manual commit command.

## Implementation scope

- Config and environment parsing, with a shared per-vault policy schema.
- Single-vault CLI and shared runtime lifecycle integration.
- One small core autosave worker with existing `RootLock` and recovery integration.
- Operator diagnostics, README and config examples.
- Unit tests and integration tests with disposable repositories.

Change existing tool schemas and exports only as needed for operator diagnostics.
Use no new dependency, separate daemon, event journal or persistent scheduler.

## Acceptance tests

Before shipping, verify the following behaviors. Confine all Git writes in tests to disposable fixtures.

| Requirements | Case | Required evidence |
| --- | --- | --- |
| G01, G11 | Opt-in and schedule | Disabled autosave does no Git work. A fake clock verifies timer behavior. Test configured interval validation and disabling and re-enabling. |
| G02 | Repository detection | The worker refuses a non-repository vault, parent repository, linked worktree and submodule. |
| G01, G03, G04, G06 | Tree capture | Verify the first snapshot and an unchanged tree. Capture additions, deletions, renames and binary paths. |
| G04, G06 | Path selection | Verify ignored tracked and untracked cases, including ignored neighbors. Verify hard exclusions, symlinks, staged-file crash remnants and tracked `.vault-mcp-stages`. |
| G03, G06, G10 | Git state preservation | `HEAD` and the real index stay unchanged, including during concurrent staging. |
| G06 | Data and aliases | No filter or hook runs. Alias and hard-link attacks fail before blob insertion. |
| G07 | Commit policy | Verify missing identity and the unsupported signing policy. |
| G08 | Ref compare-and-swap | Refuse symbolic and foreign refs and stale CAS attempts. Include same-OID symbolic substitution while preparing. |
| G06, G08 | History provenance | Verify ownership markers on restart and replacement masking. Confirm the limitation on detecting deliberate ref deletion. |
| G07, G08, G11 | Failures and cleanup | Verify cleanup on failure, timeout and shutdown. Exercise crashes before and after ref publication, parent death during prepare and commit, and stale locks. Delay acknowledgment after publication. |
| G09, G11 | Coordination | Verify recovery and mutation coordination in both modes, foreground read and write contention, and multi-process contention. |
| G05, G12 | Diagnostics | Verify status privacy. |

Plan convergence means the design review has no Critical or High findings.
Shipping still requires the implementation tests above. The operator rolls back the feature by disabling the worker.
Any cleanup of retained history requires a separate, explicit operator decision.
