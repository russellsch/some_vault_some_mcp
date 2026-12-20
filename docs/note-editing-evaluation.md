# Targeted editing format evaluation

The initial release keeps `edit_note`, `patch_note` and `find_in_note`. Defer whole-section replacement and standard unified diffs. These results come from scripted tasks on disposable files. They do not measure success rates for autonomous models or production clients.

## Comparison

The experiment compared the implemented tools with isolated Python prototypes. Every valid request succeeded on the first call with zero retries and exact expected file bytes. There were no unintended changes. Sizes below count compact UTF-8 JSON arguments and result payloads without the MCP transport. Prototype results carried only the outcome and revision, so their smaller replies omit the shipped preview detail.

| Task | Released format | Request / reply bytes | Prototype | Request / reply bytes |
|---|---|---:|---|---:|
| Replace a long parent passage and preserve its child | Scoped literal | 34,990 / 596 | Replace direct body | 156 / 109 |
| Change one line with context | Context patch | 151 / 353 | Unified diff | 187 / 109 |
| Change two repeated lines separated by 2,000 paragraphs | Context patch | 180 / 444 | Unified diff | 235 / 109 |

The section fixture used 1,024 repeated paragraphs between `# Update` and `## Keep`. The prototype retained the heading and child and refused a duplicate title. It only understood that simple boundary. The request savings justify further study if users frequently replace entire sections. Before adding a tool, define preamble, nested and empty-section behavior and require a current revision. Test real model retries and unintended child changes.

The diff prototype used Python's `difflib.unified_diff` with one context line and a single fixed path. A different path, incorrect count, stale context, appended file header and unsupported no-newline marker each failed without writing on both fixtures. No evidence here justifies a second public patch grammar. Reconsider if clients already produce diffs and conversion causes errors. Require an explicit format and validated paths, counts, offsets and EOF markers first.

## Work limits

A 100,000-hit literal scan took about 19 ms on the development host. Input with more hits stopped at the same threshold. A 400 KiB patch fixture with 128 hunks took about 22 ms. On an 8 MiB note the aggregate scan budget stopped the sixteenth hunk. An 8 MiB repeated-blank-line stress case with an 8 MiB patch took about 0.9 seconds. These observations informed the initial limits. They are local measurements, not performance guarantees.
