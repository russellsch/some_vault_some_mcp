import pytest

from some_vault_some_mcp.core.note_source import EditError
from some_vault_some_mcp.core.privacy import MAX_SCAN_BYTES, classify, hidden, require_unchanged


PROTECTED = frozenset({"private", "café", "strasse"})


@pytest.mark.parametrize(("text", "expected"), [
    ("---\ntags: work, Private\n---\n", {"private"}),
    ("---\ntags: [work]\nTag: '#Private/Medical'\n---\n", {"private/medical"}),
    ("---\ntags: []\n---\n#privateer", set()),
    ("# Title (#PrIvAtE/Medical) (#CAFÉ) #Straße", {"private/medical", "café", "strasse"}),
    ("---\ntags: [CAFÉ]\n---\n#Cafe\u0301", {"café"}),
    ("text#private /#private #privateer #unrelated//sub", set()),
    ("``(#private) ` x `` then (#private/other)", {"private/other"}),
    ("[[Old!#private]] [[New#private]] [details](#private) ![image](#private)", set()),
    ("[[Plan|#private/wiki]] ![[Plan|#private/embed]] [#private/link](#plan)", {
        "private/wiki", "private/embed", "private/link",
    }),
    ("[![`#private` #private/alt](#private)](#private)", {"private/alt"}),
    ("[label `]` #private](#goal) [[Plan|`#café`]]", {"private"}),
    ("[reference][id]\n\n[id]: <#private>", set()),
    ("` unmatched and #private", {"private"}),
    ("[incomplete](\n\n(#private)", {"private"}),
    ("[[incomplete\n(#private)", {"private"}),
    ("---\ntitle: Unrelated\n---\n```markdown\n#private\n```\n#public", set()),
])
def test_classify_protected_tags(text, expected):
    assert classify(text.encode(), PROTECTED) == expected


@pytest.mark.parametrize("newline", ["\n", "\r\n", "\r"])
def test_classify_bom_and_fence_boundaries(newline):
    note = newline.join([
        "\ufeff---", "Tag: '#Café'", "---",
        "```md", "#private/hidden", "```", "(#private/visible)",
    ])
    assert classify(note.encode(), PROTECTED) == {"café", "private/visible"}


@pytest.mark.parametrize("text", [
    b"---\ntags: [private\n---\n",
    b"---\ntags: private\n",
    b"---\ntags: private\ntags: public\n---\n",
    b"---\nextra: {key: yes, key: no}\n---\n",
    b"---\ntags: #private\n---\n",
    b"---\ntags: [null]\n---\n",
    b"---\ntags: false\n---\n",
    b"---\ntags: [private/invalid/]\n---\n",
    b"---\ntags: [work, 12]\n---\n",
    b"---\ntags: ''\n---\n",
    b"---\ntags: private,\n---\n",
    b"---\ntags: &alias [*alias]\n---\n",
    b"#private//medical",
    b"end with #private/",
    b"\xff",
    b"plain\x00text",
])
def test_indeterminate_classification(text):
    tags = classify(text, PROTECTED)
    assert tags is None
    assert hidden(tags, PROTECTED)
    assert not hidden(tags, frozenset())


def test_oversized_note_is_not_partially_classified():
    assert classify(b"x" * (MAX_SCAN_BYTES + 1), PROTECTED) is None


def test_visibility_matches_whole_names_and_descendants():
    tags = frozenset({"private/medical", "privateer", "café"})
    assert hidden(tags, frozenset({"private"}))
    assert hidden(tags, frozenset({"private/medical"}))
    assert not hidden(tags, frozenset({"private/finance"}))
    assert not hidden(tags, frozenset({"priv"}))


@pytest.mark.parametrize(("before", "after"), [
    (None, b"#private"),
    (b"#private/medical", b"#private/finance"),
    (b"tag #private", b"tag `#private`"),
    (b"```\n#private\n```", b"#private"),
    (b"valid", b"---\ntags: #private\n---\n"),
    (b"\xff", b"\xff"),
])
def test_write_refuses_changed_or_uncertain_classification(before, after):
    with pytest.raises(EditError) as caught:
        require_unchanged(before, after, PROTECTED)
    assert caught.value.code == "PRIVACY_REFUSED"
    assert not caught.value.extras


def test_write_accepts_unchanged_classification():
    require_unchanged(b"#Private/Medical", b"---\ntag: private/medical\n---\nNew text", PROTECTED)
    require_unchanged(b"[[Old!#private]]", b"[[New#private]]", PROTECTED)
    require_unchanged(None, b"public", PROTECTED)
    require_unchanged(None, b"\xff", frozenset())
