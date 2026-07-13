"""Phase 8 — read_file_range and the read→edit hash round-trip.

Covers SPEC.md "read_file_range": correct span/content, CRLF preservation,
content_hash over raw bytes, OUTPUT_TOO_LARGE, and the hash staleness round-trip
into edit_file_range (including encoding-independence).
"""

from __future__ import annotations

import hashlib

import pytest

from file_ops import ContextReadError, edit_file_range, read_file_range


def test_read_line_span_content_and_metadata(lf_file):
    resp = read_file_range(lf_file, from_line=2, to_line=4)
    assert resp["content"] == "bravo\ncharlie\ndelta\n"
    assert resp["from_line"] == 2
    assert resp["to_line"] == 4
    assert resp["total_file_lines"] == 5
    assert resp["encoding_used"] == "utf-8"
    assert resp["from_anchor_matched"] is None
    assert resp["to_anchor_matched"] is None
    # No clamping -> warnings omitted entirely.
    assert "warnings" not in resp


def test_read_by_anchor(lf_file):
    resp = read_file_range(lf_file, from_anchor="bravo", to_anchor="delta")
    assert resp["content"] == "bravo\ncharlie\ndelta\n"
    assert resp["from_anchor_matched"] == "bravo"
    assert resp["to_anchor_matched"] == "delta"


def test_read_preserves_crlf(crlf_file):
    resp = read_file_range(crlf_file, from_line=1, to_line=2)
    assert resp["content"] == "one\r\ntwo\r\n"


def test_content_hash_matches_raw_bytes(lf_file):
    resp = read_file_range(lf_file, from_line=2, to_line=2)
    expected = hashlib.sha256(b"bravo\n").hexdigest()
    assert resp["content_hash"] == expected


def test_clamp_emits_warning(lf_file):
    resp = read_file_range(lf_file, from_line=1, to_line=9999)
    assert resp["to_line"] == 5
    assert "warnings" in resp
    assert any("clamped" in w for w in resp["warnings"])


def test_output_too_large_reports_actual_size(lf_file):
    with pytest.raises(ContextReadError) as exc:
        read_file_range(lf_file, from_line=1, to_line=5, max_output_chars=5)
    assert exc.value.code == "OUTPUT_TOO_LARGE"
    # Full file is "alpha\nbravo\ncharlie\ndelta\nepsilon\n" = 34 chars.
    assert exc.value.details["actual_chars"] == 34


# --------------------------------------------------------------------------- #
# Hash round-trip: read -> edit
# --------------------------------------------------------------------------- #


def test_hash_round_trip_edit_succeeds(lf_file):
    read = read_file_range(lf_file, from_line=2, to_line=2)
    h = read["content_hash"]
    resp = edit_file_range(
        lf_file,
        new_content="BRAVO\n",
        from_line=2,
        to_line=2,
        expected_content_hash=h,
    )
    assert resp["success"] is True
    after = read_file_range(lf_file, from_line=1, to_line=-1)
    assert after["content"] == "alpha\nBRAVO\ncharlie\ndelta\nepsilon\n"


def test_stale_hash_rejected(lf_file):
    read = read_file_range(lf_file, from_line=2, to_line=2)
    h = read["content_hash"]
    # Modify the span out from under the stored hash.
    edit_file_range(lf_file, new_content="changed\n", from_line=2, to_line=2)
    with pytest.raises(ContextReadError) as exc:
        edit_file_range(
            lf_file,
            new_content="again\n",
            from_line=2,
            to_line=2,
            expected_content_hash=h,
        )
    assert exc.value.code == "HASH_MISMATCH"


def test_hash_is_encoding_independent(write_bytes):
    # latin-1 file whose span bytes are not valid UTF-8 on their own boundary;
    # the hash is over raw bytes, so reading it as latin-1 and editing with the
    # same hash must succeed regardless of declared encoding.
    raw = "café\nnext\n".encode("latin-1")
    p = write_bytes(raw, "latin.txt")
    read = read_file_range(p, from_line=1, to_line=1, encoding="latin-1")
    h = read["content_hash"]
    # Recompute the raw-byte hash directly and confirm equality.
    span_bytes = "café\n".encode("latin-1")
    assert h == hashlib.sha256(span_bytes).hexdigest()
    resp = edit_file_range(
        p,
        new_content="latte\n",
        from_line=1,
        to_line=1,
        expected_content_hash=h,
        encoding="latin-1",
    )
    assert resp["success"] is True
