"""Phase 8 — path resolution, line counting, negative indexing, clamping.

Covers SPEC.md "Path Resolution" and "Line Numbering and Span Model".
"""

from __future__ import annotations

import os

import pytest

import file_ops
from file_ops import (
    ContextReadError,
    LineIndex,
    SessionState,
    resolve_line_endpoints,
    resolve_path,
    resolve_single_line,
)


# --------------------------------------------------------------------------- #
# Path resolution
# --------------------------------------------------------------------------- #


def test_absolute_path_used_as_is(write_bytes):
    p = write_bytes(b"x\n")
    session = SessionState()
    assert os.path.isabs(p)
    assert resolve_path(p, session=session) == os.path.abspath(p)


def test_relative_path_with_root(tmp_path, write_bytes):
    p = write_bytes(b"x\n", "rel.txt")
    session = SessionState()
    resolved = resolve_path("rel.txt", project_root=str(tmp_path), session=session)
    assert resolved == os.path.abspath(p)
    # Root is remembered for subsequent calls.
    assert session.project_root == str(tmp_path)


def test_relative_path_no_root_is_invalid_parameters():
    session = SessionState()
    with pytest.raises(ContextReadError) as exc:
        resolve_path("nope.txt", session=session)
    assert exc.value.code == "INVALID_PARAMETERS"


def test_missing_file_is_file_not_found(tmp_path):
    session = SessionState()
    missing = str(tmp_path / "does_not_exist.txt")
    with pytest.raises(ContextReadError) as exc:
        resolve_path(missing, session=session)
    assert exc.value.code == "FILE_NOT_FOUND"


def test_remembered_root_survives_later_calls(tmp_path, write_bytes):
    write_bytes(b"x\n", "a.txt")
    write_bytes(b"y\n", "b.txt")
    session = SessionState()
    resolve_path("a.txt", project_root=str(tmp_path), session=session)
    # No project_root on the second call; it should reuse the remembered one.
    resolved_b = resolve_path("b.txt", session=session)
    assert resolved_b == os.path.abspath(str(tmp_path / "b.txt"))


# --------------------------------------------------------------------------- #
# Line counting
# --------------------------------------------------------------------------- #


def test_foo_bar_is_two_lines():
    idx = LineIndex.from_bytes(b"foo\nbar")
    assert idx.line_count == 2


def test_trailing_newline_does_not_add_phantom_line():
    idx = LineIndex.from_bytes(b"foo\n")
    assert idx.line_count == 1


def test_empty_file_is_zero_lines():
    assert LineIndex.from_bytes(b"").line_count == 0


def test_crlf_lines_counted_correctly():
    idx = LineIndex.from_bytes(b"one\r\ntwo\r\nthree\r\n")
    assert idx.line_count == 3
    assert idx.dominant_newline == b"\r\n"


def test_dominant_newline_tie_prefers_lf():
    # One CRLF, one LF -> tie -> LF wins.
    idx = LineIndex.from_bytes(b"a\r\nb\nc")
    assert idx.crlf_count == 1
    assert idx.lf_only_count == 1
    assert idx.dominant_newline == b"\n"


# --------------------------------------------------------------------------- #
# Negative indexing
# --------------------------------------------------------------------------- #


def test_negative_one_is_last_line():
    f, t, warnings = resolve_line_endpoints(-1, -1, line_count=5)
    assert (f, t) == (5, 5)
    assert warnings == []


def test_mixed_positive_negative_endpoints():
    # from_line=2, to_line=-1 over 5 lines -> (2, 5)
    f, t, warnings = resolve_line_endpoints(2, -1, line_count=5)
    assert (f, t) == (2, 5)
    assert warnings == []


def test_last_n_lines_via_negative_pair():
    # last 3 lines of a 10-line file -> (8, 10)
    f, t, _ = resolve_line_endpoints(-3, -1, line_count=10)
    assert (f, t) == (8, 10)


# --------------------------------------------------------------------------- #
# Clamping & crossed range
# --------------------------------------------------------------------------- #


def test_high_endpoint_clamps_and_warns():
    f, t, warnings = resolve_line_endpoints(1, 9999, line_count=5)
    assert (f, t) == (1, 5)
    assert any("to_line clamped from 9999 to 5" in w for w in warnings)


def test_clamped_into_crossed_range_is_invalid_parameters():
    # from_line=5, to_line=-9999 -> to clamps to 1, crossing the range.
    with pytest.raises(ContextReadError) as exc:
        resolve_line_endpoints(5, -9999, line_count=5)
    assert exc.value.code == "INVALID_PARAMETERS"


def test_plain_crossed_range_is_invalid_parameters():
    with pytest.raises(ContextReadError) as exc:
        resolve_line_endpoints(4, 2, line_count=5)
    assert exc.value.code == "INVALID_PARAMETERS"


def test_empty_file_endpoints_invalid_parameters():
    with pytest.raises(ContextReadError) as exc:
        resolve_line_endpoints(1, 1, line_count=0)
    assert exc.value.code == "INVALID_PARAMETERS"


def test_resolve_single_line_negative_and_clamp():
    resolved, warnings = resolve_single_line(-1, line_count=5)
    assert resolved == 5
    assert warnings == []

    resolved, warnings = resolve_single_line(9999, line_count=5)
    assert resolved == 5
    assert any("clamped" in w for w in warnings)
