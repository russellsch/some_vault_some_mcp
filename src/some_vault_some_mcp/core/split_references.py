"""Read-only, fail-closed reference checks for the basic-v1 split grammar."""

import hashlib
import json
import os
import posixpath
import re
import stat
import unicodedata
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from urllib.parse import quote, unquote

import yaml
from markdown_it import MarkdownIt
from markdown_it.rules_inline import backtick, image, link

from ..models import CanvasData
from .frontmatter import _normalize_frontmatter, frontmatter_boundary
from .note_source import EditError, body_offset, json_text, revision
from .paths import redirected, EXCLUDED_DIRS, discoverable_note_path, strip_md_suffix


TRANSACTIONS = ".vault-mcp-transactions"


def key(value):
    return unicodedata.normalize("NFC", value).casefold()


def linked(info):
    return redirected(info)


def _unique(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate key")
        result[name] = value
    return result


class _Loader(yaml.SafeLoader):
    def construct_scalar(self, node):
        # Visit decoded scalars at every nesting level, including escaped keys.
        value = super().construct_scalar(node)
        if "[[" in value or "](" in value:
            self.link_lines.add(node.start_mark.line + 2)
        return value

    def construct_mapping(self, node, deep=False):
        return _unique(self.construct_pairs(node, deep=deep))


def metadata(raw, *, link_lines=None):
    try:
        start = body_offset(raw)
        prefix = raw[:start].decode("utf-8-sig")
        if not prefix:
            return start, {}
        text, _ = frontmatter_boundary(prefix)
        loader = _Loader(text)
        loader.link_lines = link_lines if link_lines is not None else set()
        try:
            data = _normalize_frontmatter(loader.get_single_data())
        finally:
            loader.dispose()
        if data is None and not text.strip():
            data = {}
        if isinstance(data, dict):
            return start, data
    # PyYAML's explicit scalar constructors can raise non-YAMLError exceptions.
    except (EditError, ValueError, TypeError, yaml.YAMLError, RecursionError, OverflowError,
            AttributeError, LookupError):
        pass
    raise EditError("INVALID_FRONTMATTER", "Cannot verify bounded YAML frontmatter.")


@dataclass
class Document:
    # The line number is also the lookup key for the child's original slice.
    refs: list[tuple[int, str, str, str | None]] = field(default_factory=list)
    names: list[str] = field(default_factory=list)
    subpaths: dict[str, str] = field(default_factory=dict)
    unsupported: list[tuple[int, str | None]] = field(default_factory=list)
    blocks: list[tuple[int, int, str]] = field(default_factory=list)
    headings: list[tuple[int, str]] = field(default_factory=list)


def _wiki(state, silent):
    match = _WIKI.match(state.src, state.pos, state.posMax)
    if not match:
        return False
    if not silent:
        token = state.push("wiki_embed" if match[1] else "wiki", "", 0)
        token.content = match[2].partition("|")[0].strip()
    state.pos = match.end()
    return True


def _track_end(rule):
    # Inline code and link titles can consume newlines without emitting break tokens.
    def parse(state, silent):
        before = len(state.tokens)
        if not rule(state, silent):
            return False
        if not silent and len(state.tokens) > before:
            state.tokens[-1].meta["source_end"] = state.pos
        return True
    return parse


_WIKI = re.compile(r"(!?)\[\[([^\[\]\r\n]+)\]\]")
_PARSER = MarkdownIt("commonmark")
_PARSER.inline.ruler.before("link", "wikilink", _wiki)
_PARSER.inline.ruler.at("backticks", _track_end(backtick))
_PARSER.inline.ruler.at("link", _track_end(link))
_PARSER.inline.ruler.at("image", _track_end(image))
_BLOCKS = {"paragraph", "heading", "bullet_list", "ordered_list", "list_item", "blockquote"}
_INLINE = {"text", "softbreak", "hardbreak", "em_open", "em_close", "strong_open",
           "strong_close", "code_inline", "link_close"}
_EXTENSION = re.compile(
    rb"\[!|\[\^|\[\[|\]\]|\]\s*\[|\]\s*\(|%%|\$|~~|==|::|"
    rb"(?:^|\s)\^[\w-]+\s*$|\|\s*:?-+:?\s*(?:\||$)|^\s*:?-+:?\s*\|",
    re.MULTILINE,
)


def _markdown(doc, text, offset=0, node=None, source=False):
    env = {}
    tokens = _PARSER.parse(text, env)
    for definition in env.get("references", {}).values():
        doc.unsupported.append((offset + definition["map"][0] + 1, node))
    if source:
        positions = [0, *(m.end() for m in re.finditer(b"\n", text.encode()))]
    for index, token in enumerate(tokens):
        if token.map is None:
            continue
        line = offset + token.map[0] + 1
        # markdown-it drops the remainder of a container at its nesting ceiling.
        if token.level >= _PARSER.options["maxNesting"] - 1:
            doc.unsupported.append((line, node))
        if token.type == "inline":
            previous, mapped_line = 0, line
            for item in token.children or ():
                kind = item.type
                if kind in ("wiki", "wiki_embed", "link_open", "image"):
                    target = item.content if kind.startswith("wiki") else item.attrGet(
                        "src" if kind == "image" else "href")
                    if not target or (kind == "image" and any(
                            child.type not in _INLINE for child in item.children or ())):
                        doc.unsupported.append((line, node))
                    elif kind.startswith("wiki") or not re.match(r"^(?:https?:|mailto:|//)", target, re.I):
                        doc.refs.append((line, "link" if kind == "link_open" else kind, target, node))
                elif (kind not in _INLINE or
                      kind == "text" and _EXTENSION.search(item.content.encode()) or
                      kind == "code_inline" and item.content.startswith(("=", "$="))):
                    doc.unsupported.append((line, node))
                if kind in ("softbreak", "hardbreak"):
                    line += 1
                elif "source_end" in item.meta:
                    end = item.meta["source_end"]
                    mapped_line += token.content.count("\n", previous, end)
                    previous, line = end, mapped_line
            continue
        level, title = 0, ""
        if token.type == "heading_open":
            level = len(token.markup)
            title = tokens[index + 1].content
            if source:
                doc.headings.append((line, title))
            if not token.markup.startswith("#"):
                doc.unsupported.append((line, node))
        elif token.type == "fence":
            if token.info.strip().lower().startswith(("dataview", "query", "tasks", "math")):
                doc.unsupported.append((line, node))
        elif token.type.removesuffix("_open") not in _BLOCKS:
            doc.unsupported.append((line, node))
        if source and token.level == 0:
            doc.blocks.append((positions[token.map[0]], level, title))


def parse_note(raw, *, source=False):
    link_lines = set()
    start, data = metadata(raw, link_lines=link_lines)
    doc = Document()
    for name, values in data.items():
        if name.casefold() in {"aliases", "alias", "id", "ids"}:
            if isinstance(values, str):
                values = [values, *values.split(",")]
            elif isinstance(values, int):
                values = [str(values)]
            if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
                raise EditError("INVALID_FRONTMATTER", "Cannot verify aliases or identifiers.")
            doc.names.extend(v.strip() for v in values if v.strip())
    # Metadata links can depend on the source body or be copied to another folder.
    doc.unsupported.extend((number, None) for number in sorted(link_lines))
    body = raw[start:].decode()
    if "\0" in body:
        raise ValueError("NUL in Markdown")
    _markdown(doc, body, raw.count(b"\n", 0, start), source=source)
    return doc, start, data


def _canvas(raw):
    data = json.loads(raw.decode("utf-8-sig"), object_pairs_hook=_unique)
    if not isinstance(data, dict) or "nodes" not in data:
        raise ValueError("Invalid Canvas")
    canvas = CanvasData.model_validate(data, strict=True)
    ids = {node.id for node in canvas.nodes}
    edge_ids = {edge.id for edge in canvas.edges}
    if (len(ids) != len(canvas.nodes) or "" in ids or len(edge_ids) != len(canvas.edges)
            or "" in edge_ids or any(edge.fromNode not in ids or edge.toNode not in ids
                                     for edge in canvas.edges)):
        raise ValueError("Invalid Canvas IDs or edges")
    doc = Document()
    for item in canvas.nodes:
        item.id.encode()
        if item.type == "file" and item.file:
            subpath = getattr(item, "subpath", "")
            if not isinstance(subpath, str) or subpath and not subpath.startswith("#"):
                raise ValueError("Invalid Canvas subpath")
            item.file.encode()
            subpath.encode()
            doc.subpaths[item.id] = subpath
            doc.refs.append((1, "canvas", item.file, item.id))
        elif item.type == "text" and item.text is not None:
            item.text.encode()
            _markdown(doc, item.text, node=item.id)
        elif item.type != "group" and not (item.type == "link" and item.url):
            raise ValueError("Invalid Canvas node")
    return doc


class _Candidates:
    def __init__(self):
        self.exact = defaultdict(set)
        self.bare = defaultdict(set)

    def add(self, path, names=()):
        for name in (path, strip_md_suffix(path)):
            self.exact[key(name)].add(path)
            self.bare[key(posixpath.basename(name))].add(path)
        for name in names:
            self.bare[key(name)].add(path)

    def resolve(self, referrer, kind, target):
        if kind == "canvas":
            path = posixpath.normpath(target.replace("\\", "/"))
            if path in (".", "..") or path.startswith(("/", "../")) or "\0" in path or re.match(r"^[a-zA-Z]:", path):
                _incomplete()
            return self.exact.get(key(path), set()), "vault_path"
        path = target.partition("#")[0]
        if kind in ("link", "image"):
            path = path.partition("?")[0]
        decoded = unquote(path)
        matches, reason = self._lookup(referrer, kind, decoded)
        # The parser has already expanded Markdown escapes and entities. A
        # literal delimiter in a filename can precede a real fragment or query.
        expanded = unquote(target)
        separators = r"[?#]|\Z" if kind in ("link", "image") else r"[#^]|\Z"
        # A wikilink may name a literal percent escape, unlike a Markdown URL.
        variants = (expanded, target) if kind.startswith("wiki") and target != expanded else (expanded,)
        for variant in variants:
            if len(variant) > 4096:
                _incomplete()  # Outside the note path bound. Avoid unbounded prefix scans.
            for boundary in re.finditer(separators, variant):
                spelling = variant[:boundary.start()]
                if spelling == decoded:
                    continue
                candidates, _ = self._lookup(referrer, kind, spelling)
                if candidates:
                    matches = matches | candidates
                    if spelling != path:
                        reason = "ambiguous_delimiter"
        return matches, reason

    def _lookup(self, referrer, kind, path):
        name = key(path.replace("\\", "/"))
        if kind.startswith("wiki"):
            name = name.strip()
        if not name:
            return {referrer}, "local"
        relative = posixpath.normpath(posixpath.join(posixpath.dirname(key(referrer)), name))
        result = self.exact.get(relative.lstrip("/"), set())
        if kind.startswith("wiki"):
            norm = strip_md_suffix(name)
            # An alias can contain a literal backslash even though paths use slashes.
            literal = key(strip_md_suffix(path.strip()))
            result = result | self.bare.get(norm, set()) | self.bare.get(literal, set())
            if "/" not in name:
                return result | self.bare.get(name, set()), "basename_or_alias"
            matches = result | self.exact.get(name.lstrip("/"), set())
            if not name.startswith(("/", "./", "../")):
                for candidate in self.bare.get(posixpath.basename(name), ()):
                    if key(candidate).endswith("/" + name) or key(strip_md_suffix(candidate)).endswith("/" + name):
                        matches.add(candidate)
            # A folded or hidden candidate cannot suppress the live resolver's basename fallback.
            suffix = "/" + strip_md_suffix(path.strip()).lower()
            if not any(("/" + strip_md_suffix(p).lower()).endswith(suffix) and discoverable_note_path(p)
                       for p in matches):
                basename = PurePosixPath(norm).name
                matches.update(p for p in self.bare.get(basename, ())
                               if p.lower().endswith(".md") and key(PurePosixPath(p).stem) == basename)
            return matches, "wiki_path"
        return result, "relative"


def hub_target(path, child):
    relative = posixpath.relpath(child, posixpath.dirname(path) or ".")
    return quote("./" + relative if relative.startswith(("#", "?")) else relative)


def _incomplete():
    raise EditError("SCAN_INCOMPLETE", "Cannot verify every required vault view.")


def _walk(directory, *, root=True, move=False):
    for entry in sorted(os.scandir(directory), key=lambda e: e.name):
        excluded = EXCLUDED_DIRS if move else {".git", ".trash", ".vault-mcp-stages"}
        if entry.name.casefold() in excluded or root and entry.name == TRANSACTIONS:
            continue
        info = entry.stat(follow_symlinks=False)
        if linked(info):
            if move:
                continue
            _incomplete()
        if stat.S_ISDIR(info.st_mode):
            yield from _walk(entry.path, root=False, move=move)
        elif stat.S_ISREG(info.st_mode):
            yield Path(entry.path), info.st_size
        elif entry.name.lower().endswith((".md", ".canvas")):
            _incomplete()


def scan(config, path, original, children, hub, source, ranges, *, restoring=False, published=(), inspect=None):
    """Project the same logical input and output views at every publication step."""
    root = Path(config.vault_path)
    before, after = _Candidates(), _Candidates()
    digest = hashlib.sha256()
    findings, blockers = [], []
    total = max(len(original), len(hub)) + sum(map(len, children.values()))
    count = 1 + len(children)
    if (total > config.split_scan_max_total_bytes or count > config.split_scan_max_files or
            max(map(len, (original, hub, *children.values()))) > config.split_scan_max_file_bytes):
        _incomplete()

    def report(rel, code, line, node, **details):
        if code and code not in blockers:
            blockers.append(code)
        if any(part.lower() in EXCLUDED_DIRS for part in Path(rel).parts):
            if code and {"code": code} not in findings:
                findings.append({"code": code})
            return
        findings.append({"path": rel, "line": line, "node": node, "code": code, **details})

    docs = {path: source}
    before.add(path, source.names)
    after.add(path, source.names)
    for child in children:
        after.add(child)
    try:
        for file, size in _walk(root):
            rel = file.relative_to(root).as_posix()
            if rel == path or rel in published or restoring and rel in children:
                continue
            if file.suffix.lower() not in (".md", ".canvas"):
                before.add(rel)
                after.add(rel)
                digest.update(json_text([rel]).encode())
                continue
            count += 1
            total += size
            if (count > config.split_scan_max_files or size > config.split_scan_max_file_bytes or
                    total > config.split_scan_max_total_bytes):
                _incomplete()
            with file.open("rb") as stream:
                raw = stream.read(size + 1)
            if len(raw) != size:
                _incomplete()
            digest.update(json_text([rel, revision(raw)]).encode())
            if file.suffix.lower() == ".canvas":
                doc = _canvas(raw)
            else:
                if inspect is not None:
                    inspect(rel, raw)
                doc = parse_note(raw)[0]
            before.add(rel, doc.names)
            after.add(rel, doc.names)
            if doc.refs or doc.unsupported:
                docs[rel] = doc
    except (OSError, UnicodeError, TypeError, ValueError, AttributeError, KeyError,
            RecursionError, OverflowError, EditError):
        _incomplete()

    if not restoring:
        for child in children:
            if after.resolve(path, "link", hub_target(path, child))[0] != {child}:
                report(path, "DESTINATION_EXISTS", None, None)
                break

    # Only boundaries between children count. Line one starts before an optional BOM.
    cuts = [r["start_byte"] for r in ranges[1:]]
    lines = [0, *(m.end() for m in re.finditer(b"\n", original))]

    def child_path(line):
        if not 1 <= line <= len(lines):
            _incomplete()
        return ranges[bisect_right(cuts, lines[line - 1])]["path"]

    headings = defaultdict(list)
    for number, title in source.headings:
        headings[key(title)].append(number)
    for rel, doc in docs.items():
        for line, node in doc.unsupported:
            report(rel, "UNSUPPORTED_MARKDOWN", line, node)
        for line, kind, target, node in doc.refs:
            moved = rel == path
            old, reason = before.resolve(rel, kind, target)
            new_rel = rel
            if moved and ranges:
                new_rel = child_path(line)
            new, new_reason = after.resolve(new_rel, kind, target)
            if not moved and old == new and path not in old:
                continue
            decoded = target if kind == "canvas" else unquote(target)
            anchor = bool(doc.subpaths[node]) if kind == "canvas" else "#" in target
            anchor |= "ambiguous_delimiter" in (reason, new_reason)
            safe = old == new and len(old) == 1
            outcome = "preserved"
            if path in old:
                safe &= not anchor and kind not in {"wiki_embed", "image", "canvas"}
                outcome = "hub"
                if moved and target.startswith("#"):
                    locations = headings.get(key(decoded[1:]), ())
                    safe = (kind in {"wiki", "link"} and len(locations) == 1 and
                            (restoring or child_path(locations[0]) == new_rel))
                    outcome = "preserved"
            if restoring and not moved and old == new and path in old and not anchor:
                continue
            report(rel, None if safe else "UNSAFE_REFERENCE", line, node, type=kind,
                   target=target, resolution=reason, outcome=outcome if safe else "blocked",
                   **({"_candidates": sorted(old | new)} if inspect is not None else {}),
                   **({"subpath": doc.subpaths[node]} if kind == "canvas" else {}))
    return digest.hexdigest(), findings, blockers
