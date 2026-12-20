import pytest

from some_vault_some_mcp.core import note_patch
from some_vault_some_mcp.core.note_patch import patch_spans
from some_vault_some_mcp.core.note_source import EditError


def apply_spans(body, spans):
    for start, end, replacement in reversed(spans):
        body = body[:start] + replacement + body[end:]
    return body


@pytest.mark.parametrize("newline", [b"\n", b"\r\n"])
@pytest.mark.parametrize("terminated", [False, True])
def test_patch_progress_and_decisions(newline, terminated):
    body = newline.join([b"# Roadmap", b"## Progress", b"- [ ] Design database", b"## Decisions"])
    if terminated:
        body += newline
    patch = "@@\n ## Progress\n-- [ ] Design database\n+- [x] Design database\n@@\n ## Decisions\n+- Use PostgreSQL"

    spans = patch_spans(body, patch.replace("\n", "\r\n"), newline)
    expected = newline.join([b"# Roadmap", b"## Progress", b"- [x] Design database", b"## Decisions", b"- Use PostgreSQL"])
    assert apply_spans(body, spans) == expected + (newline if terminated else b"")


@pytest.mark.parametrize(
    ("body", "patch", "expected"),
    [
        (b"A\n", "@@\n A\n+\n", b"A\n\n"),
        (b"A\n", "@@\n-A\n+\n", b"\n"),
        (b"A", "@@\n A\n+next", b"A\nnext"),
        (b"A\nB", "@@\n-B", b"A\n"),
        (b"A\nB\n", "@@\n-B", b"A\n"),
        (b"A", "@@\n-A", b""),
        (b"\n", "@@\n \n+next", b"\nnext\n"),
        (b"A\nZ", "@@\n-A\n+", b"\nZ"),
        (b"\tA \n++\n--\n", "@@\n \tA \n-++\n---\n++++ file\n+@@", b"\tA \n+++ file\n@@\n"),
        ("a\u2028b\n".encode(), "@@\n-a\u2028b\n+ᚠ", "ᚠ\n".encode()),
    ],
)
def test_line_payloads_and_eof(body, patch, expected):
    assert apply_spans(body, patch_spans(body, patch, b"\n")) == expected


def test_out_of_order_adjacent_hunks_return_exact_byte_offsets():
    body = "é\r\nα\r\nβ".encode()
    spans = patch_spans(body, "@@\n-β\n+B\n@@\n-α\n+A", b"\r\n")
    assert spans == [(4, 8, b"A\r\n"), (8, 10, b"B")]


@pytest.mark.parametrize(
    ("body", "patch", "code", "hunk"),
    [
        (b"A", "", "INVALID_PATCH", 1),
        (b"A", "--- a\n+++ b\n@@\n-A\n+B", "INVALID_PATCH", 1),
        (b"A", "@@ -1 +1 @@\n-A\n+B", "INVALID_PATCH", 1),
        (b"A", "@@\n-A\n+B\n\n", "INVALID_PATCH", 1),
        (b"A", "@@\n-A\n+B\r", "INVALID_PATCH", 1),
        (b"A", "@@\n-A\n+B\rX\n", "INVALID_PATCH", 1),
        (b"A", "@@\n\\ No newline at end of file", "INVALID_PATCH", 1),
        (b"A", "@@\n+A", "INVALID_PATCH", 1),
        (b"A", "@@\n A", "INVALID_PATCH", 1),
        (b"A", "@@\n-A\n+A", "INVALID_PATCH", 1),
        (b"A", "@@\n A\n+\n", "INVALID_PATCH", 1),
        (b"A", "@@\n-A\n+\n", "INVALID_PATCH", 1),
        (b"A", "@@\n-A\n+B\n@@", "INVALID_PATCH", 2),
        (b"", "@@\n \n+B", "NO_MATCH", 1),
        (b"BA\n", "@@\n-A\n+B", "NO_MATCH", 1),
        (b"A\n", "@@\n- ", "NO_MATCH", 1),
        (b"A\n", "@@\n A\n-\n+B", "NO_MATCH", 1),
        (b"A\nA", "@@\n-A\n+B", "AMBIGUOUS_MATCH", 1),
        (b"A\nA\nA\n", "@@\n A\n-A\n+B", "AMBIGUOUS_MATCH", 1),
        (b"A\nB\nC", "@@\n B\n-C\n+D\n@@\n-A\n+Z\n B", "OVERLAP", 2),
        (b"A\nB", "@@\n-A\n+Z\n@@\n-C\n+D", "NO_MATCH", 2),
    ],
)
def test_patch_reports_failing_hunk(body, patch, code, hunk):
    with pytest.raises(EditError) as exc:
        patch_spans(body, patch, b"\n")
    assert exc.value.code == code
    assert exc.value.extras["hunk"] == hunk


def test_hunk_count_limit(monkeypatch):
    monkeypatch.setattr(note_patch, "MAX_PATCH_HUNKS", 1)
    with pytest.raises(EditError) as exc:
        patch_spans(b"A\nB", "@@\n-A\n+Z\n@@\n-B\n+C", b"\n")
    assert exc.value.code == "LIMIT_EXCEEDED"
    assert exc.value.extras["hunk"] == 2


def test_scan_work_limit(monkeypatch):
    monkeypatch.setattr(note_patch, "MAX_PATCH_SCAN_BYTES", 7)
    with pytest.raises(EditError) as exc:
        patch_spans(b"A\nB", "@@\n-A\n+Z\n@@\n-B\n+C", b"\n")
    assert exc.value.code == "LIMIT_EXCEEDED"
    assert exc.value.extras["hunk"] == 2


def test_replacement_size_limit(monkeypatch):
    monkeypatch.setattr(note_patch, "MAX_SOURCE", 4)
    with pytest.raises(EditError) as exc:
        patch_spans(b"A\nB", "@@\n-A\n+ZZ\n@@\n-B\n+CC", b"\n")
    assert exc.value.code == "LIMIT_EXCEEDED"
    assert exc.value.extras["hunk"] == 2
