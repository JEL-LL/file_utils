"""Reproduction probes for a suspected read-hash vs. edit-hash inconsistency.

These tests exercise the exact round trip an agent performs: read a span (by
anchors and by line numbers), capture the returned ``content_hash``, then issue
an ``edit_file_range`` / ``insert_at`` with the *same* addressing plus that hash.
"""

from __future__ import annotations

import pytest

from file_ops import (
    ContextReadError,
    edit_file_range,
    insert_at,
    read_file_range,
)


def _read(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def test_anchor_roundtrip_same_anchors(write_bytes):
    raw = b"alpha\ndef foo():\n    x = 1\n    return x\nbeta\n"
    p = write_bytes(raw, "code.txt")
    read = read_file_range(p, from_anchor="def foo", to_anchor="return")
    h = read["content_hash"]
    # Edit with the exact same anchors + hash.
    resp = edit_file_range(
        p,
        new_content="def foo():\n    return 2\n",
        from_anchor="def foo",
        to_anchor="return",
        expected_content_hash=h,
    )
    assert resp["success"] is True


def test_insert_at_anchor_roundtrip(write_bytes):
    raw = b"alpha\nbravo\ncharlie\n"
    p = write_bytes(raw, "ins.txt")
    read = read_file_range(p, from_anchor="bravo")
    h = read["content_hash"]
    resp = insert_at(
        p,
        new_content="INSERTED\n",
        anchor="bravo",
        position="after",
        expected_content_hash=h,
    )
    assert resp["success"] is True


def test_insert_at_line_roundtrip_last_line_no_terminator(write_bytes):
    # Final line WITHOUT a trailing newline — a common EOF edge case.
    raw = b"alpha\nbravo\ncharlie"
    p = write_bytes(raw, "eof.txt")
    read = read_file_range(p, from_line=3, to_line=3)
    h = read["content_hash"]
    resp = insert_at(
        p,
        new_content="\nDELTA\n",
        line_number=3,
        position="after",
        expected_content_hash=h,
    )
    assert resp["success"] is True


def test_read_multiline_then_edit_same_lines(write_bytes):
    raw = b"a\nb\nc\nd\ne\n"
    p = write_bytes(raw, "multi.txt")
    read = read_file_range(p, from_line=2, to_line=4)
    h = read["content_hash"]
    resp = edit_file_range(
        p,
        new_content="B\nC\nD\n",
        from_line=2,
        to_line=4,
        expected_content_hash=h,
    )
    assert resp["success"] is True


def test_read_then_insert_at_same_line_hash(write_bytes):
    # Agent reads a single line, captures the hash, then inserts at the SAME
    # line number using that hash. read hashes the line span (incl terminator);
    # insert_at hashes the target line (incl terminator). These should agree.
    raw = b"alpha\nbravo\ncharlie\n"
    p = write_bytes(raw, "ri.txt")
    read = read_file_range(p, from_line=2, to_line=2)
    h = read["content_hash"]
    resp = insert_at(
        p,
        new_content="INS\n",
        line_number=2,
        position="after",
        expected_content_hash=h,
    )
    assert resp["success"] is True


def test_from_anchor_matches_new_content_second_edit(write_bytes):
    # Realistic multi-step flow: two sibling functions. Agent reads the first
    # by from_anchor + to_anchor, gets a hash, edits it. Then reads/edits the
    # second the same way. If the FIRST edit inserted text that also matches the
    # from_anchor used for the SECOND, occurrence drift changes the resolved
    # span between the read and a later re-resolution.
    raw = (
        b"def helper():\n    return 0\n"
        b"def target():\n    return 1\n"
        b"tail\n"
    )
    p = write_bytes(raw, "two.txt")

    # Read the 'target' function span.
    read = read_file_range(
        p, from_anchor="def target", to_anchor="return"
    )
    h = read["content_hash"]
    assert read["from_line"] == 3
    assert read["to_line"] == 4

    # Edit it with the SAME anchors + hash.
    resp = edit_file_range(
        p,
        new_content="def target():\n    return 2\n",
        from_anchor="def target",
        to_anchor="return",
        expected_content_hash=h,
    )
    assert resp["success"] is True


def test_hash_mismatch_when_read_span_differs_from_edit_span(write_bytes):
    # THE reported symptom: read one span, get its hash, then issue an edit whose
    # resolved span is DIFFERENT (here: read used to_line, edit used to_anchor
    # that lands on a nearer line), so the verified bytes differ -> HASH_MISMATCH
    # even though the file was never modified between the two calls.
    raw = b"start\nkeep\nreturn a\nmore\nreturn b\nend\n"
    p = write_bytes(raw, "drift.txt")

    # Agent READS lines 1..5 (through the SECOND 'return').
    read = read_file_range(p, from_line=1, to_line=5)
    h = read["content_hash"]
    assert read["from_line"] == 1 and read["to_line"] == 5

    # Agent then EDITS "from the start through the return" using an anchor,
    # believing it targets the same span. to_anchor picks the NEAREST 'return'
    # (line 3), so the edit span is 1..3, not 1..5 -> hash of a different slice.
    with pytest.raises(ContextReadError) as exc:
        edit_file_range(
            p,
            new_content="X\n",
            from_line=1,
            to_anchor="return",
            expected_content_hash=h,
        )
    assert exc.value.code == "HASH_MISMATCH"


def test_read_utf8sig_then_edit_default_utf8(write_bytes):
    # A BOM-prefixed file read with utf-8-sig, then edited with the default
    # encoding. The hash is over raw bytes, so the BOM on line 1 matters.
    raw = "\ufeffalpha\nbravo\n".encode("utf-8")
    p = write_bytes(raw, "bom.txt")
    read = read_file_range(p, from_line=1, to_line=1, encoding="utf-8-sig")
    h = read["content_hash"]
    resp = edit_file_range(
        p,
        new_content="ALPHA\n",
        from_line=1,
        to_line=1,
        expected_content_hash=h,
    )
    assert resp["success"] is True
