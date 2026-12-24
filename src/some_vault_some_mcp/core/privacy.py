"""Classify protected tags from a complete Markdown revision."""

import re
import unicodedata

from markdown_it import MarkdownIt
from markdown_it.rules_inline import autolink, backtick, image, link

from .note_source import MAX_SOURCE, EditError
from .split_references import _wiki, metadata

MAX_SCAN_BYTES = MAX_SOURCE


def _name_character(char: str) -> bool:
    return char in "_-/" or char.isalpha() or char.isdigit() or unicodedata.category(char).startswith("M")


def _fold(name: str) -> str:
    return unicodedata.normalize("NFC", unicodedata.normalize("NFC", name).casefold())


def normalize_tag(name: str) -> str:
    """Validate and normalize a bare tag name."""
    if (not isinstance(name, str) or not all(name.split("/"))
            or not all(map(_name_character, name))):
        raise ValueError("Invalid tag name")
    return _fold(name)


def _matches(name: str, excluded: frozenset[str]) -> bool:
    return name in excluded or any(name.startswith(parent + "/") for parent in excluded)


def hidden(tags: frozenset[str] | None, excluded: frozenset[str]) -> bool:
    return bool(excluded) and (tags is None or any(_matches(tag, excluded) for tag in tags))


def _capture(rule):
    def parse(state, silent):
        start, before = state.pos, len(state.tokens)
        if not rule(state, silent):
            return False
        # An unmatched backtick run is consumed as literal prose.
        if silent or len(state.tokens) == before:
            return True
        token = state.tokens[-1]
        end = state.pos
        if rule is _wiki:
            divider = state.src.find("|", start, end)
            if divider != -1:
                token.meta["label_start"] = divider + 1
                token.children = []
                state.md.inline.parse(state.src[divider + 1:end - 2], state.md, state.env, token.children)
                end = divider + 1
        elif rule is link:
            start = state.md.helpers.parseLinkLabel(state, start, True)
            if not 0 <= start < end:
                raise ValueError("Cannot determine the link label boundary")
        elif rule is image:
            token.meta["label_start"] = start + 2
            start += 2 + len(token.content)
        token.meta["privacy_skip"] = (start, end)
        return True
    return parse


_PARSER = MarkdownIt("commonmark")
_PARSER.inline.ruler.before("link", "wikilink", _capture(_wiki))
for _name, _rule in (("backticks", backtick), ("link", link), ("image", image), ("autolink", autolink)):
    _PARSER.inline.ruler.at(_name, _capture(_rule))


def _ranges(tokens, offset=0):
    for token in tokens or ():
        if "privacy_skip" in token.meta:
            start, end = token.meta["privacy_skip"]
            yield offset + start, offset + end
        if "label_start" in token.meta:
            yield from _ranges(token.children, offset + token.meta["label_start"])


def _visible_text(body: str):
    for token in _PARSER.parse(body):
        if token.map is not None and token.level >= _PARSER.options["maxNesting"] - 1:
            raise ValueError("Markdown nesting limit exceeded")
        if token.type == "inline":
            cursor = 0
            for start, end in sorted(_ranges(token.children)):
                if start > cursor:
                    yield token.content[cursor:start]
                cursor = max(cursor, end)
            yield token.content[cursor:]
        elif token.type == "html_block":
            yield token.content


def _inline_tags(text: str, protected: frozenset[str]):
    for match in re.finditer("#", text):
        start = match.start()
        if start and _name_character(text[start - 1]):
            continue
        end = start + 1
        while end < len(text) and _name_character(text[end]):
            end += 1
        parts = text[start + 1:end].split("/")
        name = _fold("/".join(filter(None, parts)))
        if name and _matches(name, protected):
            if "" in parts:
                raise ValueError("Ambiguous inline tag")
            yield name


def classify(raw: bytes, protected: frozenset[str]) -> frozenset[str] | None:
    """Return full protected tag names, or None when classification is uncertain."""
    if not protected:
        return frozenset()
    if len(raw) > MAX_SCAN_BYTES:
        return None
    try:
        text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        if "\0" in text:
            return None
        normalized = text.encode()
        start, data = metadata(normalized)
        tags = set()
        for key, values in data.items():
            if key.casefold() not in {"tags", "tag"}:
                continue
            if isinstance(values, str):
                values = values.split(",")
            if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
                return None
            for value in values:
                name = normalize_tag(value.strip().removeprefix("#"))
                if _matches(name, protected):
                    tags.add(name)
        body = normalized[start:].decode()
        if "#" in body:
            for prose in _visible_text(body):
                tags.update(_inline_tags(prose, protected))
        return frozenset(tags)
    except (EditError, ValueError, RecursionError, RuntimeError):
        return None


def require_unchanged(before: bytes | None, after: bytes, protected: frozenset[str]) -> None:
    if protected:
        original = frozenset() if before is None else classify(before, protected)
        if original is None or original != classify(after, protected):
            raise EditError("PRIVACY_REFUSED", "Cannot verify that the change preserves protected classifications.")
