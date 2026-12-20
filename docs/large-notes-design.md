# Large note navigation and splitting

**Status** Implemented on `feat/targeted-note-edits` after `06ebbec`. This document records the design, rollout and acceptance criteria. For the current tool contracts and supported split filesystems, see the [README](../README.md#read). Physical publication remains opt-in and requires a quiet vault.

**Integration** The [editing plan](note-editing-plan.md) shares source snapshots, heading IDs, lookup and byte limits with these readers. The implementation adds no new edit format.

## Background

The MCP serves Obsidian vault notes to language models. A note can contain hundreds of kilobytes of text. At the design baseline, `get_note`, `get_daily_note`, `obsidian://note/{path}`, and `obsidian://daily` can return a complete note body in one response. A single call can consume much of a model's context.

Search already indexes smaller chunks. The index chunker splits by heading and paragraph, adds overlap, strips some HTML, and prepends embedding metadata. Its chunks have no source byte ranges. They are useful for search, but they cannot provide a lossless read or a safe physical split. Semantic and hybrid results contain a short snippet and heading, but no exact source locator. Exact search can return a complete matching line, so it is another unbounded response path.

The write layer offers atomic creation or replacement of one file at a time. A physical split affects several files. It also changes Obsidian links, embeds, frontmatter scope, and relative paths. The split must have its own planning and recovery protocol.

### Goals

1. Keep default MCP responses bounded for large notes.
2. Let a model find and read the relevant passage without reading the whole note.
3. Preserve exact source content and stable location information across paged reads.
4. Let a user preview a physical split before any vault write.
5. Apply a split without overwriting files or silently breaking known references.
6. Recover safely from a process failure during a split.

### Scope limits

- The design covers Markdown notes. It does not split canvas files or attachments.
- Navigation is read only and must work without the search index or embedding provider.
- Splitting never runs automatically because a note crosses a size threshold.
- The first physical split version handles the declared Markdown grammar. Detected unsupported syntax blocks apply and appears in the plan. Arbitrary plugin syntax is outside that guarantee.
- Exact token use depends on the client and model. The server enforces a UTF-8 response byte limit, not a token guarantee.

## Requirements

The tables below record the requirements used for implementation. Existing editing defaults are recorded separately.

| ID | Obligation | Verification |
|---|---|---|
| LN-01 | A default read of a large note shall stay within the configured response limit. | Measure serialized responses for large fixtures. |
| LN-02 | Each successful raw navigation page shall identify the source revision. | Check every response variant. |
| LN-03 | A page cursor shall fail when the source bytes change. | Edit between page calls. |
| LN-04 | Concatenated whole-note pages shall reproduce the source bytes. | Reassemble pages and compare with source. |
| LN-05 | An outline shall distinguish repeated heading names. | Use duplicate and nested headings. |
| LN-06 | Navigation shall remain available while indexing is unavailable. | Start without a provider or database, then also test an unready index gate. |
| LN-07 | A split plan shall make no vault changes. | Compare the vault before and after planning. |
| LN-08 | Split apply shall reject a plan when its recomputed manifest differs. | Change the source or references after planning. |
| LN-09 | Split apply shall never replace an existing destination. | Create a destination before apply. |
| LN-10 | From commit until undo or finalize, a split shall retain an exact original backup. | Compare backup hash before and after commit. |
| LN-11 | An interrupted split shall have a defined recovery outcome. | Inject failures at each write step. |
| LN-12 | Apply shall reject detected references under the declared grammar whose behavior it cannot preserve. | Exercise the supported and unsupported reference fixtures below. |
| LN-13 | Every emitted search locator shall open a page on the cited live revision. | Follow each locator in integration tests. |
| LN-14 | Every successful nonterminal page shall advance its position in its stream. | Test the minimum page budget and long lines. |
| LN-15 | A split transaction shall not delete a destination it did not create. | Race a same-content destination with journal recovery. |
| LN-16 | A caller shall be able to discover an interrupted split without its receipt. | Crash before returning the ID, then page through status. |
| LN-17 | Undo and finalize shall preserve divergent private originals. | Write through an open handle after handoff. |
| LN-18 | A fitting, valid UTF-8 legacy read within the source ceiling without page arguments shall preserve its existing format. | Compare tool and resource text with baseline fixtures. |
| LN-19 | A revision-bound read shall use the exact canonical path. | Remove A/x.md while identical B/x.md remains. |
| LN-20 | Clients shall be able to distinguish generated pages from literal Markdown. | Read a small note containing a complete page-shaped JSON example. |
| LN-21 | Every generated hub and child shall fit the configured source ceiling. | Include generated prefixes in exact-limit and one-byte-over tests. |
| LN-22 | Undo shall preserve the resolved targets of surviving references under the declared grammar. | Add a Markdown link or Canvas node to a child after commit. |
| LN-23 | A completed rollback shall leave no pending recovery. | Interrupt rollback cleanup, restart twice, then retry apply. |
| LN-24 | Undo shall require proof that the live hub is the file published by this transaction. | Recreate an identical hub and simulate inode reuse. |
| LN-25 | Cleanup shall preserve unexpected private data from formerly public files. | Write through an open handle after undo, then attempt finalize. |
| LN-26 | Ranked search shall display a row only if its exact path is currently discoverable and its hash matches the live bytes. | Reuse an index across vaults and change exclusions. |
| LN-27 | Ranked queries shall use a generation built with the same embedding configuration. | Switch providers with identical dimensions. |

Source for these proposed requirements: the user request for efficient, safe large-note access. Owner: repository owner, pending acceptance. Status: proposed. The owner must accept numerical defaults and the split link policy before release. The implementation owner verifies accepted requirements against the recorded baseline and test revision.

## Architecture

### When indexing is unavailable

LN-06 covers startup and requests. At `06ebbec`, `cli.py` initializes the provider and database before serving. An unready `IndexGate` test covers only a running server.

Propose an explicit `serve --navigation-only` option for deployments without those dependencies. Reuse the normal transport, authentication, vault validation, path rules and overrides. Register only the enabled note readers, lookup and note resources from the same registration code. Skip provider setup, database access, watcher, recovery writes and all mutation tools. Reject a simultaneous forced reindex. Preserve existing startup errors in normal mode. Never silently change modes on a configuration failure.

Test startup with provider and database setup set to fail if called. Read a note, a daily note and both resources, use lookup and verify that no writer is registered. In normal mode verify these reads also work during indexing and after a failed initial build.

### Source snapshot and locations

Use `core/note_source.py::read_snapshot` once per read request. Preserve `tools/read.py::_resolve_note_relpath` fallback only for unbound initial reads. A first `max_bytes` alone still allows basename resolution. After validating the unbound legacy input, normalize harmless `./` and repeated separators before the snapshot read. Do not relax path checks for traversal, bound requests or edits. Test `./simple.md` and `folder//simple.md` through tools and resources. For a cursor, locator, section ID or `expected_revision` require the returned canonical `resolved_path` with no basename fallback. A matching revision alone cannot identify the file. Lookup and writes retain their exact path rules in ED-01 and ED-19.

Render legacy text from the same valid UTF-8 bytes. Normalize CRLF and lone CR to LF in the display copy before running existing frontmatter, tags and daily formatting. Raw pages, revision hashes, offsets and edits use untouched bytes. Reject invalid UTF-8 with a bounded error. Never use a formatted read as the source of a patch.

All content ranges use half-open **byte offsets** into the raw file: `[start, end)`. Display line numbers are one based and inclusive. The frontmatter range is separate from the body range. The reader must find the raw body boundary without the current parser's `.lstrip("\n")`, which would lose source position information.

Raw paging needs byte positions and UTF-8 boundaries only. Avoid a heading scan or a full line table for a sequential page. Always advance, including within a long line. Track whether the page starts or ends inside a line. Keep CRLF together when paging forward.

For later outlines, reuse the ED-10 scanner in `core/note_navigation.py`. Preserve its source-order IDs starting at `s-0001`. Give any synthetic body preamble a separate read-only ID (`preamble`). It must never shift a heading ordinal or become an edit selector. If heading detection or the body boundary is ambiguous, omit IDs and offer raw pages. Do not derive authoritative IDs from index chunks.

A heading's `own_range` ends at the next heading of any level. Its hierarchy ends at the next heading of equal or higher rank, or EOF. A default section read shows only `own_range`. Read with `include_descendants=true` to inspect the scope of a section edit, which always includes descendants. Use a fixture with the same literal inside a parent and its child. A parent-scoped edit without another selector must still reject ambiguity. Check an unchanged lookup, outline and section edit agree on the same heading ID and revision.

The navigation layer reads the live file, not the LanceDB row. This gives exact positions and keeps reads available before indexing completes. It does not persist a second copy of note content.

### Configuration increment on the editing branch

`02fdd60` introduced opt-in lookup, literal edits and context patches. `06ebbec` added the [ED-17 limits](note-editing-plan.md#4-results-preview-and-recovery). Use one immutable `NoteLimits` per server. Readers must receive these limits even when editing is off. No additional environment variables are needed for pagination.

The 512-byte minimum permits an error. A full match and cursor may require more. Keep lookup's checks for wider offsets, case folding, a complete next match and the independent request limit on cursor replay. Test cursor digit transitions and large source limits. Higher ceilings increase memory and scan costs.

### Pagination on existing tools

Extend `get_note` and `get_daily_note`. Both already select one note, so a caller can continue by repeating the same tool with `cursor`. A separate page tool would duplicate path resolution, overrides and documentation. Preserve the exact existing prose when a call without page arguments fits. An oversized response or any explicit page request returns the first applicable raw `note_page` immediately. Include the BOM and frontmatter when starting at zero. Exclude all display headers from `content`. A short body with huge metadata follows the same rule. Add outline and section tools later only for heading discovery and subtree selection.

Apply the source ceiling before parsing. Return a bounded `LIMIT_EXCEEDED` when a source exceeds it. No full-read bypass. Use the existing text-only `ToolResult` with `output_schema=None` to avoid duplicate structured content. Measure the converted result, including escaping, metadata and resource wrappers. Reuse the edit serializer for JSON text. Budget legacy prose as plain text. Keep the final converted size check on each path. A resource and a tool have different wrappers. Do not add page metadata to existing edits or lookup. Check the supported FastMCP version in both package and Docker tests.

Validate `max_bytes` as a strict integer from 512 through the server ceiling. A smaller request sets the entire page budget. Reserve mandatory fields and continuations before adding complete lines. Split long lines at UTF-8 boundaries. If even one code point and required metadata cannot fit, return a bounded `INVALID_PAGE_BUDGET` with retry guidance. Never issue a cursor that cannot progress under its budget. A path too long for the envelope yields a bounded error.

### Cursors and revisions

Keep lookup's existing v1 match cursor and replay rules (ED-09). Its callers repeat the query and options. Use a distinct versioned, URL-safe cursor for raw pages. Bind the tool mode, canonical path, revision, next byte, budget and any section scope. A match position, raw byte offset and heading ordinal have different validation rules. Reject cursor exchange across streams. Share validation only where the rules match.

Daily reads support sequential pages only. For a direct seek use `get_note(path=resolved_path, start_byte=…, expected_revision=revision)` when enabled. Reject `start_byte` and `expected_revision` on `get_daily_note`. A date alone cannot identify a previous note after daily settings change.

Daily cursors bind the original local resolution inputs and canonical path. Capture the initial local date and time once, including clock fields for time-based filename formats. Explicit dates still use local midnight. Never parse a formatted filename as an input date. Recompute with the captured time and current daily settings, rejecting changed paths or conflicting dates. Test `YYYY/MM/DD HH-mm-ss` across midnight. Remap the daily folder from A to B with identical files. The old cursor must fail, a fresh daily read may select B, and a direct seek by the original path must still target A or fail.

Treat unsigned cursors as untrusted positioning inputs. Revalidate access, mode, path, revision, bounds and UTF-8 boundaries on every call, including after a restart. Return `INVALID_CURSOR` for malformed tokens, conflicting inputs or invalid positions. Return `STALE_REVISION` when the same file's bytes change. Do not encode content. Never reuse a read snapshot for publication.

### Search connection

Add raw source ranges to index chunks in a later migration. The indexer can retain its normalized text for embeddings while recording an anchor or the raw source spans that contributed to each chunk. Semantic and hybrid results then return `source_revision`, `page_start_byte`, `source_start_byte`, and `source_end_byte`, plus an exact `section_id` where available. Exact results use `match_start_byte` and `match_end_byte`. The target for `get_note(start_byte=…, expected_revision=…)` is the exact match start or contributing source start. The first page must overlap the cited span even on a 400 KB single line. The optional `page_start_byte` remains a line start for context. Follow continuations for the rest of a long span. Emit an indexed locator only when the row hash matches the strictly decoded live note. For all locators require an enabled reader, an exact canonical path and a targeted page that fits both configured limits. Otherwise omit the locator and offer only usable advice. Existing index rows decoded with replacement characters may still produce snippets, but no locator.

The current chunker strips HTML and inserts overlap. Its existing `chunk_index` cannot be treated as an exact source locator. Until the migration lands, semantic and hybrid search keep their current result shape without an indexed locator. A client can use live `find_in_note` on the returned path to locate a distinctive phrase or exact terms, then open a nearby page. A normalized snippet may not occur verbatim in the raw note; the client may need another query. Do not guess an offset by matching snippet text. Locator fields are optional at every search boundary because an active or fallback LanceDB generation can have the old schema while a rebuild runs or fails.

**Before exposing ranked results (LN-26).** Apply this guard to current search and fallback before enabling search during a rebuild. The index can outlive its vault mount and discovery rules. Retain the row's raw `content_hash` through semantic and hybrid selection. Require an exact path in the current vault walk, following the existing `_safe_index_candidates` policy. Read each candidate note at most once per request under the current path and source limits. Verify the hash against those bytes before returning any title, path, snippet, tag, score, locator or displayed result count. Do not fall back by basename. Omit unverifiable, changed, missing, excluded and unreadable rows. Bound any partial-result warning without disclosing rejected metadata. This also covers rows carried forward from a failed read. Test current, previous and degraded generations before, during and after a failed rebuild.

**Before reusing vectors (LN-27).** Store the provider, model, dimensions and embedding settings that affect vector compatibility for each generation. Compare them before ranking, incremental reuse or carrying rows into a replacement. A dimension match alone is insufficient. Do not attach the current provider identity to an unverified old generation. When identity is absent or differs, require a fresh build before using those vectors. Keep live navigation and exact search available. Preserve the existing explicit dimension-migration guard.

Distinguish a readable legacy schema from the current writable schema. During locator migration keep a compatible, verifiable active generation readable while the candidate builds and after failure, even without a previous generation. Apply LN-26 and LN-27 to every fallback. Withhold ranked results if compatibility cannot be established. A legacy generation without locator columns can still return verified snippets.

## Read API changes

All new results have an internally validated JSON envelope and one text-only MCP content item. They do not advertise an MCP output schema. The error envelope uses `code`, `message`, and `resolved_path` when safe to include. Test the actual `call_tool` and `read_resource` results after FastMCP conversion.

| Tool or resource | Input | Result |
|---|---|---|
| `get_note(path, cursor=None, max_bytes=None, start_byte=None, expected_revision=None)` | Existing path plus optional page arguments | Fitting legacy prose or a raw `note_page`. |
| `get_daily_note(date=None, cursor=None, max_bytes=None)` | Existing date plus optional continuation and budget | Fitting daily prose or a raw page with resolved date and path. |
| `find_in_note(path, query, context_lines=3, case_sensitive=False, cursor=None, max_bytes=None)` | Existing literal lookup arguments | Pages of matches in source order. |
| `obsidian://note/{path}` and `obsidian://daily` | Existing URI | Fitting resource text or a first raw page with a tool continuation. |
| `search(query, mode="hybrid", ...)` | Existing input and default | Bounded prose in every mode, with omission advice. |
| `get_note_outline(path, cursor=None)` | Note path and optional cursor | Ordered, paged section descriptors and `next_cursor`. |
| `get_note_section(path, section_id, expected_revision=None, include_descendants=False, cursor=None, max_bytes=None)` | Path, section ID, optional revision, subtree choice, cursor, and smaller page budget | Exact Markdown page from the section's `own_range` or hierarchical span, line range, revision, and `next_cursor`. |

Outline display labels may be clipped at UTF-8 boundaries. Mark a clipped heading or breadcrumb with `clipped=true`. Omit optional display text when necessary. Preserve the complete ID, level and ranges. Never use a clipped label as an edit selector. Test a 100,000-character heading with a child and a later sibling. Page through all IDs and open each section on the same revision.

Example outline item

```json
{
  "section_id": "s-0007",
  "heading": "Decisions",
  "level": 2,
  "breadcrumb": "Project > Decisions",
  "own_range": {"start_byte": 8841, "end_byte": 12205},
  "hierarchy_end_byte": 17144,
  "start_line": 138,
  "end_line": 181
}
```

Example first raw page with illustrative revision and cursor values

```json
{
  "kind": "note_page",
  "resolved_path": "Research/Long note.md",
  "revision": "sha256:...",
  "source_bytes": 409600,
  "range": {"start_byte": 0, "end_byte": 11},
  "content": "# Research\n",
  "continued_line_start": false,
  "continued_line_end": false,
  "next_cursor": "...",
  "read_tools": ["get_note", "find_in_note"]
}
```

On mixed-format reads mark generated pages and JSON errors in MCP result `_meta` using `some-vault-some-mcp/format` with the envelope kind. Leave fitting legacy text unmarked. A note may itself contain valid page JSON. Never infer continuation from that text alone. Use `ToolResult.meta` for tools. Put the resource marker on the single `ResourceContent.meta` item. The ordinary FastMCP `Client.read_resource` returns only `contents` and drops outer result metadata. Count the item marker in the encoded size. Test the same page-shaped text as both generated and literal content through `read_resource` and `read_resource_mcp`. Clients that discard metadata can request a raw page explicitly to avoid guessing.

To walk the entire file, start with an explicit `max_bytes` or use the automatic first page. Pass `next_cursor` as `cursor` to the same tool. The cursor supplies the budget when omitted. Reject changing it, mixing a cursor with positioning arguments or replaying a different tool's cursor. On `get_note`, a first `start_byte`, including zero, requires `expected_revision` and a UTF-8 boundary in [0, source_bytes]. An explicit revision alone on `get_note` also requests a raw page. At EOF return an empty terminal range. The first section call requires its outline revision. Bind section ordinal and subtree choice to continuation.

Bound resource errors before template dispatch as well as in the handler. The locked `obsidian://note/{path}` template expects a single encoded segment. Document `folder%2Fnote.md` for a nested path. Test that form and a raw slash with an oversized filename. Even an unmatched note URI must return a compact protocol error without reflecting the path.

For resources, preflight the serialized `ReadResourceResult` with the actual encoded URI and empty content. The URI alone can exceed a small budget. If the wrapper or a required error cannot fit, return a fixed protocol error without reflecting the URI or exception text. Measure the UTF-8 JSON of the MCP result or protocol `error` object, excluding the JSON-RPC transport frame and caller-supplied ID. Test the actual client at 512 bytes with a percent-encoded filename of 60 `中` characters plus `.md`. Verify the converted error path as well as success before release.

Resource URIs have no cursor parameter. Give resource callers the effective enabled read tool, resolved path or date and a cursor for that tool. Measure the first page as a resource and subsequent pages as tool results. A daily resource can fall back to `get_note` with the canonical path and a matching cursor. If no enabled read tool can continue an oversized resource, return `NAVIGATION_DISABLED`. Resource-only clients need tool access to finish. Derive `read_tools` and hints from effective names after overrides. Omit disabled tools and optional hints that do not fit.

Register `find_in_note` once as a read-only tool independently of the editing flag in the bounded-read release. Preserve its arguments, overrides and cursor contract. Keep `edit_note` and `patch_note` opt-in. Announce the new default lookup surface and document how to disable it independently. Check renamed and disabled tools before constructing hints. Keep duplicate-name rejection.

Share the effective-name argument registry and bounded result handling in `editing_tools.py`. Retain tool-specific input rules. Keep explicit null invalid for lookup, write arguments and new paging selectors. Preserve existing nullable `date`, `tags` and `folder` arguments. Apply no new validation policy to unrelated tools.

**Strict-mode release gate.** FastMCP 3.4.7 can return an SDK schema error before call middleware. Bound validation failures at the SDK request boundary for the affected readers, including renamed ones. Keep global strict validation enabled when configured. Preserve the incompatible-editing startup guard. Require actual client tests with strict validation on and off. A wrong-typed 15,000-character input must yield a compact error without echoing the value. Direct `server.call_tool` tests bypass this check. Block the bounded-read release if the supported SDK cannot enforce it.

Use `find_in_note` for a known phrase and follow its match cursor for more hits. To read sequentially from a hit, call `get_note` with `resolved_path`, `expected_revision=revision` and `start_byte=match_range.start_byte`. This works without headings or an index.

Share response measurement across tools. Choose continuation according to the data.

- For `list_notes`, a later cursor can bind sorted canonical paths, filters and a fingerprint of the listing. Reject a changed listing. Preserve the current content display policy.
- Ranked search can change between calls. Bound prose and validate `top_k`. Disclose truncation and suggest narrowing the query or folder. Defer pagination until ranking and index generation can be held stable.
- Exact search currently caps matching lines per file at 20 and files at `top_k`. Detect omissions at both caps and the byte limit. Report `Truncated: true`, give per-note lookup advice for omitted hits and suggest narrowing for omitted files. Compute live match offsets before trimming display text. Clip around the hit. Do not promise complete global traversal.

For exact search, keep the existing line and case rules. Global search uses `lower()` while live lookup uses `casefold()` and may return extra matches. Preserve raw offsets while mapping displayed matches back to complete original characters. Never index raw bytes with a normalized character position. Omit a locator if the span is empty, ambiguous or unavailable. Test `  Straße\r\nİHIT\r\n`. The hit starts at byte 13, although the normalized lower-case text puts it at character 11. Look up `strasse` separately to verify the matching distinction.

### Wire envelopes

Publish the JSON contracts in tool descriptions and the README. Validate them internally. Within a generated envelope, `kind` identifies the result. Every success response includes `resolved_path` and `revision`. `next_cursor` is `null` only when that result stream is complete. Ranges are half-open raw-byte ranges; `content` is the exact UTF-8 decoding of that range. A response with `truncated=true` never claims its list is complete.

| `kind` | Required fields beyond common fields | Terminal rule |
|---|---|---|
| `note_outline` | `sections`, `next_cursor` | `next_cursor=null` after the final section. |
| `note_section` | `section_id`, `range`, `content`, `continued_line_start`, `continued_line_end`, `next_cursor` | `next_cursor=null` at the section or subtree end. |
| `note_page` | `source_bytes`, `read_tools`, `range`, `content`, `continued_line_start`, `continued_line_end`, `next_cursor` | `next_cursor=null` at end of raw file. |
| `note_matches` | `query`, `matches`, `next_cursor`, `truncated` | `next_cursor=null` after the last match; `truncated=true` only when the scan was deliberately capped. |
| `error` | `code`, `message` | No cursor. Include `resolved_path` and `revision` only when known and safe. |

Each outline section has the fields shown above. Each match retains `snippet`, `snippet_start_byte`, `clipped`, `editable`, `page_start_byte`, `match_range` and `line`. Section hints are optional. `range` and `match_range` contain integer `start_byte` and `end_byte`. Empty notes return an empty content range and terminal cursor. Search retains its existing prose envelope for compatibility; it adds `Truncated: true` when needed. Exact-match locator lines contain path, revision, page start, and match range. Semantic and hybrid locator lines contain path, revision, page start, and contributing source range. The prose formatter escapes or bounds displayed metadata and stays within the converted-result ceiling.

`list_notes(include_content=True)` currently does not print content in the server response. Keep that behavior for this feature. Audit and document that parameter separately rather than adding another unbounded content path.

## Physical split API

The split flow is explicit: plan, apply, inspect or undo, then finalize. It does not depend on an LLM reading the entire source.

| Tool | Input | Result |
|---|---|---|
| `plan_note_split(path, destination_folder=None, max_bytes=None, cursor=None)` | Source path, optional destination and proposed child size | Bounded plan summary, paged child manifest, reference findings, `plan_id`, and source revision. No writes. Every cursor binds the manifest version and `plan_id`. |
| `apply_note_split(path, plan_id, expected_revision, destination_folder=None, max_bytes=None)` | Same deterministic settings and reviewed identifiers | Bounded receipt with `split_id` and status. Page through paths and recovery details via status. |
| `get_note_split_status(split_id=None, cursor=None)` | Optional ID and continuation | List outstanding journals without an ID. With an ID, page through state, paths, backup location and recovery advice. |
| `undo_note_split(split_id)` | Split ID | Restore original only when current hub and children match recorded hashes. |
| `finalize_note_split(split_id)` | Split ID | Remove retained private artifacts after a committed or undone split. Preserve live edits and any divergent private copies. |

`split_id` is a generated 32-character lowercase hexadecimal identifier. Undo, finalize and single-journal status require an exact full match. Only omission lists journals. Bind discovery cursors to a sorted snapshot of IDs and states, and detail cursors to ID, manifest and journal progress. Reject stale or mixed cursors. Discovery works after a lost receipt, even with apply disabled or recovery blocked. Their internal journal reader verifies containment beneath the transaction root. It never joins an arbitrary caller string to a filesystem path.

`max_bytes` is a *target* for each child, not a license to cut unsafe syntax. The plan reports any child above target. Independently, check each fully serialized child and hub against `max_source_bytes` at planning and apply, including generated metadata, links and headings. Block apply if any output exceeds it. Never cut a protected block to comply. A proposed default target is 32 KiB; the owner can revise it after tests on real notes.

### Split policy

The splitter prefers top-level ATX headings outside fences. It may group adjacent sections to approach the target size. For an oversized section, it tries lower-level headings, then safe block boundaries. The first supported block grammar is ATX headings, plain paragraphs, blank lines, fenced code, and complete CommonMark list or blockquote blocks. The inline grammar accepts plain text, emphasis, strong text, inline code, ordinary links, images, and wikilinks parsed by a dedicated Obsidian scanner. Use a pinned Markdown parser for block boundaries and a byte-level detector for extension markers. Do not split a fence, list, or blockquote. Detect tables, setext headings, HTML blocks, callouts, reference-style links, footnotes, block IDs, comments, math markers, Dataview directives, and other known extension markers; report `UNSUPPORTED_MARKDOWN` with source line and block apply. Add fixtures for each marker. An arbitrary plugin can invent syntax indistinguishable from prose; its semantics cannot be proven by this scanner. The initial apply feature is supported only for vaults that declare `VAULT_NOTE_SPLIT_GRAMMAR=basic-v1`, an operator assertion that the vault uses the documented grammar. The server cannot verify that assertion for arbitrary plugins. A single oversized indivisible block remains one child, and the plan reports its size. The owner may require a hard child size limit, in which case apply blocks. Every partition is an exact raw byte slice.

The source becomes a compact hub at the same path. It retains the original frontmatter and lists the child notes in order. The hub is written only after all children are durable. A backup retains the exact original raw bytes. Generated child frontmatter may copy only explicitly approved classification fields such as tags, projects, status, and area. It must not copy IDs, aliases, timestamps, or arbitrary custom fields. The plan shows every copied field. The original body can be reconstructed from the ordered raw slices; generated frontmatter and hub text are excluded from that comparison.

Each child also gets generated navigation metadata: original path, part number, and source revision. If a child starts below a parent heading, add a short generated heading breadcrumb before its raw slice. The manifest records the generated prefix length. Lossless reconstruction concatenates only the recorded raw slices. The hub lists children in source order and links to each one.

Before returning an applicable plan, check each serialized prefix with the existing raw frontmatter boundary and bounded metadata parser. Verify the body start and expected fields. Reject dropped data, malformed YAML, ambiguous boundaries and parser-limit violations even when the whole file fits. Repeat on recomputation. Test a source with 496 tag entries plus three generated fields and fixtures crossing the byte limit.

Child names derive from the source stem, section ordinal, and a sanitized heading. They reside beside the source by default. The planner checks case-folded and normalized path collisions, blocked suffixes, excluded directories, symlink boundaries, and existing paths. Split apply rejects a source, destination leaf, or path component that is a symlink, junction, or reparse point, even when it resolves inside the vault. Apply repeats each check with no-follow operations and captures leaf identity before handoff. It creates children exclusively; no destination is overwritten. Read-only navigation retains the existing in-vault symlink behavior.

### Reference safety

The planner scans all vault-contained Markdown and Canvas files for references affected by the split. It includes hidden and configured-excluded folders that the normal index walk omits. It excludes only `.git`, `.trash`, and the internal transaction directory. If a directory or candidate file cannot be scanned, apply blocks with `SCAN_INCOMPLETE`. It records the source path, line or Canvas node, reference type, target, and planned outcome. The Markdown scan includes wikilinks, embeds, heading anchors, block anchors, Markdown links, relative attachment paths, and frontmatter aliases or IDs that change scope. The Canvas scan parses file nodes and their `subpath` values. Scan every text node with the same supported Markdown reference grammar, including ordinary links, wikilinks, anchors and embeds. Resolve relative paths from the Canvas file. Apply the same rules to planning, apply checks, rollback and undo. It uses a split-specific resolver that returns every candidate and the resolution reason; the existing resolver's single winner is insufficient to prove uniqueness.

Scanning permission does not grant disclosure permission. Keep protected referrers such as `.obsidian` internal to the scan and journal. They can still block apply or undo. In every plan page, status, receipt and error, report only a generic blocked or incomplete scan for protected entries. Do not expose their paths, aliases, targets, snippets or parser messages. Test a protected referrer containing a unique marker and inspect every returned field.

The initial apply policy is conservative:

- Plain inbound links to the source remain pointed at the hub. The plan labels this behavior.
- Inbound heading or block links and embeds into the source block apply. A hub link is not equivalent to embedded content.
- Canvas file nodes that target the source block apply in the first version; they otherwise display the hub rather than the original content. File-node subpaths also block apply. For text nodes follow the corresponding Markdown rule, including blocking inbound anchors and embeds.
- Source-local heading or block links that cross a child boundary block apply unless the planner can rewrite and verify their target.
- Relative Markdown links and attachment paths in moved text must retain their resolved target. If the planner cannot prove this, apply stops.
- Bare wikilinks in moved text must resolve to the same target from the child path. Otherwise apply stops.
- Duplicate basenames, aliases, or equal-proximity candidates block apply unless the target is unique before and after the split.
- Reference-style links, footnotes, other cross-block definitions, and unsupported Markdown tokens block apply in the first version.
- Generated child headings must not create a duplicate anchor within a child.

This policy favors an honest `UNSAFE_REFERENCE` result over a plausible but wrong rewrite. A later release may add reviewed link rewrites with a separate multi-file transaction design.

### Plan identity and stale data

The canonical manifest binds the exact source path and revision, split settings, destination paths, child byte ranges and the complete reference scan digest. Include the hashes of the final serialized hub and every child, including generated prefixes. Changing only the hub rendering must invalidate the reviewed plan before publication. `plan_id` is the SHA-256 digest of that manifest. Every plan page includes the manifest format version and `plan_id`. A page cursor binds both values. The server recomputes the manifest on every page request and returns `STALE_PLAN` if it changes. Apply also recomputes the plan and requires an exact `plan_id` match. This detects a changed source, destination, or reference set. The plan summary is paged so a note with many sections cannot create a huge response.

At planning and apply, check the file count, per-file and aggregate byte limits for every required scan. Include the initial vault, all generated outputs and the largest intermediate view. The original and all published children can coexist before handoff or during recovery. Refuse apply before writes if a required view exceeds a limit.

Test a one-file budget and a vault with a 400 KB source, 401 KB of children and a 1 KB hub. A 500 KB aggregate budget fits both endpoints but fails the 801 KB intermediate scan. At the exact maximum, exercise immediate undo and a crash after restoration. Two restarts must finish cleanly without raising the limits.

Before recording `UNDOING` or moving any file, recheck the peak scan size under the gate using the live vault and current limits. If a required view no longer fits, report `SCAN_INCOMPLETE` and leave `HUB_COMMITTED` untouched. At the exact peak, test both a one-byte increase in an unrelated note and a one-byte reduction in the configured aggregate limit. Guarded finalize must remain available.

Stream the reference scan and enforce configurable work budgets. Proposed defaults are `VAULT_SPLIT_SCAN_MAX_FILE_BYTES=16777216`, `VAULT_SPLIT_SCAN_MAX_TOTAL_BYTES=536870912`, and `VAULT_SPLIT_SCAN_MAX_FILES=50000`. Add matching integer fields to `VaultMcpConfig`. Proposed inclusive ranges are 1–67108864 bytes per file, 1–4294967296 aggregate bytes, and 1–1000000 files; the per-file value cannot exceed the aggregate value. Reject invalid configuration at startup. Count raw bytes read from every candidate Markdown or Canvas file, including files with no relevant links, and count every visited candidate file. A budget is not permission to skip files. An unreadable or malformed Canvas, unreadable Markdown, exceeded budget, or interrupted scan yields `SCAN_INCOMPLETE`, and apply remains blocked. The plan reports the incomplete area without exposing file content. The owner must accept or revise these proposed limits before release.

For the split release, use one async mutation gate at the outer vault-write boundary. Take it before path locks. Cover note and canvas writes, targeted edits, daily creation, the complete move including rewrites, split apply, undo, finalize and recovery. Nested calls such as daily creation calling `create_note` must not reacquire it. Keep synchronous filesystem operations inside the protected call. Reads and previews need no mutation gate.

Hold the gate from the last plan check through durable commit or rollback. Use the existing sorted path locks for source and children. This serializes participating MCP writers in one server. External editors can still create references after a scan. Require the documented quiescent vault for transactions.

For checks after publication, reconstruct the pre-apply view. Exclude only published children proven by staged inode identity and manifest hash. Treat only those destinations as originally vacant. During handoff use the identity- and revision-verified moved original at its logical source path. Exclude only the protected transaction store from project scans. Recheck the actual generated files, destination occupancy and reference resolution against the planned post-split view separately. Any other change invalidates the comparison. Use these rules in recovery and after partial publication.

### Transaction and recovery

Use a hidden owner-only transaction directory under the vault root. The index walker ignores hidden directories. Add its name to the MCP path exclusions so clients cannot edit a live journal through ordinary note tools. Keep journal files outside `.obsidian`, `.git`, and `.trash`. Each journal contains the original source bytes, manifest, expected hashes, and state. Write and sync it before creating children. Journal files and backup copies must be no more accessible than the source note, even before publication. Add a durable write helper that syncs file data and parent directories on supported filesystems. The current single-file `atomic_write` helper does not by itself provide this transaction guarantee.

Stage the hub and each child in the transaction directory. Apply the source metadata policy before publication. Publish each with a no-replace hard link. Keep its private link until final cleanup, including through undo and restart. An inode number can be reused after unlink. A recorded number and matching bytes alone cannot prove ownership. Reject apply with `UNSUPPORTED_FILESYSTEM` if the filesystem cannot provide these guarantees.

ED-19 rejects targeted edits and previews while the public hub or child shares its staged inode. A legacy append or atomic replacement can detach either one. Check the current file's link count and identity on each request. Explain the restriction, loss of undo after detachment and effect of finalize in status. Keep journal logic out of the editors.

Before undo, require each public file to share its retained staged inode and match the committed hash. To remove a hub or child, first move its public entry exclusively into a reserved private slot. Verify the moved entry against the staged link and the recorded hash before proceeding. Restore a substituted file exclusively when possible. Otherwise preserve it in the journal and enter `NEEDS_ATTENTION`. Never unlink a public path after a check.

Before private cleanup, verify each formerly public artifact against the recorded identity and hash. Only remove a changed staged link if the live public path still names that same inode. Otherwise preserve divergent bytes and enter `NEEDS_ATTENTION`. Repeat checks before deletion and on restart. These checks cover quarantined entries, including the moved-aside hub. Keep the stricter original and backup checks below.

Apply needs stronger path confinement than a path resolved before a write. Use directory-handle operations with no-follow semantics for every directory component, plus an in-root operation for each creation or move. Verify directory and leaf identities before commit. A platform without an implementation that can prove vault containment during adversarial symlink or directory swaps must reject apply with `UNSUPPORTED_FILESYSTEM`. Read-only navigation remains portable. The implementation must include adversarial swap tests; ordinary `resolve_vault_path` checks alone do not satisfy this requirement. At planning and apply time, verify that the source, journal, and every destination share one filesystem device. Nested mounts or unsupported hard-link behavior reject only that split operation.

Record source mode, ownership, ACL, and relevant extended attributes in the journal. Apply the accepted metadata policy to every journal copy, staged child, and staged hub before any public link appears. The transaction directory itself is owner-only. At minimum, no copy may have broader read permissions than the source; fail closed when required ACL or attribute preservation is unavailable. Verify permissions after publication. Undo restores the moved original inode and its metadata. Test that split and undo do not widen access.

Require a quiescent vault during split operations, including writers with open handles. Renaming the original does not revoke an open descriptor. Before commit, recovery, restoration, undo or disposal, verify the identity and revision of each retained original and the independent backup against the journal. Preserve unexpected bytes and all remaining evidence in `NEEDS_ATTENTION`. Recheck immediately before each destructive step. These checks cannot exclude an external write after the last check.

Apply follows this order:

1. Recompute and validate the plan. Durably record `PREPARING` and the manifest, then write and verify an independent copy of the original. Publish nothing before both are durable.
2. Stage every child and the hub. Verify all staged hashes against the reviewed manifest before publishing any child. Reject a mismatch with `STALE_PLAN`. Sync identities and publication intent before each exclusive publication. Record each completed child link.
3. Verify the source still matches `expected_revision`, the reference scan still matches `plan_id`, and all children match the manifest.
4. Recheck the staged hub against its manifest hash. Move the source to a reserved journal path with a no-replace operation. Verify the moved file against `expected_revision`. On mismatch preserve all copies and enter `NEEDS_ATTENTION`.
5. Publish the staged hub exclusively at the source path. Retain the private link through final cleanup. If another writer created a source file, preserve it and enter `NEEDS_ATTENTION`. Record the hub identity and hash.
6. Return the split receipt. Keep both original copies for undo until finalize.

Before step 4, the original note remains intact. A crash may leave extra children. Recovery quarantines public children, then removes only entries proven owned by the transaction. During the no-replace source handoff, the source path can be briefly absent. Recovery restores the moved original only when that path is vacant. If the hub is already public after a crash, verify its identity against the staged witness and validate all children before recording commit. Never retry publication over an occupied path. If any file differs, recovery reports `NEEDS_ATTENTION` and does not overwrite or delete it. Undo uses the same guarded quarantine. Finalize deletes only retained private artifacts from a committed or undone split when no recovery is pending.

Before removing children, reuse the planner's reference scan under the gate. Compare the current vault with the proposed restored view, including the original at its logical path. Ignore outgoing references from files that will disappear. Preserve references from surviving files and check restored links. Reject new broken, redirected or ambiguous links, including aliases and Canvas nodes. An unrelated edit alone does not block undo. If the scan is incomplete or unsafe before undo, remain in `HUB_COMMITTED` and allow guarded finalize. During interrupted cleanup or rollback, preserve affected files and enter `NEEDS_ATTENTION` on uncertainty.

If a normal apply call fails after child publication but before hub publication, it performs the same guarded rollback before returning. A complete rollback returns a bounded rejection with the reason. An incomplete rollback returns `split_id`, journal state, and the required recovery action; it never presents an incomplete split as a plain stale-plan error.

Record `ROLLING_BACK` before the first rollback step. Resume this direction after a crash. Verify or restore the original exclusively, then quarantine and remove only verified children. Journal each step. Once public restoration is verified, reuse `FINALIZING` with a recorded rollback origin to clean up the remaining owned private files. No user finalize call is required. Remove the journal last. A completed rollback leaves no active split. If restoration or ownership cannot be proven, preserve the evidence in `NEEDS_ATTENTION`.

Undo first verifies both retained originals. Divergence requires `NEEDS_ATTENTION`. Before starting undo, compare the live hub and children with their committed identities and hashes. If only live files changed, refuse undo without touching them and remain in `HUB_COMMITTED`. Guarded finalize remains available. A guarded undo moves the hub aside, restores the original exclusively, then removes owned children. It records `UNDOING` and each completed step in the journal. A crash during undo can leave the source path briefly absent; recovery uses the journal to finish only identity-verified steps. If a child changes during cleanup, preserve it and return `NEEDS_ATTENTION` with the original source restored.

On startup, inspect the transaction root before enabling split mutations. Include entries created before the first complete journal write. If state, ownership or required data is missing or unreadable, preserve all artifacts and report `NEEDS_ATTENTION` through status, including on read-only mounts. List a valid directory ID even without a readable manifest. For an invalid name show a generic discovery warning without echoing it or treating it as an ID. Block further apply until resolved. Never infer a successful transaction from an empty or partial journal.

For a verified `PREPARING` journal with no publication intent, leave the live source untouched. Reclaim only proven private artifacts. If a partial backup cannot be verified, retain it for inspection. Test crashes after directory creation, during initial journal and backup writes and after each sync. Verify the same safe result after a second restart.

Recovery must be idempotent. Record intent before publication. Staged identity proves ownership after a crash. Status responses include a bounded list of paths and a cursor when the list is long.

| Current state | Allowed next action | Guarded outcome |
|---|---|---|
| `PREPARING` or `CHILDREN_READY` | Recover | Check durable intents and actual entries. Resume a verified handoff or enter guarded rollback. Preserve uncertain files. |
| `SOURCE_MOVED` | Recover | Reconcile pending hub publication first. If still vacant, verify both originals and reconstruct the scan. Commit only on a match. Otherwise enter guarded rollback or `NEEDS_ATTENTION`. |
| `ROLLING_BACK` | Recover | Resume recorded restoration and guarded cleanup. Enter `FINALIZING` after public restoration. |
| `HUB_COMMITTED` | Undo or finalize | Undo requires unchanged live hub and children and a safe reference scan. Both operations verify retained originals. Finalize checks private ownership before removal. |
| `UNDOING` | Recover | Recheck the reference scan for surviving files before resuming identity-checked cleanup. Stop on uncertainty. |
| `UNDONE` | Finalize | Remove the moved-aside hub, staged child links, duplicate original copy, and journal after ownership and remaining backup checks. The restored public original is no longer a private artifact. |
| `FINALIZING` | Recover | Resume the recorded private-artifact deletions; never delete live hub or child files. |
| `NEEDS_ATTENTION` | Inspect | Do not remove or replace files automatically. |
| `FINALIZED` | None | No backup or undo remains. |

Private cleanup records `FINALIZING` and its origin before the first private artifact deletion in that phase and records intent and completion for each private artifact. On restart verify all remaining originals before resuming. Accept absence only for recorded deletion or restoration steps. Delete the independent backup last. Never remove a divergent private original. Ordinary live edits permit finalize when no private changes would be lost; undo retains its stricter unchanged-file precondition. Status remains available until the final journal removal; a missing journal after a confirmed finalization is reported as finalized only through the returned receipt, not inferred from an arbitrary ID.

Multi-file visibility is not atomic to external Obsidian processes. The commit order ensures the old source remains available until all children exist. The source handoff has a short absence window, so external readers can observe a missing note. The status tool makes an interrupted or incomplete transaction visible.

## Implementation details

### Work package 1: bounded source reader

1. **Protect the editing contract.** Complete ED-24–28 in the [editing plan](note-editing-plan.md#corrections-before-sharing-the-edit-code). Keep `tools/edit.py::_apply` as the only targeted publisher. Retain the patch grammar and per-file locks. ED-27 corrects publication bookkeeping independently of pagination.
2. **Share the MCP boundary.** Implement and test the LN-06 startup path in `cli.py`. Configure `NoteLimits` once in `server.py`. Move lookup registration out of the opt-in block. Reuse the argument checks and text conversion in `editing_tools.py` with the compatibility rules above. Replace the fixed count in `tests/integration/test_overrides.py` with assertions on effective names. Update `test_editing_protocol.py` for independent lookup and gated writers. Pass the strict-mode release gate.
3. **Deliver one complete path.** Extend `get_note` using `tools/read.py`, `core/note_source.py` and `core/note_navigation.py`. Test lookup → targeted page → preview → apply → stale page and lookup cursors. Use the same resolved path and revision throughout. Test default prose, explicit raw reads, byte reconstruction and a hit near the end of one 400 KB line.
4. **Reuse the page formatter.** Add daily resolution in `tools/daily.py` and both resource adapters in `server.py`. Compare all four fitting legacy outputs with baseline fixtures. Test BOM, CRLF, lone CR, empty notes, YAML blank lines, JSON-looking Markdown, alternate daily formats, large URIs and disabled readers. Check the actual converted results under stdio and SSE with the index unavailable.
5. **Bound search separately.** Implement LN-26 and LN-27 before the locator migration. In `tools/search.py` and `server.py` cap display, report omissions and retain hybrid defaults. Keep the read work independent of schema migration, heading APIs and split operations. Update README examples and test a package installation and Docker before release.

For raw pages, choose a bounded byte slice and fit the encoded result without serializing every growing prefix. Implement the [lookup work checks](note-editing-plan.md#corrections-before-sharing-the-edit-code) before tuning serialization. For dense short hits, count the escaped item and cursor changes incrementally in `find_in_note`. Compare against complete converted results for escaped text, varying offsets and Unicode. Retain the final full check. Do not build a common pagination engine for these two streams.

**Acceptance** LN-01–04, LN-06, LN-13–14 and LN-18–20 and LN-26–27 pass at the protocol boundary. Reassembled raw pages match the original bytes. Every valid continuation advances on the same revision. Both writers remain absent by default. No advice names a disabled tool. A renamed tool still validates arguments and enforces its limit.

**Later heading work** Implement LN-05 separately using the existing scanner. Require cross-tool ID and scope tests before sharing it with indexing.

### Work package 2: exact search locators

**Files:** `cli.py`, `core/chunker.py`, `core/indexer.py`, `tools/search.py`, `models.py`, `server.py`, schema migration tests, and search tests.

1. Track each index chunk's raw anchor or contributing spans while keeping normalized embedding text. Use the navigation heading scanner.
2. Add source span fields to the LanceDB schema and advance its schema version.
3. Add separate legacy-readable and current-writable schema predicates. Keep a verified compatible old generation readable during and after a failed rebuild, even without a previous generation.
4. Keep rebuild progress separate from search availability. In `cli.py` and `server.py` let semantic and hybrid queries use a verified readable generation that meets LN-26 and LN-27 during a rebuild. Keep concurrent reindex blocked. Keep indexed queries unavailable when there is no compatible generation.
5. Treat locator columns as optional in every search query and formatter. Return locators only when the row's source hash matches a strictly decoded live note.
6. Validate that each locator opens a bounded page that overlaps its cited span. Follow page cursors to cover longer spans.
7. Retain the bounded search display and omission advice from work package 1.

**Acceptance:** Locators survive HTML, fenced code, duplicate snippets, overlap, and incremental reindex. Pause a candidate rebuild with a readable old active table and no previous generation. Call semantic and hybrid search through MCP while paused and again after an injected failure. Both return verified results without unsupported locators. Reuse the same database with different bytes at the same path, then exclude a folder. Neither search mode may expose stale rows. With missing model identity or a different model of the same width, withhold ranked search until rebuilt. Previous-generation fallback still returns search results without locators. No emitted locator points to an invalid UTF-8 source. All search modes stay within the converted response limit, including one very long exact-match line.

### Work package 3: split planning

**Files:** `core/note_split.py`, `core/wikilinks.py` or a dedicated reference scanner, `tools/split.py`, `config.py`, `server.py`, `pyproject.toml`, `uv.lock`, `README.md`, and focused tests.

1. Partition the raw body into contiguous, ordered byte ranges at approved heading boundaries.
2. Generate deterministic child paths and a hub preview. Use heading boundaries first, then safe Markdown block boundaries.
3. Validate source decoding, frontmatter, target size, paths, collisions, and blocked suffix policy. Reject malformed frontmatter rather than dropping it from generated files.
4. Add `markdown-it-py==4.2.0` as a direct dependency, subject to source-map fixture checks, and update the lockfile. Use block and inline syntax allowlists and extension-marker checks. Scan every vault-contained Markdown and Canvas referrer, including hidden and configured-excluded folders. Treat malformed or unreadable files and scan-budget exhaustion as blocking. Validate all scan budget configuration values.
5. Classify affected references as preserved or blocking with a split-specific all-candidates resolver.
6. Produce a canonical manifest and paged plan response with `plan_id`. Bind every page cursor to the manifest version and ID.

**Acceptance:** The planner makes no writes. Concatenated child body slices exactly equal the original body slice. Repeated plans on an unchanged vault have the same ID. Changed Markdown or Canvas references invalidate a plan page. Test `[[Long#Topic]]` and a Markdown link to `Long.md#Topic` inside Canvas text before apply, then links to a child before undo. Verify both operations refuse unsafe removals. Change just the hub bytes and require `STALE_PLAN`. Hidden referrers, Canvas file nodes, ambiguous aliases, unsupported Markdown, reference definitions, and incomplete scans block apply. Config tests cover each scan budget and invalid values.

### Work package 4: split apply and recovery

**Files:** `tools/split.py`, `core/note_split.py`, `core/atomic_write.py` or a new durable transaction helper, a new mutation-gate module, `tools/write.py`, `tools/edit.py`, `tools/canvas.py`, `tools/daily.py`, `server.py`, and fault-injection tests.

1. Implement journal creation, staged child identity, exclusive publication, source handoff, exclusive hub creation, and guarded cleanup.
2. Add status, undo, and finalize tools. Mark apply, undo, and finalize as destructive in MCP annotations.
3. Add a default-false `VAULT_ENABLE_NOTE_SPLIT_APPLY` flag and an unset-by-default `VAULT_NOTE_SPLIT_GRAMMAR` setting. Register apply only when the flag is true and the grammar value is `basic-v1`. Keep status, guarded undo, guarded finalize, and startup recovery available for existing journals after either setting changes.
4. Integrate startup recovery before accepting split operations. Report `RECOVERY_BLOCKED_READ_ONLY` if an incomplete journal needs writes on a read-only vault.
5. Add the vault-wide mutation gate to every existing vault write entry point. Test each write class against a held split gate.
6. Test process failure after every durable step, same-content destination races, replacement between child check and quarantine, symlink and directory swaps, permissions for all private and published copies, ordinary edits before finalize, and external source edits at commit.
7. Test scans after each published child and handoff, including linked children and unrelated changes. Crash before the receipt and discover the journal. Write through retained handles before undo and finalize. Check both attached and detached children. Append through a legacy tool, look up and preview on the detached child, refuse undo, then finalize without losing the edit.
8. Test undo after a new child link, a Canvas reference, an incomplete scan and an unrelated edit. Interrupt rollback at each durable step. Verify a second restart is idle and permits a fresh apply.
9. Replace the hub with identical bytes on a new inode. Refuse undo even if a recorded inode number is reused. Check ED-19 on both hub and child before and after finalize. Simulate late writes to each detached private inode and confirm cleanup preserves unexpected bytes across restart.
10. Document backup location and manual recovery for `NEEDS_ATTENTION`.

**Acceptance:** No existing source or destination is overwritten by a split race. Recovery never deletes an unowned file, even with matching bytes. Unsupported filesystem confinement rejects apply. Every private and published copy is no more readable than the source. A completed split retains the exact original. Guarded undo requires verified ownership, unchanged outputs and a safe reference scan. Tool registration and destructive hints match the feature flag.

### Integration and rollout

Keep the editing release independent of pagination. Keep the original search behavior during the locator migration. Release split planning before split apply so users can exercise previews on real notes. Apply remains absent from default tool registration until `VAULT_ENABLE_NOTE_SPLIT_APPLY` is true and `VAULT_NOTE_SPLIT_GRAMMAR=basic-v1`. Apply performs path-specific capability checks and refuses to run while recovery is incomplete. Guarded undo, finalize, and status remain registered for existing journals. Update tool descriptions to steer models toward sequential continuation or lookup by phrase for large notes.

The documented Docker deployment mounts the vault read-only. Navigation and planning work there. Apply, undo, and finalize require a separate read-write mount and a successful write-capability check. A read-only deployment with an incomplete journal reports `RECOVERY_BLOCKED_READ_ONLY` through status; it must not imply that recovery completed.

Run unit tests for boundaries and cursors, integration tests for index migration and search locators, and fault-injection tests for split recovery. Use a temporary vault for all write tests. The project should seek an independent review before enabling split apply because it changes persistent data and link behavior.

## Decisions to confirm

1. Accept or revise the proposed 12 KiB response ceiling and 32 KiB split target after measuring real client responses.
2. Accept the conservative split policy that blocks inbound anchors and embeds in the first version.
3. Choose the backup retention policy after the initial explicit `finalize_note_split` workflow has been tested.

These decisions do not block implementation of the read-only navigation layer. They do block enabling physical split apply by default.
