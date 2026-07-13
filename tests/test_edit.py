"""Phase 8 — edit_file_range splice correctness and atomic-write safety.

Covers SPEC.md "edit_file_range": byte-for-byte splice, line accounting, the
inclusion of to_line's terminator in the replaced span, and that a failed write
leaves the original file intact (atomic write).
"""

from __future__ import annotations

import pytest

import file_ops
from file_ops import ContextReadError, edit_file_range


def _read(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def test_single_line_replace(lf_file):
    resp = edit_file_range(lf_file, new_content="BRAVO\n", from_line=2, to_line=2)
    assert resp["replaced_lines"] == 1
    assert resp["new_lines"] == 1
    assert resp["new_total_lines"] == 5
    assert _read(lf_file) == b"alpha\nBRAVO\ncharlie\ndelta\nepsilon\n"


def test_multi_line_replace_changes_line_counts(lf_file):
    # Replace lines 2-4 (3 lines) with 2 lines.
    resp = edit_file_range(
        lf_file, new_content="X\nY\n", from_line=2, to_line=4
    )
    assert resp["replaced_lines"] == 3
    assert resp["new_lines"] == 2
    assert resp["new_total_lines"] == 4
    assert _read(lf_file) == b"alpha\nX\nY\nepsilon\n"


def test_replaced_span_includes_terminator(lf_file):
    # Replacing the last line with content lacking a trailing newline removes
    # the file's final newline (terminator was part of the span).
    resp = edit_file_range(
        lf_file, new_content="LAST", from_line=5, to_line=5
    )
    assert resp["replaced_lines"] == 1
    assert _read(lf_file) == b"alpha\nbravo\ncharlie\ndelta\nLAST"
    assert resp["new_total_lines"] == 5


def test_anchor_addressed_edit(lf_file):
    # Single-anchor span (no to_anchor) replaces just the matched line.
    resp = edit_file_range(lf_file, new_content="NEW\n", from_anchor="charlie")
    assert resp["from_line"] == 3
    assert resp["to_line"] == 3
    assert resp["replaced_lines"] == 1
    assert _read(lf_file) == b"alpha\nbravo\nNEW\ndelta\nepsilon\n"


def test_byte_for_byte_no_normalization(crlf_file):
    # new_content with LF is written exactly; the tool does not convert to CRLF.
    edit_file_range(crlf_file, new_content="two-lf\n", from_line=2, to_line=2)
    assert _read(crlf_file) == b"one\r\ntwo-lf\nthree\r\n"


def test_failed_write_leaves_original_intact(lf_file, monkeypatch):
    original = _read(lf_file)

    def boom(_path, _data):
        raise ContextReadError("WRITE_ERROR", "simulated disk failure")

    monkeypatch.setattr(file_ops, "atomic_write", boom)
    with pytest.raises(ContextReadError) as exc:
        edit_file_range(lf_file, new_content="WONT\n", from_line=1, to_line=1)
    assert exc.value.code == "WRITE_ERROR"
    # The original file must be untouched.
    assert _read(lf_file) == original
