"""Phase 8 — encoding discipline.

Covers SPEC.md "Encoding Discipline": UTF-8 em-dash round-trip for new content,
an undecodable file surfacing ENCODING_ERROR (no lossy fallback), and utf-8-sig
BOM stripping.
"""

from __future__ import annotations

import pytest

from file_ops import (
    ContextReadError,
    append_to_file,
    edit_file_range,
    read_file_range,
)


def _read(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


def test_em_dash_round_trips_for_new_content(lf_file):
    # U+2014 em-dash written as UTF-8 and read back intact.
    edit_file_range(lf_file, new_content="a—b\n", from_line=1, to_line=1)
    assert _read(lf_file).startswith("a—b\n".encode("utf-8"))
    resp = read_file_range(lf_file, from_line=1, to_line=1)
    assert resp["content"] == "a—b\n"


def test_curly_quotes_round_trip(lf_file):
    append_to_file(lf_file, content="“smart” ‘quotes’\n")
    resp = read_file_range(lf_file, from_line=-1, to_line=-1)
    assert resp["content"] == "“smart” ‘quotes’\n"


def test_undecodable_file_raises_encoding_error(write_bytes):
    # 0xFF is not a valid standalone UTF-8 byte.
    p = write_bytes(b"\xff\xfe bad bytes\n", "bad.bin")
    with pytest.raises(ContextReadError) as exc:
        read_file_range(p, from_line=1, to_line=1)
    assert exc.value.code == "ENCODING_ERROR"


def test_latin1_retry_succeeds(write_bytes):
    # Same bytes decode fine under latin-1 (every byte is valid).
    p = write_bytes(b"caf\xe9\n", "latin.txt")
    with pytest.raises(ContextReadError):
        read_file_range(p, from_line=1, to_line=1)  # default utf-8 fails
    resp = read_file_range(p, from_line=1, to_line=1, encoding="latin-1")
    assert resp["content"] == "café\n"


def test_utf8_sig_strips_bom(write_bytes):
    # BOM + content; utf-8-sig must strip the BOM from the decoded text.
    raw = b"\xef\xbb\xbfhello\nworld\n"
    p = write_bytes(raw, "bom.txt")
    resp = read_file_range(p, from_line=1, to_line=1, encoding="utf-8-sig")
    assert resp["content"] == "hello\n"
    assert resp["encoding_used"] == "utf-8-sig"
