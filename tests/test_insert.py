"""Phase 8 — insert_at positioning and validation.

Covers SPEC.md "insert_at": before/after positioning, the target line never
being removed, inserted_at_line math, and INVALID_PARAMETERS for a bad position
or both/neither target selector.
"""

from __future__ import annotations

import pytest

from file_ops import ContextReadError, insert_at


def _read(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def test_insert_after_default(lf_file):
    resp = insert_at(lf_file, new_content="INS\n", line_number=2)
    assert resp["position"] == "after"
    assert resp["target_line"] == 2
    assert resp["inserted_at_line"] == 3
    assert resp["new_lines_inserted"] == 1
    assert resp["new_total_lines"] == 6
    # Target line (bravo) is preserved; INS lands after it.
    assert _read(lf_file) == b"alpha\nbravo\nINS\ncharlie\ndelta\nepsilon\n"


def test_insert_before(lf_file):
    resp = insert_at(lf_file, new_content="INS\n", line_number=2, position="before")
    assert resp["position"] == "before"
    assert resp["target_line"] == 2
    assert resp["inserted_at_line"] == 2
    assert _read(lf_file) == b"alpha\nINS\nbravo\ncharlie\ndelta\nepsilon\n"


def test_insert_by_anchor(lf_file):
    resp = insert_at(lf_file, new_content="INS\n", anchor="charlie", position="before")
    assert resp["target_line"] == 3
    assert resp["inserted_at_line"] == 3
    assert _read(lf_file) == b"alpha\nbravo\nINS\ncharlie\ndelta\nepsilon\n"


def test_insert_after_negative_line(lf_file):
    # line_number=-1 -> last line (5); after -> appended at line 6.
    resp = insert_at(lf_file, new_content="END\n", line_number=-1, position="after")
    assert resp["target_line"] == 5
    assert resp["inserted_at_line"] == 6
    assert _read(lf_file) == b"alpha\nbravo\ncharlie\ndelta\nepsilon\nEND\n"


def test_multi_line_insert_count(lf_file):
    resp = insert_at(lf_file, new_content="a\nb\nc\n", line_number=1)
    assert resp["new_lines_inserted"] == 3
    assert resp["new_total_lines"] == 8


def test_bad_position_invalid_parameters(lf_file):
    with pytest.raises(ContextReadError) as exc:
        insert_at(lf_file, new_content="X\n", line_number=1, position="middle")
    assert exc.value.code == "INVALID_PARAMETERS"


def test_both_selectors_invalid_parameters(lf_file):
    with pytest.raises(ContextReadError) as exc:
        insert_at(lf_file, new_content="X\n", line_number=1, anchor="alpha")
    assert exc.value.code == "INVALID_PARAMETERS"


def test_neither_selector_invalid_parameters(lf_file):
    with pytest.raises(ContextReadError) as exc:
        insert_at(lf_file, new_content="X\n")
    assert exc.value.code == "INVALID_PARAMETERS"


def test_hash_guard_on_target_line(lf_file):
    # Wrong hash for the target line is rejected.
    with pytest.raises(ContextReadError) as exc:
        insert_at(
            lf_file,
            new_content="X\n",
            line_number=2,
            expected_content_hash="deadbeef",
        )
    assert exc.value.code == "HASH_MISMATCH"
