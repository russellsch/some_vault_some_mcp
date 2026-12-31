"""Deterministic, read-only split plans and projected transaction checks."""

import hashlib
import json
import os
import posixpath
import re
import stat
from codecs import BOM_UTF8
from dataclasses import dataclass, field, replace
from pathlib import Path

import yaml

from .frontmatter import frontmatter_boundary
from .note_source import EditError, NoteLimits, read_snapshot, revision, wire_revision
from ..mcp.responses import fits
from ..vault.paths import EXCLUDED_DIRS, check_blocked_suffixes, ensure_md_extension, is_index_excluded
from .privacy import classify, hidden
from .split_references import TRANSACTIONS, hub_target, key, linked, metadata, parse_note, scan


VERSION = 2
TAG_VERSION = 3
TAG_RENDERER = 1
DEFAULT_TARGET = 32 * 1024
_COPY = ("tags", "projects", "status", "area")


@dataclass
class SplitPlan:
    path: str
    revision: str
    original: bytes
    hub: bytes
    children: dict[str, bytes]
    plan_id: str
    manifest: dict
    blockers: list[str]
    findings: list[dict]
    hub_prefix_bytes: int
    hidden_paths: set[str] = field(default_factory=set)

    def require_safe(self):
        if self.blockers:
            raise EditError(self.blockers[0], "The split plan contains blocking findings.")


def _ranges(blocks, size, target):
    # Descend through heading ranks only inside an oversized section.
    def divide(start, end, items, rank):
        if end - start <= target or rank > 7:
            yield start, end
            return
        cuts = [i for i, (pos, level, _) in enumerate(items)
                if start < pos < end and (rank == 7 or level == rank)]
        left = first = 0
        for right in [*cuts, len(items)]:
            stop = items[right][0] if right < len(items) else end
            if left != first and stop - start > target:
                middle = items[left][0]
                yield from divide(start, middle, items[first:left], rank + 1)
                start, first = middle, left
            left = right
        yield from divide(start, end, items[first:], rank + 1)
    yield from divide(0, size, blocks, 1)


def _slug(title):
    return re.sub(r"[^\w-]+", "-", title, flags=re.UNICODE).strip("-")[:40] or "Part"


def _render_hub(path, prefix, children, newline):
    links = [f"- [Part {number}]({hub_target(path, child)})\n"
             for number, child in enumerate(children, 1)]
    return prefix + "".join(links).encode().replace(b"\n", newline)


def _invalid_path():
    raise EditError("INVALID_PATH", "Use existing, unlinked vault directories and allowed note names.")


def check_split_path(rel, config=None, *, replay=False, shared=False):
    # Index exclusions govern new plans. A restart must still finish an existing handoff.
    if (not isinstance(rel, str) or not rel or len(rel) > 4096 or re.search(r"[\\:\x00-\x1f]", rel)
            or any(part.lower() in {"", ".", "..", *EXCLUDED_DIRS} for part in rel.split("/"))
            or not shared and any(part.startswith(".") for part in rel.split("/")[:-1])):
        _invalid_path()
    try:
        if config is not None:
            if not (replay or shared) and (is_index_excluded(rel) or
                                          any(part.lower() in config.excluded_dirs for part in rel.split("/"))):
                _invalid_path()
            check_blocked_suffixes(rel, config.blocked_path_suffixes)
        rel.encode()
    except ValueError:
        _invalid_path()


def _directory(root, folder):
    current = root
    for part in folder.split("/") if folder else ():
        current /= part
        info = current.lstat()
        if linked(info) or not stat.S_ISDIR(info.st_mode):
            _invalid_path()
        if info.st_dev != root.stat().st_dev:
            raise EditError("UNSUPPORTED_FILESYSTEM", "The split crosses a filesystem boundary.")
    return current


def _inputs(config, path, destination_folder, original, published, shared, excluded):
    root = Path(config.vault_path)
    replay = original is not None
    check_split_path(path, config, replay=replay, shared=shared)
    path = ensure_md_extension(path)
    check_split_path(path, config, replay=replay, shared=shared)
    folder = posixpath.dirname(path) if destination_folder is None else destination_folder
    if not isinstance(folder, str):
        _invalid_path()
    if folder:
        check_split_path(folder + "/part.md", config, replay=replay, shared=shared)
    try:
        _directory(root, posixpath.dirname(path))
        destination = _directory(root, folder)
        store = root / TRANSACTIONS
        if os.path.lexists(store):
            _directory(root, TRANSACTIONS)
        if original is None:
            try:
                snap = read_snapshot(config.vault_path, path, writing=True,
                                     limits=NoteLimits(source=config.max_source_bytes))
            except EditError as error:
                if excluded and error.code in {"INVALID_UTF8", "LIMIT_EXCEEDED", "NOT_FOUND",
                                               "PROTECTED_FRONTMATTER", "READ_FAILED", "STALE_REVISION"}:
                    raise EditError("NOT_FOUND", "Note not found.") from None
                raise
            if snap.identity[0] != root.stat().st_dev:
                raise EditError("UNSUPPORTED_FILESYSTEM", "The source is on a different filesystem.")
            original = snap.raw
            path = snap.path
        occupied = {key(entry.name) for entry in destination.iterdir()
                    if posixpath.join(folder, entry.name) not in published}
    except (OSError, ValueError):
        _invalid_path()
    return path, folder, original, occupied


def _frontmatter(fields, newline):
    return (b"---\n" + yaml.safe_dump(fields, allow_unicode=True, sort_keys=False).encode()
            + b"---\n").replace(b"\n", newline)


def _tag_field(fields):
    return "tags" if "tags" in fields else next(
        (name for name in fields if name.casefold() in {"tags", "tag"}), "tags")


def _merge_tags(fields, names):
    if not names:
        return fields
    key = _tag_field(fields)
    values = fields.get(key, [])
    if isinstance(values, str):
        values = [value.strip() for value in values.split(",")]
    return {**fields, key: [*values, *sorted(names)]}


def _hub_frontmatter(prefix, fields, names, newline):
    key = _tag_field(fields)
    added = sorted(names)
    merged = _merge_tags(fields, names)
    bom = BOM_UTF8 if prefix.startswith(BOM_UTF8) else b""
    text = prefix[len(bom):].decode()
    if not text:
        return bom + _frontmatter(merged, newline), merged

    header, _ = frontmatter_boundary(text)
    root = yaml.compose(header, Loader=yaml.SafeLoader)
    tokens = list(yaml.scan(header))
    eol = newline.decode()

    def flow(values):
        return yaml.safe_dump(values, allow_unicode=True, default_flow_style=True, width=float("inf")).strip()

    # Splice the tag value without reserializing unrelated YAML or discarding comments.
    if key not in fields:
        if root and root.flow_style:
            opening = next(token for token in tokens if isinstance(token, yaml.tokens.FlowMappingStartToken))
            start = end = opening.end_mark.index
            insertion = f"{key}: {flow(added)}, "
        else:
            opening = next((token for token in tokens
                            if isinstance(token, yaml.tokens.BlockMappingStartToken)), None)
            indent = " " * opening.start_mark.column if opening else ""
            start = end = len(header)
            insertion = f"{indent}{key}: {flow(added)}{eol}"
    else:
        key_node, value = next((k, v) for k, v in root.value if k.value == key)
        start, end = value.start_mark.index, value.end_mark.index
        if start < key_node.end_mark.index:
            raise EditError("SPLIT_REFUSED", "The split cannot preserve frontmatter.")
        if isinstance(value, yaml.ScalarNode):
            if "\n" in header[start:end]:
                raise EditError("SPLIT_REFUSED", "The split cannot preserve frontmatter.")
            insertion = flow(merged[key])
        else:
            sequence = yaml.tokens.FlowSequenceStartToken if value.flow_style else yaml.tokens.BlockEntryToken
            opening = next(token for token in tokens if start <= token.start_mark.index < end and
                           isinstance(token, sequence))
            merged[key] = added + fields[key]
            if value.flow_style:
                start = end = opening.end_mark.index
                insertion = flow(added)[1:-1] + (", " if fields[key] else "")
            else:
                start = end = opening.start_mark.index
                pad = eol + " " * opening.start_mark.column
                insertion = pad.join(f"- {flow([name])[1:-1]}" for name in added) + pad
    offset = text.index("\n") + 1
    result = bom + (text[:offset + start] + insertion + text[offset + end:]).encode()
    if metadata(result) != (len(result), merged):
        raise EditError("SPLIT_REFUSED", "The split cannot preserve frontmatter.")
    return result, merged


def build_plan(config, path, max_bytes=None, *, shared=False, original=None, published=None,
               excluded=frozenset()):
    protected = getattr(config, "protected_tags", frozenset())
    version = TAG_VERSION if protected else VERSION
    return _build_plan(config, path, max_bytes, shared=shared, original=original, published=published,
                       version=version, protected=protected, excluded=excluded)


def _build_plan(config, path, max_bytes=None, *, shared=False, original=None, published=None,
                version=VERSION, destination_folder=None, protected=frozenset(), propagation=None,
                excluded=frozenset()):
    """Reconstruct older manifests only from independently verified private state."""
    target = DEFAULT_TARGET if max_bytes is None else max_bytes
    if type(target) is not int or target <= 0:
        raise EditError("INVALID_ARGUMENT", "Use a positive integer child target.")
    published = published or set()
    replay = original is not None
    path, folder, original, occupied = _inputs(config, path, destination_folder, original, published,
                                              shared, excluded)
    if propagation is not None:
        protected = frozenset(propagation)
    tags = classify(original, protected) if protected else frozenset()
    if hidden(tags, excluded):
        raise EditError("NOT_FOUND", "Note not found.")
    if tags is None or propagation is not None and tags != protected:
        raise EditError("SPLIT_REFUSED", "The split cannot preserve protected tags.")
    if len(original) > config.max_source_bytes:
        raise EditError("LIMIT_EXCEEDED", "The original exceeds the source limit.")
    if len(original) > config.split_scan_max_file_bytes:
        raise EditError("SCAN_INCOMPLETE", "The source exceeds the scan budget.")
    source, start, fields = parse_note(original, source=True)
    newline = b"\r\n" if b"\r\n" in original else b"\n"
    copied = {name: fields[name] for name in _COPY if name in fields}
    if tags:
        copied.update({name: value for name, value in fields.items() if name.casefold() in {"tags", "tag"}})
    missing = tags - classify(original[:start], tags) if tags else frozenset()
    copied = _merge_tags(copied, missing)
    rev = revision(original)
    entries, children, blockers = [], {}, []

    def block(code):
        if code not in blockers:
            blockers.append(code)

    headings = {key(title) for _, title in source.headings}
    generated_size = 0
    parents = []
    index = 0
    for number, (a, b) in enumerate(_ranges(source.blocks, len(original) - start, target), 1):
        if number > config.split_scan_max_files:
            raise EditError("SCAN_INCOMPLETE", "Too many generated files for a complete scan.")
        title = ""
        while index < len(source.blocks) and source.blocks[index][0] <= a:
            pos, level, heading = source.blocks[index]
            if level:
                while parents and parents[-1][0] >= level:
                    parents.pop()
                if pos == a:
                    title = heading
                parents.append((level, heading))
            index += 1
        context = parents[:-1] if title else parents
        slug = "part" if shared else _slug(title or (context[-1][1] if context else ""))
        name = f"{Path(path).stem}-{number:04d}-{slug}.md"
        child = posixpath.join(folder, name)
        check_split_path(child, config, replay=replay, shared=shared)
        if len(name.encode()) > 255:
            _invalid_path()
        if key(name) in occupied:
            block("DESTINATION_EXISTS")
        occupied.add(key(name))
        data = {**copied, "source": path, "part": number, "source_revision": rev}
        prefix = _frontmatter(data, newline)
        try:
            link_lines = set()
            if metadata(prefix, link_lines=link_lines) != (len(prefix), data) or link_lines:
                block("INVALID_FRONTMATTER")
        except EditError:
            block("INVALID_FRONTMATTER")
        if context:
            breadcrumb = f"Part {number} - {_slug(context[-1][1])}"
            prefix += f"# {breadcrumb}".encode() + newline * 2
            if key(breadcrumb) in headings:
                block("UNSAFE_REFERENCE")
        raw = prefix + original[start + a:start + b]
        if len(raw) > config.max_source_bytes:
            block("LIMIT_EXCEEDED")
        generated_size += len(raw)
        if generated_size > config.split_scan_max_total_bytes:
            raise EditError("SCAN_INCOMPLETE", "Generated children exceed the scan budget.")
        children[child] = raw
        entries.append({"path": child, "start_byte": start + a, "end_byte": start + b,
                        "prefix_bytes": len(prefix), "bytes": len(raw), "revision": revision(raw),
                        "above_target": len(raw) > target})
    if not published.issubset(children):
        raise EditError("STALE_PLAN", "The published paths differ from the plan.")
    hub_prefix = original[:start]
    if missing:
        try:
            hub_prefix, fields = _hub_frontmatter(hub_prefix, fields, missing, newline)
        except (EditError, StopIteration, yaml.YAMLError, ValueError):
            block("SPLIT_REFUSED")
    if hub_prefix.endswith(b"---"):
        hub_prefix += newline
    hub = _render_hub(path, hub_prefix, children, newline)
    try:
        if metadata(hub) != (len(hub_prefix), fields):
            block("INVALID_FRONTMATTER")
    except EditError:
        block("INVALID_FRONTMATTER")
    if len(hub) > config.max_source_bytes:
        block("LIMIT_EXCEEDED")
    if protected and any(classify(raw, protected) != tags for raw in (hub, *children.values())):
        block("SPLIT_REFUSED")
    hidden_paths = set()

    def inspect(rel, raw):
        if hidden(classify(raw, protected), excluded):
            hidden_paths.add(rel)

    try:
        digest, findings, issues = scan(config, path, original, children, hub, source, entries,
                                        published=published, inspect=inspect if excluded else None)
        for issue in issues:
            block(issue)
    except EditError as error:
        if error.code != "SCAN_INCOMPLETE":
            raise
        digest, findings = None, []
        block(error.code)
    manifest = {"version": version, "path": path, "revision": rev,
                "max_bytes": target, "grammar": "basic-v1", "children": entries,
                "hub_revision": revision(hub), "hub_bytes": len(hub), "copied_fields": list(copied),
                "scan_digest": digest, "blockers": blockers}
    if version == 1:
        manifest["destination_folder"] = folder
    else:
        manifest["shared"] = shared
    if version == TAG_VERSION:
        manifest.update(renderer=TAG_RENDERER, propagation=sorted(tags))
    plan_id = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return SplitPlan(path, rev, original, hub, children, plan_id, manifest, blockers, findings,
                     len(hub_prefix), hidden_paths)


def check_restore(config, path, original, children, *, hub=b"", ranges=()):
    """Check surviving references before removing verified transaction children."""
    source = parse_note(original, source=True)[0]
    _, _, blockers = scan(config, path, original, children, hub, source, ranges, restoring=True)
    if blockers:
        raise EditError(blockers[0], "Cannot safely restore the original and remove split children.")


def public_plan_id(config, plan):
    if not config.active.token:
        return plan.plan_id
    return hashlib.sha256((config.active.token + plan.plan_id).encode()).hexdigest()


def plan_note_split(config, path, max_bytes=None, cursor=None):
    try:
        plan = build_plan(config, path, max_bytes)
    except EditError:
        if cursor is not None:
            raise EditError("STALE_PLAN", "Cannot reproduce this plan. Start a new plan.") from None
        raise
    return plan_page(replace(plan, plan_id=public_plan_id(config, plan)), cursor, config.max_read_response_bytes)


def plan_page(plan, cursor, budget, *, handle=None, undo_available=None, shared=True):
    manifest = plan.manifest
    plan_id = handle or plan.plan_id
    scope = plan_id[:24] if handle else plan_id
    index = 0
    if cursor is not None:
        match = isinstance(cursor, str) and re.fullmatch(r"split2-([0-9a-f]{24}|[0-9a-f]{64})-([1-9][0-9]{0,18})", cursor)
        if not match:
            raise EditError("INVALID_CURSOR", "Use a split plan cursor.")
        if match[1] != scope:
            raise EditError("STALE_PLAN", "The split plan changed. Start a new plan.")
        index = int(match[2])
    entries = manifest["children"]
    total = len(entries) + len(plan.findings)
    if cursor is not None and index >= total:
        raise EditError("INVALID_CURSOR", "The split position is outside this plan.")
    page = {"kind": "note_split_plan", "version": 1, "plan_id": plan_id,
            "resolved_path": plan.path, "revision": wire_revision(plan.revision), "max_bytes": manifest["max_bytes"],
            "applicable": not plan.blockers, "blockers": plan.blockers, "hub_bytes": len(plan.hub),
            "hub_revision": wire_revision(manifest["hub_revision"]), "copied_fields": manifest["copied_fields"],
            "child_count": len(entries), "finding_count": len(plan.findings),
            "children": [], "findings": [], "next_cursor": None}
    if handle is not None and shared:
        entries = [{"filename": posixpath.basename(item["path"])} for item in entries]
        page = {key: value for key, value in page.items()
                if key not in {"version", "hub_bytes", "hub_revision", "copied_fields", "finding_count"}}
        page["undo_available"] = undo_available
    else:
        entries = [{**item, "revision": wire_revision(item["revision"])} for item in entries]
    if not index:
        # A later finding can be much larger than a child descriptor.
        for i in range(1, total):
            field = "children" if i < len(entries) else "findings"
            item = entries[i] if i < len(entries) else plan.findings[i - len(entries)]
            following = f"split2-{scope}-{i+1}" if i+1 < total else None
            if not fits({**page, field: [item], "next_cursor": following}, budget):
                raise EditError("INVALID_PAGE_BUDGET", "Increase the server response limit to display this plan.")
    while index < total:
        bucket = page["children"] if index < len(entries) else page["findings"]
        bucket.append(entries[index] if index < len(entries) else plan.findings[index - len(entries)])
        previous = page["next_cursor"]
        page["next_cursor"] = f"split2-{scope}-{index + 1}" if index + 1 < total else None
        if not fits(page, budget):
            bucket.pop()
            if not previous:
                raise EditError("INVALID_PAGE_BUDGET", "Increase the server response limit to display this plan.")
            page["next_cursor"] = previous
            break
        index += 1
    if not fits(page, budget):
        raise EditError("INVALID_PAGE_BUDGET", "Increase the server response limit to display this plan.")
    preview = plan.hub[plan.hub_prefix_bytes:][:512].decode(errors="ignore")
    if fits({**page, "hub_preview": preview}, budget):
        page["hub_preview"] = preview
    return page
