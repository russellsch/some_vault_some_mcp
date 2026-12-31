"""Plan link changes for local and journaled moves before publication."""

import os
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import yaml

from some_vault_some_mcp.core.atomic_write import _key as _lock_key
from some_vault_some_mcp.core.frontmatter import extract_aliases
from some_vault_some_mcp.core.note_source import EditError, body_offset
from some_vault_some_mcp.core.split_references import _Candidates, _PARSER, hub_target, metadata
from some_vault_some_mcp.core.wikilinks import build_alias_map, iter_wikilinks, resolve_wikilink


@dataclass(frozen=True)
class ScannedNote:
    path: str
    raw: bytes
    identity: tuple[int, ...]

    @property
    def file_key(self):
        return self.identity[:2] if self.identity[1] else _lock_key(self.path)


def note_identity(info: os.stat_result, generation: int) -> tuple[int, ...]:
    # On Windows stat can report creation time and fstat change time as ctime.
    stamp = info.st_ctime_ns
    if os.name == "nt":
        stamp = getattr(info, "st_birthtime_ns", stamp)
    return info.st_dev, info.st_ino, stamp, info.st_mtime_ns, info.st_size, generation


def _check_yaml_links(view, rewritten, changes, target_name):
    raw = view.encode()
    boundary = body_offset(raw)
    if len(view[:changes[0][0]].encode()) >= boundary:
        return

    # An unquoted [[a, b]] can be a nested YAML list, not a string link.
    metadata(raw)
    metadata(rewritten.encode())
    header = raw[:boundary].decode()
    spans = [(token.start_mark.index, token.end_mark.index) for token in yaml.scan(header)
             if isinstance(token, yaml.tokens.ScalarToken) and "[[" in token.value and "]]" in token.value]
    if (not re.fullmatch(r"[\w ./-]+", target_name)
            or any(not any(lo <= start and stop <= hi for lo, hi in spans)
                   for start, stop in changes if start < len(header))
            or extract_aliases(view.replace("\r\n", "\n")) != extract_aliases(rewritten.replace("\r\n", "\n"))):
        raise ValueError("Cannot safely rewrite a frontmatter link. Update this referrer manually.")


_HUB_LINK = re.compile(r"(?m)^(?:\A\ufeff)?(?P<bullet>- )\[Part [1-9][0-9]*\]\((?P<target>[^\s()]+)\)\r?$")


def _hub_links(text):
    matches = list(_HUB_LINK.finditer(text))
    if not matches:
        return
    raw = text.encode()
    start = len(raw[:body_offset(raw)].decode())
    body = text[start:]
    lines = [0, *(item.end() for item in re.finditer(r"\r\n?|\n", body))]
    live = {start + lines[token.map[0]] for token in _PARSER.parse(body)
            if token.type == "inline" and any(item.type == "link_open" for item in token.children or ())}
    for match in matches:
        if match.start("bullet") in live:
            yield match


def plan_links(vault_path, scanned, old, new, failed, skipped):
    """Check the projected graph before committing any rename or link changes."""
    paths = sorted(scanned)
    if new != old and new in scanned:
        raise FileExistsError(f"Destination already exists: {new}")

    # Match the graph reader even when a note's body cannot safely be rewritten.
    contents = {rel: note.raw.decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n")
                for rel, note in scanned.items()}
    aliases = build_alias_map(paths, contents)
    contents[new] = contents.pop(old)
    projected = sorted(contents)
    after_aliases = build_alias_map(projected, contents)
    markdown_before, markdown_after = _Candidates(), _Candidates()
    for rel in paths:
        markdown_before.add(rel)
    for rel in projected:
        markdown_after.add(rel)
    # Like the resolver, strip .md before lowercasing (Greek final sigma).
    target_name = new[:-3]
    if any(rel != old and rel[:-3] == old[:-3] for rel in paths):
        raise ValueError("Ambiguous move source. Disable link updates or resolve the filename collision.")
    if (any(rel != old and rel[:-3].lower() == target_name.lower() for rel in paths)
            or resolve_wikilink(target_name, new, projected, after_aliases) != new):
        raise ValueError("Destination would make wikilinks ambiguous. Choose another name or disable link updates.")
    counts = Counter(note.file_key for note in scanned.values())
    if counts[scanned[old].file_key] > 1:
        raise ValueError("Another note path points to the move source. Disable link updates.")
    rewrites = {}
    # The destination must retain its post-rename identity until all other writes finish.
    for rel in sorted(paths, key=lambda path: path == old):
        note = scanned[rel]
        dest = new if rel == old else rel
        try:
            text = note.raw.decode()
        except UnicodeDecodeError:
            failed.append({"path": dest, "error": "Invalid UTF-8"})
            text = None
        # Bare CR is a line break, but character offsets must still match the original.
        view = re.sub(r"\r(?!\n)", "\n", text) if text is not None else contents[dest]
        wiki_changes = []
        alias_only = False
        expected_links = []
        for start, link in iter_wikilinks(view):
            expected_links.append(link)
            base = re.split(r"[#^]", link["target"], maxsplit=1)[0].rstrip()
            target = resolve_wikilink(base, rel, paths, aliases)
            if target is None:
                continue
            if target == old and resolve_wikilink(base, rel, paths) == old:
                if base != target_name:
                    wiki_changes.append((start, start + len(base)))
                    link["target"] = target_name + link["target"][len(base):]
                continue
            expected = new if target == old else target
            if resolve_wikilink(base, dest, projected, after_aliases) != expected:
                raise ValueError(f"Move would redirect a wikilink in '{rel}'. Choose another destination.")
            alias_only |= target == old

        if text is None:
            continue
        changes = [(start, stop, target_name) for start, stop in wiki_changes]
        try:
            for match in _hub_links(view):
                target = match["target"]
                base = re.split(r"[?#]", target, maxsplit=1)[0]
                if not base or re.match(r"^(?:[\w+.-]+:|/)", base):
                    continue
                before, _ = markdown_before.resolve(rel, "link", target)
                if not before:
                    continue
                expected = {new if path == old else path for path in before}
                projected_target = markdown_after.resolve(dest, "link", target)[0]
                if expected == projected_target and old not in before:
                    continue
                if len(expected) != 1 or len(before) != 1:
                    raise ValueError(f"Move would redirect a split hub link in '{rel}'.")
                target_path, = expected
                replacement = hub_target(dest, target_path)
                if markdown_after.resolve(dest, "link", replacement + target[len(base):])[0] != expected:
                    raise ValueError(f"Cannot safely rewrite the split hub link in '{rel}'.")
                if replacement != base:
                    start = match.start("target")
                    changes.append((start, start + len(base), replacement))
        except EditError as exc:
            failed.append({"path": dest, "error": str(exc)})
            continue
        if not changes:
            if alias_only:
                skipped.append(dest)
            continue
        if counts[note.file_key] > 1 or (Path(vault_path) / rel).is_symlink():
            raise ValueError(f"Cannot safely rewrite a shared note path: {rel}")
        pieces = []
        cursor = 0
        for start, stop, replacement in sorted(changes):
            pieces.extend((text[cursor:start], replacement))
            cursor = stop
        pieces.append(text[cursor:])
        rewritten = "".join(pieces)
        after = re.sub(r"\r(?!\n)", "\n", rewritten)
        if [link for _, link in iter_wikilinks(after)] != expected_links:
            raise ValueError(f"Move would change wikilink syntax in '{rel}'. Choose another destination.")
        try:
            if wiki_changes:
                _check_yaml_links(view, after, wiki_changes, target_name)
        except (ValueError, EditError, yaml.YAMLError) as exc:
            failed.append({"path": dest, "error": str(exc)})
            continue
        rewrites[rel] = rewritten.encode()
    return rewrites
