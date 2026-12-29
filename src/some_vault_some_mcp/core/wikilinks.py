"""Obsidian-compatible wikilink resolver and extractor.

Resolution order matches Obsidian:
  1. Exact relative-path match (case-insensitive, with or without .md)
  2. Path-suffix match (case-insensitive)
  3. Basename match — proximity tie-break (deepest shared prefix with source note)
  4. Alias match (frontmatter aliases on any note)

Returns None if no match found.
"""

import posixpath
import re
from array import array
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import islice
from pathlib import PurePosixPath
from urllib.parse import unquote

from markdown_it import MarkdownIt
from markdown_it.rules_inline import image, link


# Consume escapes and whole backtick runs so neither can start a false code span.
_INLINE = re.compile(
    r"\\[\\`\[]|(?P<ticks>`+)(?!`)(?:.*?(?<!`)(?P=ticks)(?!`))?"
    r"|(?P<embed>!)?(?<!\[)\[\[(?P<inner>[^\]\n]+?)\]\](?!\])", re.DOTALL,
)
_BLOCKS = MarkdownIt("commonmark").disable("inline")


IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg")
_URL_SCHEME = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.\-]*:")


def _locate_inline(rule, token_type):
    def located(state, silent):
        start = state.pos
        previous = len(state.tokens)
        matched = rule(state, silent)
        if matched and not silent:
            for token in state.tokens[previous:]:
                if token.type == token_type:
                    token.meta["source_offset"] = start
                    break
        return matched
    return located


_IMAGE_MARKDOWN = MarkdownIt("commonmark")
_IMAGE_MARKDOWN.inline.ruler.at("image", _locate_inline(image, "image"))
_IMAGE_MARKDOWN.inline.ruler.at("link", _locate_inline(link, "link_open"))


def image_target(raw: str, *, markdown: bool = False) -> str | None:
    """Decode the path in a supported local image reference."""
    target = raw.split("#", 1)[0]
    if markdown:
        try:
            target = unquote(target.split("?", 1)[0], errors="strict")
        except UnicodeDecodeError:
            return None
    else:
        target = target.split("^", 1)[0].strip()
    if (target.startswith("//") or _URL_SCHEME.match(target) or "\\" in target
            or any(ord(char) < 32 for char in target)
            or not target.lower().endswith(IMAGE_SUFFIXES)):
        return None
    return target


def iter_markdown_images(content: str):
    """Yield source positions and tokens for local Markdown image targets."""
    if "[" not in content:
        return
    content = content.removeprefix("\ufeff")
    lines = re.split(r"\r\n?|\n", content)
    for block in _IMAGE_MARKDOWN.parse(content):
        if block.type != "inline":
            continue
        line_starts = [0, *(match.end() for match in re.finditer("\n", block.content))]
        previous_line = None
        for token in block.children or ():
            offset = token.meta.get("source_offset")
            if offset is None:
                continue
            target = token.attrGet("src" if token.type == "image" else "href")
            if target is not None and (clean := image_target(target, markdown=True)) is not None:
                block_line = bisect_right(line_starts, offset) - 1
                line = block.map[0] + block_line
                start = line_starts[block_line]
                if previous_line != block_line:
                    end = line_starts[block_line + 1] - 1 if block_line + 1 < len(line_starts) else None
                    prefix = max(0, lines[line].find(block.content[start:end]))
                    previous_line = block_line
                yield (line + 1, prefix + offset - start), {
                    "target": target,
                    "image_target": clean,
                    "display_text": token.content or None,
                    "is_embed": token.type == "image",
                }


class ImageIndex:
    """Resolve only paths previously selected by the caller's discovery policy."""

    def __init__(self, paths: Sequence[str]):
        self.exact = frozenset(path for path in paths if path.lower().endswith(IMAGE_SUFFIXES))
        self.by_name: dict[str, list[str]] = {}
        for path in sorted(self.exact):
            self.by_name.setdefault(path.rsplit("/", 1)[-1].casefold(), []).append(path)

    def candidates(self, target: str, source: str, *, markdown: bool, limit: int) -> list[str]:
        basename = target.rsplit("/", 1)[-1].casefold()
        names = self.by_name.get(basename, ())
        relative = target.startswith(("./", "../"))
        rooted = target.startswith("/")
        if not markdown and not relative and not rooted and "/" not in target:
            return list(islice(names, limit))

        parent = posixpath.dirname(source)
        path = posixpath.normpath(
            posixpath.join(parent, target) if relative or markdown and not rooted else target.lstrip("/")
        )
        if path.startswith("../"):
            return []
        if rooted and not markdown:
            return [path] if path in self.exact else []
        alternatives = [path]
        if markdown and not relative and not rooted and target != path:
            alternatives.append(target)
        for candidate in alternatives:
            if candidate in self.exact:
                return [candidate]
            if matches := list(islice((name for name in names if name.casefold() == candidate.casefold()), limit)):
                return matches
        if relative or rooted:
            return []
        if "/" not in target:
            return list(islice(names, limit))
        suffix = "/" + posixpath.normpath(target).casefold()
        return list(islice((name for name in names if name.casefold().endswith(suffix)), limit))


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
    parts_a = a.casefold().split("/")
    parts_b = b.casefold().split("/")
    depth = 0
    for x, y in zip(parts_a, parts_b):
        if x == y:
            depth += 1
        else:
            break
    return depth


@dataclass(frozen=True)
class CanvasIndex:
    exact: frozenset[str]
    by_fold: dict[str, str]
    by_name: dict[str, tuple[str, ...]]
    canvas_md: tuple[str, ...] | None = None

    def __bool__(self) -> bool:
        return bool(self.exact)


def build_canvas_index(
    canvas_paths: Sequence[str],
    note_paths: Sequence[str] | None = None,
) -> CanvasIndex:
    """Pre-index canvas paths for O(1) exact and basename wikilink resolution."""
    exact = frozenset(canvas_paths)
    by_fold: dict[str, str] = {}
    buckets: dict[str, list[str]] = {}
    for p in exact:
        folded = p.casefold()
        prev = by_fold.get(folded)
        if prev is None or p < prev:
            by_fold[folded] = p
        buckets.setdefault(p.rsplit("/", 1)[-1].casefold(), []).append(p)
    canvas_md = (
        tuple(p for p in note_paths if p.lower().endswith(".canvas.md"))
        if note_paths is not None
        else None
    )
    return CanvasIndex(
        exact=exact,
        by_fold=by_fold,
        by_name={k: tuple(v) for k, v in buckets.items()},
        canvas_md=canvas_md,
    )


def _parent_dir(path: str) -> str:
    return path.rpartition("/")[0] or "."


def _resolve_canvas_wikilink(
    clean: str,
    current_note_path: str,
    index: CanvasIndex,
) -> str | None:
    """Resolve an explicit-extension wikilink target against a CanvasIndex."""
    rooted = clean.startswith("/")
    target = clean[1:] if rooted else clean
    if target in index.exact:
        return target
    if (hit := index.by_fold.get(target.casefold())) is not None:
        return hit
    if rooted:
        return None

    src_dir = _parent_dir(current_note_path)
    if "/" in target:
        target_name = target.rsplit("/", 1)[-1]
        target_fold = "/" + target.casefold()
        matches = [
            c for c in index.by_name.get(target_name.casefold(), ())
            if c.casefold().endswith(target_fold)
        ]
        if not matches:
            return None
        return min(
            matches,
            key=lambda c: (
                -_shared_depth(src_dir, _parent_dir(c)),
                not c.endswith("/" + target),
                c.rsplit("/", 1)[-1] != target_name,
                len(c),
                c,
            ),
        )

    candidates = index.by_name.get(target.casefold(), ())
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    return min(
        candidates,
        key=lambda c: (
            -_shared_depth(src_dir, _parent_dir(c)),
            c.rsplit("/", 1)[-1] != target,
            len(c),
            c,
        ),
    )


def resolve_wikilink(
    link: str,
    current_note_path: str,
    all_note_paths: list[str],
    alias_map: dict[str, str] | None = None,
    all_canvas_paths: Sequence[str] | CanvasIndex | None = None,
) -> str | None:
    """Resolve a wikilink target to an actual vault-relative file path.

    link: raw target text (may include heading ref after #, display after |
          — callers should strip those before calling this).
    current_note_path: vault-relative path of the note containing the link.
    all_note_paths: list of all vault-relative .md paths.
    alias_map: optional {alias_lower: note_path} dict for alias resolution.
    all_canvas_paths: optional discoverable .canvas paths or pre-built CanvasIndex.
    """
    # Strip heading anchors and block refs
    clean = link.split("#")[0].split("^")[0].strip()
    if not clean:
        return None

    if all_canvas_paths is not None and clean.lower().endswith(".canvas"):
        if all_canvas_paths:
            index = (
                all_canvas_paths
                if isinstance(all_canvas_paths, CanvasIndex)
                else build_canvas_index(all_canvas_paths)
            )
            if (hit := _resolve_canvas_wikilink(clean, current_note_path, index)) is not None:
                return hit
        if clean.startswith("/"):
            return None
        if isinstance(all_canvas_paths, CanvasIndex) and all_canvas_paths.canvas_md is not None:
            canvas_md = all_canvas_paths.canvas_md
        else:
            canvas_md = [p for p in all_note_paths if p.lower().endswith(".canvas.md")]
        if canvas_md:
            if (hit := _resolve_canvas_wikilink(clean + ".md", current_note_path, build_canvas_index(canvas_md))) is not None:
                return hit
        return alias_map.get(clean.lower()) if alias_map else None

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
