"""Markdown-aware chunker with heading breadcrumb support.

Port of willfanguy's chunker.py, enhanced with heading depth tracking for
breadcrumb paths (e.g. "Design > Architecture > Implementation") stored in
the heading column and used in the Section: field of the embedding metadata
header.

Chunking strategy:
- split by headings first (preserving hierarchy)
- sections > TARGET_CHUNK_SIZE split by paragraphs with OVERLAP_SIZE overlap
- heading breadcrumb replaces flat heading in Section: metadata header
"""

import re
from array import array
from datetime import datetime
from html import unescape
from html.parser import HTMLParser

TARGET_CHUNK_SIZE = 2000  # chars, ~512 tokens
OVERLAP_SIZE = 200         # chars overlap between adjacent paragraph chunks


class _HTMLTextExtractor(HTMLParser):
    """Keep original positions even when markup disappears or entities expand."""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.parts = []

    def handle_data(self, data):
        self.parts.append((self.getpos()[1], data, 0))

    def handle_entityref(self, name):
        self.parts.append((self.getpos()[1], None, 1 + len(name)))

    def handle_charref(self, name):
        self.handle_entityref("#" + name)


def _normalized(text):
    from .markdown import iter_lines_with_fence_state

    # No position map is needed for ordinary Markdown, including very long lines.
    if "<" not in text:
        return text, None, {}
    parts = []
    origins = array("Q")
    entity_ends = {}
    offset = 0
    for line, fenced in iter_lines_with_fence_state(text):
        if fenced or "<" not in line:
            runs = [(0, line, 0)]
        else:
            parser = _HTMLTextExtractor()
            try:
                parser.feed(line)
                # HTMLParser.close() drops unfinished tags on some Python versions.
                pending = parser.getpos()[1]
                if pending < len(line):
                    parser.handle_data(line[pending:])
                runs = parser.parts
            except (AssertionError, ValueError):
                runs = [(0, line, 0)]
        for start, value, width in runs:
            pos = offset + start
            if width:
                end = start + width + line.startswith(";", start + width)
                value = unescape(line[start:end])
                entity_ends[pos] = offset + end
                origins.extend([pos] * len(value))
            else:
                origins.extend(range(pos, pos + len(value)))
            parts.append(value)
        offset += len(line)
        if offset < len(text):
            parts.append("\n")
            origins.append(offset)
            offset += 1
    return "".join(parts), origins, entity_ends


def _extract_metadata_fields(fm: dict) -> dict:
    def clean_wikilinks(val):
        if isinstance(val, str):
            return re.sub(r"\[\[([^\]]+)\]\]", r"\1", val)
        if isinstance(val, list):
            return [clean_wikilinks(v) for v in val]
        return val

    def safe_str(val):
        return "" if val is None else str(val)

    return {
        "title": safe_str(fm.get("title", "")),
        "tags": clean_wikilinks(fm.get("tags", [])) or [],
        "projects": clean_wikilinks(fm.get("projects", [])) or [],
        "status": safe_str(fm.get("status")),
        "area": safe_str(clean_wikilinks(fm.get("area", ""))),
        "source": safe_str(clean_wikilinks(fm.get("source", ""))),
    }


def _build_metadata_header(metadata: dict, heading: str | None) -> str:
    """Build bracketed metadata header prepended to chunk text for embedding."""
    parts = []
    if metadata.get("title"):
        parts.append(f"Title: {metadata['title']}")
    if heading:
        parts.append(f"Section: {heading}")
    tags = metadata.get("tags", [])
    if tags and isinstance(tags, list):
        parts.append(f"Tags: {', '.join(str(t) for t in tags if t)}")
    projects = metadata.get("projects", [])
    if projects and isinstance(projects, list):
        parts.append(f"Projects: {', '.join(str(p) for p in projects if p)}")
    if metadata.get("area"):
        parts.append(f"Area: {metadata['area']}")
    if metadata.get("source"):
        parts.append(f"Source: {metadata['source']}")
    if metadata.get("date"):
        parts.append(f"Date: {metadata['date']}")
    return f"[{' | '.join(parts)}]" if parts else ""


def _sections(raw, body_start):
    from .note_navigation import _BREAK, _headings
    from .note_source import EditError, Snapshot

    snapshot = Snapshot("", raw, "", body_start, False, (0, 0, 0))
    # A late unsupported fence invalidates every section ID. Validate without retaining the outline.
    headings = ()
    if b"#" in raw:
        try:
            for _ in _headings(snapshot):
                pass
            headings = _headings(snapshot)
        except EditError:
            pass
    start, label, section_id = body_start, None, None
    section_ids = not re.search(rb"\r(?!\n)", raw)
    for heading in headings:
        if start < heading.start:
            yield label, section_id, start, raw[start:heading.start].decode()
        separator = _BREAK.search(raw, heading.start)
        start = separator.end() if separator else len(raw)
        label = heading.breadcrumb(TARGET_CHUNK_SIZE) or heading.titles[-1][:TARGET_CHUNK_SIZE]
        section_id = heading.section_id if section_ids else None
    yield label, section_id, start, raw[start:].decode()


def _split_by_headings(body: str) -> list[tuple[str | None, str]]:
    return [(label, text) for label, _, _, text in _sections(body.encode(), 0)]


def _paragraph_ranges(text, target_size):
    start = 0
    while start < len(text):
        end = min(start + target_size, len(text))
        if end == len(text):
            yield start, end
            break
        sentence = max(text.rfind(mark, start, end) for mark in (". ", "! ", "? "))
        if sentence >= start:
            yield start, sentence + 1
            start = sentence + 2
            continue
        word_break = text.rfind(" ", max(start, end - 200), end)
        if word_break > start:
            end = word_break
        yield start, end
        start = max(start + 1, end - OVERLAP_SIZE)


def _split_paragraph(text: str, target_size: int) -> list[str]:
    return [text[a:b].strip() for a, b in _paragraph_ranges(text, target_size)]


def _section_ranges(text, target_size):
    """Retain ranges while grouping paragraphs and carrying short overlaps."""
    start = 0
    group = []
    for gap in re.finditer(r"\n\s*\n|\Z", text):
        for a, b in _paragraph_ranges(text[start:gap.start()], target_size):
            left, right = start + a, start + b
            if group and right - group[0][0] > target_size:
                end = group[-1][1]
                yield group[0][0], end
                group = [(x, y) for x, y in group
                         if end - x <= OVERLAP_SIZE and right - x <= target_size]
            group.append((left, right))
        start = gap.end()
    if group:
        yield group[0][0], group[-1][1]


def _split_section(text: str, target_size: int = TARGET_CHUNK_SIZE) -> list[str]:
    return [text[a:b] for a, b in _section_ranges(text, target_size)]


def _make_chunk(
    file_path: str,
    chunk_index: int,
    heading: str | None,
    content: str,
    metadata: dict,
) -> dict:
    header = _build_metadata_header(metadata, heading)
    return {
        "file_path": file_path,
        "chunk_index": chunk_index,
        "heading": heading or "",
        "content": content,
        "text_to_embed": f"{header}\n\n{content}" if header else content,
        "title": metadata.get("title", ""),
        "tags": metadata.get("tags", []),
        "projects": metadata.get("projects", []),
        "area": metadata.get("area", ""),
        "status": metadata.get("status", ""),
        "source": metadata.get("source", ""),
        # file_mtime is injected by indexer after chunking
    }


def chunk_markdown(file_path: str, content: str, file_mtime: float | None = None) -> list[dict]:
    """Split a markdown file into indexable chunks.

    Returns list of chunk dicts. The indexer injects file_mtime after calling
    this function.
    """
    from some_vault_some_mcp.core.frontmatter import parse_frontmatter
    metadata_raw, body = parse_frontmatter(content)
    fields = _extract_metadata_fields(metadata_raw)

    # Extract date for embedding context
    date_str = ""
    for key in ("date created", "dateCreated", "date", "created"):
        val = metadata_raw.get(key)
        if val:
            if isinstance(val, list):  # list-valued date field → take first entry
                val = val[0] if val else ""
            date_str = str(val).split(",")[0].split("T")[0].strip()
            break
    if not date_str and file_mtime:
        date_str = datetime.fromtimestamp(file_mtime).strftime("%Y-%m-%d")
    fields["date"] = date_str

    if not body.strip():
        return []

    from .note_source import EditError, body_offset

    raw = content.encode()
    try:
        start = body_offset(raw)
        sections = _sections(raw, start)
    except EditError:
        # Ambiguous frontmatter cannot supply an authoritative heading ID.
        sections = [(None, None, len(raw) - len(body.encode()), body)]
    chunks = []
    for heading, section_id, base, source in sections:
        text, origins, entity_ends = _normalized(source)
        header = _build_metadata_header(fields, heading)
        budget = max(TARGET_CHUNK_SIZE - (len(header) + 2 if header else 0), TARGET_CHUNK_SIZE // 2)
        previous = 0
        for left, right in _section_ranges(text, budget):
            part = text[left:right]
            value = part.strip()
            if not value:
                continue
            left += len(part) - len(part.lstrip())
            right = left + len(value)
            if origins is not None:
                last = origins[right - 1]
                left, right = origins[left], entity_ends.get(last, last + 1)
            base += len(source[previous:left].encode())
            previous = left
            chunk = _make_chunk(file_path, len(chunks), heading, value, fields)
            chunk.update(source_start_byte=base, source_end_byte=base + len(source[left:right].encode()),
                         section_id=section_id)
            chunks.append(chunk)
    return chunks
