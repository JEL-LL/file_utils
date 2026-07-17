"""Tests for the ``strip_conflict_markers`` tool (file_ops.strip_conflict_markers).

Covers:
- Basic conflict stripping (single conflict, multiple conflicts)
- No-op when no markers present (file not rewritten)
- CRLF line endings preserved
- Unbalanced markers produce warnings
- Marker-only file (all lines are markers)
- Markers with branch-name suffixes
- Empty file
- FILE_NOT_FOUND error
"""

from __future__ import annotations

import os

import pytest

import file_ops


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_conflict_file(write_bytes, *, crlf: bool = False) -> str:
    """Create a file with a single standard two-way conflict block."""
    nl = b"\r\n" if crlf else b"\n"
    lines = [
        b"line 1",
        b"line 2",
        b"<<<<<<< HEAD",
        b"ours content A",
        b"ours content B",
        b"=======",
        b"theirs content A",
        b"theirs content B",
        b">>>>>>> feature-branch",
        b"line 3",
        b"line 4",
        b"",  # trailing newline via join
    ]
    data = nl.join(lines)
    return write_bytes(data, "conflict.txt")


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestBasicStripping:
    """Single conflict block, LF endings."""

    def test_single_conflict_stripped(self, write_bytes):
        path = _make_conflict_file(write_bytes)
        result = file_ops.strip_conflict_markers(path, project_root=os.path.dirname(path))

        assert result["success"] is True
        assert result["conflicts_resolved"] == 1
        assert result["marker_lines"]["<<<<<<<"] == [3]
        assert result["marker_lines"]["======="] == [6]
        assert result["marker_lines"][">>>>>>>"] == [9]
        # Original: 11 lines (line1, line2, <<<<, ours A, ours B, ====, theirs A, theirs B, >>>>, line3, line4)
        # The trailing empty string from join creates a trailing newline, not an extra line.
        assert result["original_total_lines"] == 11
        # After stripping 3 marker lines: 8 lines remain
        assert result["new_total_lines"] == 8
        # No warnings for balanced markers
        assert "warnings" not in result

    def test_file_content_after_strip(self, write_bytes):
        path = _make_conflict_file(write_bytes)
        file_ops.strip_conflict_markers(path, project_root=os.path.dirname(path))

        with open(path, "rb") as f:
            content = f.read()

        # Both sides should be kept, markers removed
        assert b"ours content A" in content
        assert b"ours content B" in content
        assert b"theirs content A" in content
        assert b"theirs content B" in content
        assert b"<<<<<<<" not in content
        assert b"=======" not in content
        assert b">>>>>>>" not in content
        assert b"line 1" in content
        assert b"line 3" in content


class TestMultipleConflicts:
    """File with more than one conflict block."""

    def test_two_conflicts(self, write_bytes):
        data = (
            b"header\n"
            b"<<<<<<< HEAD\n"
            b"ours 1\n"
            b"=======\n"
            b"theirs 1\n"
            b">>>>>>> branch-a\n"
            b"middle\n"
            b"<<<<<<< HEAD\n"
            b"ours 2\n"
            b"=======\n"
            b"theirs 2\n"
            b">>>>>>> branch-b\n"
            b"footer\n"
        )
        path = write_bytes(data, "two_conflicts.txt")
        result = file_ops.strip_conflict_markers(path, project_root=os.path.dirname(path))

        assert result["conflicts_resolved"] == 2
        assert result["marker_lines"]["<<<<<<<"] == [2, 8]
        assert result["marker_lines"]["======="] == [4, 10]
        assert result["marker_lines"][">>>>>>>"] == [6, 12]
        assert result["original_total_lines"] == 13
        # 13 - 6 markers = 7 lines
        assert result["new_total_lines"] == 7
        assert "warnings" not in result


class TestNoConflicts:
    """File with no conflict markers — should be a no-op."""

    def test_no_markers_no_rewrite(self, write_bytes, tmp_path):
        data = b"just a normal file\nwith no conflicts\n"
        path = write_bytes(data, "clean.txt")
        mtime_before = os.path.getmtime(path)

        result = file_ops.strip_conflict_markers(path, project_root=os.path.dirname(path))

        assert result["success"] is True
        assert result["conflicts_resolved"] == 0
        assert result["marker_lines"]["<<<<<<<"] == []
        assert result["marker_lines"]["======="] == []
        assert result["marker_lines"][">>>>>>>"] == []
        assert result["original_total_lines"] == result["new_total_lines"]

        # File should not have been rewritten (mtime unchanged).
        mtime_after = os.path.getmtime(path)
        assert mtime_before == mtime_after


class TestCRLF:
    """CRLF line endings should be preserved."""

    def test_crlf_preserved(self, write_bytes):
        path = _make_conflict_file(write_bytes, crlf=True)
        file_ops.strip_conflict_markers(path, project_root=os.path.dirname(path))

        with open(path, "rb") as f:
            content = f.read()

        # CRLF should still be present in the output
        assert b"\r\n" in content
        # Markers should be gone
        assert b"<<<<<<<" not in content
        assert b"=======" not in content
        assert b">>>>>>>" not in content


class TestUnbalancedMarkers:
    """Unbalanced markers should produce warnings."""

    def test_missing_close_marker(self, write_bytes):
        data = (
            b"<<<<<<< HEAD\n"
            b"ours\n"
            b"=======\n"
            b"theirs\n"
            # Missing >>>>>>> marker
        )
        path = write_bytes(data, "unbalanced.txt")
        result = file_ops.strip_conflict_markers(path, project_root=os.path.dirname(path))

        assert result["conflicts_resolved"] == 1
        assert result["marker_lines"]["<<<<<<<"] == [1]
        assert result["marker_lines"]["======="] == [3]
        assert result["marker_lines"][">>>>>>>"] == []
        assert "warnings" in result
        assert any("Unbalanced" in w for w in result["warnings"])

    def test_extra_separator(self, write_bytes):
        data = (
            b"<<<<<<< HEAD\n"
            b"ours\n"
            b"=======\n"
            b"theirs\n"
            b"=======\n"
            b">>>>>>> branch\n"
        )
        path = write_bytes(data, "extra_sep.txt")
        result = file_ops.strip_conflict_markers(path, project_root=os.path.dirname(path))

        assert result["conflicts_resolved"] == 1
        assert len(result["marker_lines"]["======="]) == 2
        assert "warnings" in result
        assert any("Unbalanced" in w for w in result["warnings"])


class TestMarkerOnlyFile:
    """A file consisting entirely of conflict markers."""

    def test_all_markers(self, write_bytes):
        data = (
            b"<<<<<<< HEAD\n"
            b"=======\n"
            b">>>>>>> branch\n"
        )
        path = write_bytes(data, "markers_only.txt")
        result = file_ops.strip_conflict_markers(path, project_root=os.path.dirname(path))

        assert result["conflicts_resolved"] == 1
        assert result["new_total_lines"] == 0

        with open(path, "rb") as f:
            assert f.read() == b""


class TestEmptyFile:
    """An empty file should be a no-op."""

    def test_empty_file(self, write_bytes):
        path = write_bytes(b"", "empty.txt")
        result = file_ops.strip_conflict_markers(path, project_root=os.path.dirname(path))

        assert result["success"] is True
        assert result["conflicts_resolved"] == 0
        assert result["original_total_lines"] == 0
        assert result["new_total_lines"] == 0


class TestMarkerWithSuffix:
    """Markers with branch-name suffixes should still be detected."""

    def test_long_branch_name(self, write_bytes):
        data = (
            b"before\n"
            b"<<<<<<< HEAD\n"
            b"ours\n"
            b"=======\n"
            b"theirs\n"
            b">>>>>>> feature/very-long-branch-name-with-slashes\n"
            b"after\n"
        )
        path = write_bytes(data, "long_branch.txt")
        result = file_ops.strip_conflict_markers(path, project_root=os.path.dirname(path))

        assert result["conflicts_resolved"] == 1
        assert result["new_total_lines"] == 4  # before, ours, theirs, after


class TestFileNotFound:
    """Non-existent file should raise FILE_NOT_FOUND."""

    def test_missing_file(self, tmp_path):
        with pytest.raises(file_ops.ContextReadError) as exc_info:
            file_ops.strip_conflict_markers(
                str(tmp_path / "nonexistent.txt"),
                project_root=str(tmp_path),
            )
        assert exc_info.value.code == "FILE_NOT_FOUND"


class TestPartialMarkerLines:
    """Lines that contain marker characters but don't start with them."""

    def test_markers_in_middle_of_line_not_stripped(self, write_bytes):
        data = (
            b"This line has <<<<<<< in the middle\n"
            b"And this has ======= too\n"
            b"Plus >>>>>>> here\n"
        )
        path = write_bytes(data, "partial.txt")
        result = file_ops.strip_conflict_markers(path, project_root=os.path.dirname(path))

        assert result["conflicts_resolved"] == 0
        # File should be unchanged
        with open(path, "rb") as f:
            assert f.read() == data
