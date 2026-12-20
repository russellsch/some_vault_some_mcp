# Targeted Markdown edits for the vault MCP

**Status** Implemented on `feat/targeted-note-edits` including ED-24–28 and the [pagination integration](large-notes-design.md), pending release.

**Baseline** Compare `c66d78a` with `06ebbec` (v0.2.1). Paths refer to the repository or `src/some_vault_some_mcp/`.

**Goal** Change a passage without sending the rest of the note back to the server. The server still reads and replaces one complete file locally.

## Caller experience

| Need | Call |
|---|---|
| Fix unique text | `edit_note(path, old_string, new_string)` |
| Check off one repeated item | Add `line` or `section` and copy the current revision |
| Insert text | Include the same unique anchor in both strings |
| Delete text | Pass `new_string=""` |
| Rename all literal occurrences in the body or a section | Set `replace_all=true`, preview, then apply against the preview revision |
| Locate text without loading a whole note | `find_in_note(path, query)` |
| Change several passages together | `patch_note(path, patch)` |
| Append, prepend or change YAML | Keep using the existing dedicated tools |

For example, a client finds a repeated task, then previews an edit. Substitute the full returned revision for the placeholder.

```json
{"path":"Projects/Website.md","query":"- [ ] Review","context_lines":2}
```

```json
{
  "path": "Projects/Website.md",
  "line": 143,
  "old_string": "- [ ] Review",
  "new_string": "- [x] Review",
  "expected_revision": "<revision from find_in_note>",
  "dry_run": true
}
```

Check the excerpt and count. To apply, resend the same edit with `dry_run=false` and the preview's source revision. On a conflict, fetch fresh context and reconsider the change. After an uncertain write, read before retrying. For example, inserting after an anchor can leave the anchor eligible a second time.

## Editing contract

The rules trace to the targeted-edit rollout and the existing vault contracts. The repository maintainer owns acceptance. Each phase below specifies the checks for its rules. The implementation and the remaining work are distinguished in [Implementation and acceptance](#implementation-and-acceptance).

```python
edit_note(path, old_string, new_string, *, line=None, replace_all=False,
          dry_run=False, expected_revision=None, section=None, section_id=None)
find_in_note(path, query, *, context_lines=3, case_sensitive=False,
             cursor=None, max_bytes=None)
patch_note(path, patch, *, dry_run=False, expected_revision=None)
```

Accept native MCP strings, integers and booleans. Omit unused selectors. Reject unknown keys, invalid combinations, empty selectors and coercions such as `"true"` to a boolean or `true` to line 1. Never drop an unsupported selector and execute a broader edit. Use strict Pydantic fields on these tools only. FastMCP 3.4.7 accepts both coercions with ordinary annotations.

Guard raw arguments for these registrations in FastMCP call middleware before framework validation can log rejected values. Map pre-handler argument failures to one bounded JSON `INVALID_ARGUMENT` item with MCP `isError=true`. Do not change unrelated tools. Test renamed tools, unknown fields, `dry_run="false"` and an oversized unknown key on the wire. Assert that none enter the writer. Inspect the complete `CallToolResult` in `tests/e2e/test_docker.py`. The generic text helper hides additional content.

The locked SDK can validate requests before call middleware and echo oversized invalid input. When editing is enabled, check the effective FastMCP `strict_input_validation` setting before serving. If true, fail startup with a clear compatibility error. Keep per-tool strict types and never switch off an operator's global setting. Document this constraint alongside the opt-in. Test both values of `FASTMCP_STRICT_INPUT_VALIDATION` with editing on and off. Verify refusal before serving in the incompatible combination and unchanged legacy behavior with editing off. Revisit this guard if the SDK supports bounded pre-validation errors. A standalone navigation release must independently meet its own wire contract.

### 1. Literal editing

- **ED-01** Resolve an existing Markdown note by vault-relative path. Allow omitted `.md`. Require the real folder path even if a basename would resolve on read. Never create a note, follow an alias or fall back to a search result.
- **ED-02** Match a nonempty `old_string` literally in the body, including indentation, spaces and case. Treat spaces and tabs as data. Reject an empty search string even on an empty note. Match code and link text just like other Markdown. Do not rewrite linked files.
- **ED-03** Require one eligible match unless the caller explicitly requests all. Detect overlaps by advancing one character after each start. Reject overlapping bulk matches, including `aa` in `aaa`. Never rematch inserted text. Resolve the target before reporting identical strings as unchanged.
- **ED-04** A positive integer `line` constrains the first character of the match to that physical line, counted from one including YAML and blank lines. A match can span lines. Two starts on that line are ambiguous. Never move to a nearby match. Reject `line` with `replace_all`.
- **ED-05** Intersect a line constraint with any section scope. Require the entire match inside the selected scope. A bulk edit replaces every eligible disjoint match there. Zero matches always fail. Without a revision, selectors describe the current snapshot only. They cannot establish that repeated text still denotes the same task.
- **ED-06** Use one revision format everywhere. Prefix the 64 lowercase SHA-256 hex digits of the raw file with `sha256:`. Include metadata, BOM and line endings in the hash. A supplied `expected_revision` must match this entire token. Check it before targeting, even on preview. Return `STALE_REVISION` with `current_revision` on mismatch for a validated readable note. Revisions identify bytes, so always validate the path separately.

### 2. Lookup and sections

`core/note_navigation.py` already owns live lookup and heading scopes. The [bounded-read rollout](large-notes-design.md#work-package-1-bounded-source-reader) reuses these and moves lookup registration once. Lookup remains independent of indexing and splitting.

- **ED-07** Search the live source for a nonempty literal query. Return `kind=note_matches`, `resolved_path`, `revision`, `query`, `matches`, `next_cursor` and `truncated`. Each match carries `line`, `match_range`, `page_start_byte`, `snippet_start_byte`, `snippet` and `editable`. Use half-open raw byte ranges and a line-start page anchor. Record the snippet's absolute starting byte separately. Keep the snippet contiguous and put clipping markers outside it. Use `editable` to indicate eligibility for literal replacement at the supplied path, without promising filesystem permissions. Flag metadata, unsupported write paths and incompatible source formats as ineligible. Preserve the original spelling, whitespace and line endings in snippets. Keep display line numbers outside the text. Never use the stripped lines from `tools/search.py` as source.
- **ED-08** Bound context to the requested nonnegative count of lines on each side, then trim context to fit at UTF-8 boundaries. Mark clipped snippets. Preserve the whole matched text or return a bounded error asking for a shorter query. Map case-insensitive results back to complete original characters, including length-changing folds. Edits always use the exact source spelling.
- **ED-09** Continue from the next candidate start, including overlaps. Bind a stateless versioned cursor to canonical path, revision, query digest, case mode, context, budget and validated source position. Include no note text. Recheck all inputs on every call. Return `INVALID_CURSOR` for mismatches and `STALE_REVISION` for changed bytes. Each nonterminal page advances. Use null only at exhaustion. Use the proposal's `truncated` flag for a deliberate scan cap, never as a substitute for a continuation. Reject a page budget that cannot hold one result and its cursor.
- **ED-10** Use one navigation scanner for lookup and edits. Recognize ATX headings with zero to three leading spaces, one to six hashes and whitespace or end of line. Trim outer spaces and optional whitespace-separated closing hashes. Exclude fenced code. The current `core/markdown.py` strips arbitrary indentation, so do not reuse that behavior for targeting. Return the containing section's ordinal ID and breadcrumb on matches where available. Scope by exact heading title or full breadcrumb with ` > ` separators. Collect both title and breadcrumb matches. Deduplicate by heading position and reject ties. A section covers its own heading through just before the next heading of equal or higher rank, including descendants. Require an explicit match even when the note has no headings.
- **ED-11** Reject simultaneous `section` and `section_id`. Require a matching `expected_revision` for a source-order section ID. On ambiguous headings, offer bounded candidate IDs, breadcrumbs and lines. For ambiguous structure reject section targeting with `UNSUPPORTED_STRUCTURE` and omit section hints from lookup. Plain literal editing remains available.

For the first section grammar, support top-level backtick and tilde fences with zero to three spaces of indentation. Open with at least three markers. Close with the same marker, at least the opening run length and only trailing horizontal whitespace. Reject ambiguous scans, including unclosed fences, backticks in a backtick information string, and fence-like delimiters with tabs or deeper indentation. Reject unsupported container fences and possible Setext headings when they could change section boundaries. Use the same confidence check on navigation IDs. Never silently broaden the scope if a heading is missing or ambiguous. Keep code and link extraction behavior unchanged for legacy callers. This scope is lexical and does not interpret plugin syntax.

### 3. Context patch format

Use one path argument and one patch string. The following example changes a task and inserts a decision. Each unchanged line starts with one space.

```diff
@@
 ## Progress
-- [ ] Design database
+- [x] Design database
@@
 ## Decisions
+- Use PostgreSQL
```

- **ED-12** Parse one or more hunks. Each starts with exactly `@@` on its own line. Every record has one prefix followed by literal payload. Space retains a line, `-` removes one and `+` inserts one. An empty payload represents a blank line. Preserve all payload whitespace. Accept LF or CRLF framing and an optional last framing newline. Reject unprefixed blank lines, prose, file headers outside hunks, numbered hunks, commands and unknown syntax. Treat header-like payload inside a record as literal text. Never invoke a shell or an external patch program.
- **ED-13** Match the sequence of context and removed lines as complete consecutive body lines. Require a nonempty original sequence and at least one change record per hunk. An insertion needs context. Deletion may remove the entire matched sequence. Treat an empty file as having no anchor. Require a unique location per hunk on the original snapshot. Reject overlapping source spans, including shared context. Adjacent disjoint hunks are legal. Report the one-based failing hunk. No fuzzy matching, line offsets or implicit ordering guesses.
- **ED-14** Build each replacement from retained and inserted lines. Preserve retained line payloads. Use the note's separator between lines, including after an unterminated context line when appending. Preserve the separator before any following unaffected line. A replacement reaching EOF inherits the original final-newline state when it emits lines. Deleting a terminal span leaves all preceding bytes untouched. Reject cases needing a separator change outside the hunk. Require emitted lines to round-trip through the line reader with the inherited EOF state. An empty file has zero lines. A final terminator creates no extra phantom line. Reject a final empty payload at unterminated EOF. Use literal edits for precise final-newline changes. Validate every hunk and output boundary before committing once. Reject a no-op hunk so a mixed patch cannot appear fully applied.

### 4. Results, preview and recovery

- **ED-15** Run the same targeting, validation and output calculation for preview and apply. A preview never writes, stages a file or triggers indexing. Its lock ends with the call. It cannot promise future write access. No-op edits skip the write. Return one JSON text item. Include `kind` (`preview`, `edited` or `unchanged`), `resolved_path`, `source_revision`, `result_revision`, `count`, `changes` and `truncated`. Count matched occurrences or hunks. Each change gives the original line range and bounded before/after excerpts. For a preview, identify the result revision as predicted. Return the original revision for the apply precondition.
- **ED-16** Return `kind=error`, stable `code`, short `message` and only safe optional fields. Include candidate line numbers and verbatim excerpts for ambiguity or a line mismatch. Suggest more context or a fresh lookup on `NO_MATCH`. Include the failing hunk for `INVALID_PATCH` or `OVERLAP` when known. Other codes include `INVALID_ARGUMENT`, `INVALID_PATH`, `NOT_FOUND`, `INVALID_UTF8`, `PROTECTED_FRONTMATTER`, `AMBIGUOUS_MATCH`, `STALE_REVISION`, `LIMIT_EXCEEDED` and `WRITE_FAILED`. Never echo an unbounded argument or expose absolute paths. Refer only to available tool names after overrides.
- **ED-17** Read `VAULT_MAX_READ_RESPONSE_BYTES` (default 12 KiB, minimum 512 bytes) and `VAULT_MAX_SOURCE_BYTES` (default 8 MiB, minimum 1 byte) once per server. Apply these limits to converted MCP results and raw snapshots respectively. Keep the combined 8 MiB text argument guard independent. See [the large-note design](large-notes-design.md#configuration-increment-on-the-editing-branch) for continuation and rollout checks. Use the same ceiling for the resulting file so it remains readable. These starting values support the reported 400 KB case. Measure before release. Limit variable-length fields, including escaped text, cursors, metadata and errors. Drop optional detail before failing with a small fixed error. Compute preview excerpts from changed spans instead of diffing entire files. Keep exact counts even if details are clipped. Use a text-only `ToolResult` with no output schema. Set `is_error` for failures. Verify that neither transport duplicates structured output.
- **ED-18** Preflight request size, number of hunks, candidate work and expanded output before expensive allocation. Derive implementation ceilings from repeated-line and long-line fixture measurements before enabling a phase. Stop at the second match for single-target ambiguity. For bulk edits, count and check size before assembly. Stream spans or rescan the same immutable snapshot. Bound hunk scanning work as well as output bytes. Fail closed on exhausted work budgets. Never silently apply a prefix of a bulk edit or patch.

## Shared write path

Keep `tools/edit.py::_apply` as the only targeted write path. It owns locking, snapshot validation, revision checks, preflight, final verification and publication. Literal edits count disjoint matches and retain only a bounded preview sample. Patches resolve complete line spans against the same immutable bytes. Keep those planners separate. Do not allocate a span list for every bulk literal match.

1. **ED-19 — Path and snapshot.** Validate before reading. Reject absolute paths, traversal, nulls, protected directories and nonregular targets. Reuse `ensure_md_extension` and `resolve_vault_path`. Lookup may follow an in-vault symlink to an allowed regular Markdown file. Return its canonical path. For edit, patch and their previews, reject symlink components, junctions, reparse points and hard-linked targets. Inspect the supplied components before resolution can erase their spelling. Recheck containment, target type and identity inside the lock and before publication. Keep existing hidden-folder discovery policy separate from exact-path access. Only support trusted local vaults with stable parent directories. Concurrent hostile path substitution is outside the existing pathname model.
2. **ED-20 — Source fidelity.** Read bounded bytes, decode strict UTF-8 and keep a leading BOM outside the editable body. Match raw bytes. Normalize the supplied literal or patch records to the source separator while retaining original byte offsets. Use LF if none exists. Reject mixed endings or lone CR for editing. Preserve all other bytes, including trailing spaces and absent final newlines. Reject invalid UTF-8, NUL and unencodable inputs. Retain original byte positions for diagnostics.
3. **ED-21 — Frontmatter.** Locate the raw body start after any BOM and an initial YAML block, including its closing line terminator. Factor the boundary scan from `core/frontmatter.py` without changing existing parsed read behavior. Never use the stripped body as an offset. Reject ambiguous, unterminated or over-limit opening fences. Recheck the candidate with the same scanner. Require the original BOM and metadata prefix and their boundaries to remain identical. Reject edits that introduce YAML at the start. Keep dedicated metadata editing separate.
4. **ED-22 — Serialization.** Hold `file_locks` from snapshot through publication in the server event loop. Coordinate `move_note` with the same locks for source and destination in consistent order, deduplicating keys. Hold them from source validation through the scan and rename. Capture each referrer's raw bytes and identity during the move scan. Record the moved destination's identity under lock. Release the pair before starting referrer rewrites. For each rewrite, take destination and referrer locks together in the same order. Recheck the destination's identity. Require the referrer to retain its scanned identity, resolved path and bytes. Keep both locks through the rewrite. On replacement, deletion or uncertain identity, skip the affected rewrite and report it through `failed_referrers`. Suppress the existing “No other notes referenced this file” message on partial failure. Use stable file identities with reuse protection. When unavailable, hold all scanned paths through publication and link rewrites. Apply ED-28 to changes in the listing. Use common lock keys for filesystem aliases on supported hosts. Never rely on path existence alone. Preserve the existing exclusive move and recovery behavior. Test case-only moves and lock ordering.
5. **ED-23 — Publication.** Use `core/atomic_write.py::atomic_replace_bytes` for targeted edits. Retain current text callers. Stage a sibling temporary file exclusively, keep it private while populating, preserve destination permission bits and close before replacing. Recheck source bytes and identity immediately before `os.replace`. Abort mismatches, including deletion, and clean up only the operation's own temporary file. Replacement is the commit point. Prepare the bounded success result first. Do not turn a completed replacement into a reported rollback on a later error. Let the watcher update the index as usual.

### Failure model and retry

These locks coordinate participating tasks in a single event loop. A different process, Obsidian or sync software can still change a file after the final check. Atomic rename prevents partial visibility. It cannot provide conditional replacement against those writers, power-loss durability or undo. Document the single-writer assumption and require a quiescent vault for unattended bulk edits. Use version history or a vault backup for recovery after a committed mistake.

After a lost apply reply, repeat the preview with the original source precondition. Use `current_revision` on a stale response when available. If absent, read again before retrying. A live token matching the predicted result means the desired bytes are present. If the original bytes remain, review the preview before reapplying. Otherwise read the changed note. Without a prior preview, inspect the source before deciding. Never infer who made a change from a digest.

## Implementation and acceptance

### Corrections before sharing the edit code

These corrections close gaps found at `06ebbec`. Keep the checks below when modifying shared read and edit code.

- **ED-24 — Replayable previews.** A changed preview shall leave enough space under the application text limit for apply with its source revision. In `editing_tools.py`, count the UTF-8 text arguments plus the missing `sha256:` token and 64 hex digits when previewing without a revision. Count a supplied token once. Keep the independent 8 MiB guard. Test literal and patch requests exactly at the replayable boundary and one byte over it. The over-limit preview must fail before staging.
- **ED-25 — Consistent results.** For identical source and arguments, preview and apply shall make the same result-size and excerpt decisions. In `tools/edit.py::_result`, budget both changed outcomes using `preview`, then set the actual kind. Keep `unchanged` separate. At 512 bytes test `x` to `b` with a 174-byte ASCII resolved path. Both calls must refuse before publication. With `a.md`, match the entire 105-byte run of `a` as one literal and replace it with `b`. Use `replace_all=false`. Compare counts, revisions, excerpts and truncation across calls.
- **ED-26 — Usable section hints.** Lookup shall suggest a section only when its scope contains the entire match. In `core/note_navigation.py::_hints`, pass match spans and omit uncertain hints. A safe first cut drops the hint when the hit crosses the next heading. Never widen an edit to make a hint work. Suppress IDs and breadcrumbs if the body boundary is ambiguous, including possible bare-CR YAML. Preserve unscoped hits.
- **ED-27 — Failed publication.** A failed replacement shall leave the path generation unchanged. Both `atomic_replace_bytes` and `atomic_write` currently call `mark_mutation` before `os.replace`. Move the increment immediately after success, still under the lock and without an intervening await. Keep ED-23's commit point. In `tests/unit/test_edit_publication.py` pause a move before its referrer rewrite. Fail each replacement path on that referrer. Check the original bytes, identity and generation, then let the move finish. Require the link to be rewritten. A successful concurrent replacement must still invalidate the scan, even with identical bytes.
- **ED-28 — Move scan consistency.** A move with link updates shall not rename the source on a stale scan. Apply this rule with and without stable inode IDs. In `tools/write.py` recheck the complete candidate set after the asynchronous scan. Verify that no scanned note changed during the scan, including notes that initially had no links. Compare current identities and committed path generations under ED-22. Keep the existing per-referrer checks after rename.

Immediately before rename, abort on drift or release the locks and retry from a new listing. Do not yield between the last check and rename. Never acquire additional locks out of order. Test creating a referrer while waiting for the source lock and during the scan. Also append a link to a previously unrelated note during the scan. On both filesystem paths the move must process the reference or leave the source in place.

**Lookup work.** Bound candidate collection by the cumulative raw bytes of complete matches plus minimum item overhead and one lookahead. Every hit must include the full match. A count derived only from the page budget wastes work on long, overlapping literals. Preserve ED-09, including checks for unseen spellings when collection stops early. Do not mistake a partial scan for exhaustion.

Test `é` followed by 400,000 copies of `a` with a case-insensitive query of `budget // 2 - 500` copies of `a`. At 12, 32 and 64 KiB count spans consumed as well as returned bytes. Expect one hit per page and bounded lookahead independent of the growing budget. Replay several cursors and compare starts with a reference scan.

Keep heading hints optional. Bound their work per page and discard all hints when the full structure cannot be checked within the allowance. Choose the allowance from dense and typical note measurements. Preserve useful hints on ordinary notes. Do not apply that shortcut to explicit section targeting. Compare repeated pages over 400,000 bytes of `#\n` with `X\n`. Verify identical match ranges for newline queries, advancing cursors and no unverified hints. Measure heading and line-table costs separately.

For ED-26, find `foo\n# B` in `# A\nfoo\n# B\nbar\n`. The match must have no `s-0001` hint. An explicit edit scoped to A still fails with `NO_MATCH`. A bare-CR file containing `---`, `# YAML`, `---` and `text` must never advertise the YAML comment as a heading.

Run write tests on temporary vaults. Verify replay on an unchanged file when both requests fit the transport. Keep the final read and identity check under the write lock. A read page, cursor or successful preview never grants permission to publish.

**Transport boundary.** The SDK in the locked SSE build caps each serialized JSON-RPC POST at 4 MiB before tool validation. It counts framing and escaping. ED-24 covers the server’s 8 MiB combined text guard. Neither a preview nor a lookup can guarantee that a later serialized request fits a client, proxy or transport. When lookup returns a revision, include it as `expected_revision` in both preview and apply. If the apply request is too large, shorten the edit and preview again. Never drop the precondition to fit.

Document this distinction in the README. Test stdio and SSE separately with plain and escaped arguments. Exercise an SSE preview that exactly fits and a guarded apply that receives HTTP 413 before dispatch. Verify no write. Also verify a smaller guarded apply succeeds. Cover cursor replay near the same transport limit.

### Phase 1 — Literal edits and preview

The initial ED-01–06 and ED-15–23 implementation lives in `core/note_source.py`, `core/frontmatter.py`, `tools/edit.py`, `core/atomic_write.py` and `tools/write.py`. `server.py` and `editing_tools.py` register through `_reg`. Write tools remain destructive, non-idempotent, independent of `IndexGate` and gated by `VAULT_ENABLE_NOTE_EDITING=true`. Preserve overrides, duplicate detection and the legacy write callers.

**Gate** Compare whole-file bytes for unique, repeated, overlapping, adjacent, multibyte, same-line and multiline matches. Cover empty replacement, insertion, unchanged, constrained bulk rejection, expansion and preview parity. Test BOM, CRLF, mixed endings, final newline, code fences, YAML boundaries, invalid bytes, path aliases and denied paths. Inject stale edits, delete, move, changed referrers, staging and rename failures. Verify no unintended file changes, no orphan temporary files on handled failures and preserved modes. Force a pause after moving A to B, then move B to C and recreate B before updating a link to A. Require a reported conflict with the referrer unchanged, or prove the competing operations wait. Verify the MCP move summary reports failed rewrites accurately. Check registration, strict schema, disabled tools, read-only mounts, bounded errors and recovery after a lost reply. With lookup disabled, cover a deletion leaving an empty body, an anchor-preserving insertion and a third-party change.

### Phase 2 — Live lookup and section targeting

ED-07–11 use the existing lookup and scanner. Share raw source positions with read pages. Use the canonical `resolved_path` and `revision` for a targeted read or preview. For a known match use `match_range.start_byte` for direct access, even mid-line. Apply with the preview's `source_revision`. Byte offsets are read positions only. Existing edit selectors still require exact text. A section edit includes descendants, even when a section read shows only the heading's own text.

**Gate** Test a 400 KB note without headings, giant lines and folded Unicode. Cover duplicate and nested headings, code fences, repeated text, section boundaries and scoped bulk edits. Verify exact ranges by slicing raw bytes. For multiple folded hits on one clipped line, subtract `snippet_start_byte` from both match offsets. Verify the resulting UTF-8 byte slice recovers each original spelling. Exercise cursor replay across changes, files, queries and budgets. Prove forward progress, budget compliance and usability with the index unavailable. Confirm one registration, correct override names and unchanged revision reuse across find, preview and apply before and after lookup moves to read registration. Test lookup through an in-vault symlink and refusal to edit through it. Place a sibling heading between two four-space-indented backtick runs. Even with a current revision, preview and apply scoped to the first heading must never target the sibling.

### Phase 3 — Atomic context patches

`core/note_patch.py` implements ED-12–14. `patch_note` shares ED-15–23 with literal edits. Keep the grammar independent of operating-system patch utilities.

**Gate** Test the example, blank lines, literal prefixes, CRLF and both EOF states. Cover anchors, deletions, out-of-order hunks, adjacent hunks, shared context and invalid syntax. A stale, missing, repeated, conflicting or oversized final hunk must leave the complete file untouched. Test `@@\n A\n+\n` on `A` (reject) and `A\n` (produce `A\n\n`). Reject `@@\n-A\n+\n` on `A`. Verify exactly one replacement for a successful multi-hunk call and zero for preview. Test the wire budget and compare the preview result revision with the committed bytes.

### Phase 4 — Format decision

The [scripted evaluation](note-editing-evaluation.md) supports keeping both existing write tools. Defer whole-section replacement and standard unified diffs. Revisit only with client evidence of excess copying, retries or conversion failures. Validate descendant boundaries and revision checks for section changes, or path, hunk counts and EOF rules for diffs. Keep regex replacement, fuzzy matching, bare range overwrites and cross-file transactions out of targeted edits.

## Release and rollback

Ship each phase only after its gates and independent review of the implementation pass. Test against the locked environment and supported package installs. Use unit, integration and Docker MCP tests, including read-only and disposable writable mounts. In the README, reconcile the registered tool list with actual enabled tools. Avoid hard-coded counts.

Disable an affected tool by its original YAML name and restart. At `06ebbec` turning off editing removes all three tools. After the bounded-read migration it removes the two writers. Disable `find_in_note` separately in YAML to withdraw lookup. If a shared helper regresses existing behavior, deploy the previous package and configuration. No data migration is required. A software rollback leaves committed note edits in place. Restore selected content from a verified backup while writers are stopped, then verify the live note and index.
