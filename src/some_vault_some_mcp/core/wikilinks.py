"""Obsidian-compatible wikilink resolver and extractor.

Resolution order matches Obsidian:
  1. Exact relative-path match (case-insensitive, with or without .md)
  2. Path-suffix match (case-insensitive)
  3. Basename match — proximity tie-break (deepest shared prefix with source note)
  4. Alias match (frontmatter aliases on any note)

Returns None if no match found.
"""

import re
from array import array
from pathlib import PurePosixPath

from markdown_it import MarkdownIt


# Consume escapes and whole backtick runs so neither can start a false code span.
_INLINE = re.compile(
    r"\\[\\`\[]|(?P<ticks>`+)(?!`)(?:.*?(?<!`)(?P=ticks)(?!`))?"
    r"|(?P<embed>!)?(?<!\[)\[\[(?P<inner>[^\]\n]+?)\]\](?!\])", re.DOTALL,
)
_BLOCKS = MarkdownIt("commonmark").disable("inline")


def extract_wikilinks(content: str) -> list[dict]:
    """Extract all wikilinks from markdown content.

    Returns list of dicts: {target, display_text, is_embed, source}.
    Skips links inside fenced code blocks and inline code.
    source is left empty — caller fills in.
    """
    return [link for _, link in iter_wikilinks(content)]


def _prose_ranges(content):
    if "[[" not in content:
        return
    start = int(content.startswith("\ufeff"))
    if not any(marker in content for marker in ("`", "~~~", "    ", "\t", "<")):
        yield start, len(content)
        return
    # Use the parser's block boundaries, but retain offsets in the original text.
    lines = array("Q", [start])
    lines.extend(m.end() for m in re.finditer(r"\r\n?|\n", content))
    lines.append(len(content))
    for token in _BLOCKS.parse(content[start:]):
        if token.type == "inline":
            yield lines[token.map[0]], lines[token.map[1]]


def iter_wikilinks(content: str):
    """Yield the character offset of the target and the parsed link."""
    for start, end in _prose_ranges(content):
        for m in _INLINE.finditer(content, start, end):
            if m["inner"] is None:
                continue
            target, pipe, display = m["inner"].partition("|")
            pos = m.start("inner") + len(target) - len(target.lstrip())
            yield pos, {
                "target": target.strip(),
                "display_text": display.strip() if pipe else None,
                "is_embed": m["embed"] == "!",
                "source": "",
            }


def _shared_depth(a: str, b: str) -> int:
    """Count leading path segments shared between two paths."""
    parts_a = a.lower().split("/")
    parts_b = b.lower().split("/")
    depth = 0
    for x, y in zip(parts_a, parts_b):
        if x == y:
            depth += 1
        else:
            break
    return depth


def resolve_wikilink(
    link: str,
    current_note_path: str,
    all_note_paths: list[str],
    alias_map: dict[str, str] | None = None,
) -> str | None:
    """Resolve a wikilink target to an actual vault-relative file path.

    link: raw target text (may include heading ref after #, display after |
          — callers should strip those before calling this).
    current_note_path: vault-relative path of the note containing the link.
    all_note_paths: list of all vault-relative .md paths.
    alias_map: optional {alias_lower: note_path} dict for alias resolution.
    """
    # Strip heading anchors and block refs
    clean = link.split("#")[0].split("^")[0].strip()
    if not clean:
        return None

    literal = clean if clean.lower().endswith(".md") else clean + ".md"
    if literal in all_note_paths:
        return literal

    # Strip .md extension for comparison
    norm = clean
    if norm.lower().endswith(".md"):
        norm = norm[:-3]
    norm_lower = norm.lower()

    # 1. Exact relative-path match
    for p in all_note_paths:
        p_norm = p[:-3] if p.lower().endswith(".md") else p
        if p_norm.lower() == norm_lower:
            return p

    # 2. Path-suffix match (only when link contains /)
    if "/" in norm:
        for p in all_note_paths:
            if p.endswith("/" + literal):
                return p
        for p in all_note_paths:
            p_norm = p[:-3] if p.lower().endswith(".md") else p
            if p_norm.lower().endswith("/" + norm_lower):
                return p

    # 3. Basename match with proximity tie-break
    link_basename = PurePosixPath(norm).name.lower()
    candidates = []
    for p in all_note_paths:
        p_stem = PurePosixPath(p).stem.lower()
        if p_stem == link_basename:
            candidates.append(p)

    if len(candidates) == 1:
        return candidates[0]
    if len(candidates) > 1:
        src_dir = str(PurePosixPath(current_note_path).parent)
        candidates.sort(key=lambda c: (
            -_shared_depth(src_dir, str(PurePosixPath(c).parent)),
            PurePosixPath(c).name != PurePosixPath(literal).name,
            len(c),
        ))
        return candidates[0]

    # 4. Alias match
    if alias_map:
        hit = alias_map.get(norm_lower)
        if hit:
            return hit

    return None


def build_alias_map(
    note_paths: list[str],
    note_contents: dict[str, str],
) -> dict[str, str]:
    """Build {alias_lower: note_path} from all notes' frontmatter aliases."""
    from some_vault_some_mcp.core.frontmatter import extract_aliases
    alias_map: dict[str, str] = {}
    for path in note_paths:
        content = note_contents.get(path, "")
        for alias in extract_aliases(content):
            key = alias.lower()
            if key:
                alias_map[key] = path
    return alias_map
