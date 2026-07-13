"""Phase 8 — prepend_to_file and append_to_file.

Covers SPEC.md "prepend_to_file"/"append_to_file": byte-exact concatenation and
the ensure_newline_* guards (separator added only when the boundary lacks one,
using the file's dominant line-ending style).
"""

from __future__ import annotations

from file_ops import append_to_file, prepend_to_file


def _read(path: str) -> bytes:
    with open(path, "rb") as fh:
        return fh.read()


# --------------------------------------------------------------------------- #
# prepend_to_file
# --------------------------------------------------------------------------- #


def test_prepend_byte_exact(lf_file):
    resp = prepend_to_file(lf_file, content="HEAD\n")
    assert resp["inserted_at_line"] == 1
    assert resp["new_lines_added"] == 1
    assert resp["new_total_lines"] == 6
    assert _read(lf_file) == b"HEAD\nalpha\nbravo\ncharlie\ndelta\nepsilon\n"


def test_prepend_no_ensure_concatenates_raw(lf_file):
    # Without ensure_newline_after, content with no trailing newline runs into
    # the original first line.
    prepend_to_file(lf_file, content="HEAD")
    assert _read(lf_file) == b"HEADalpha\nbravo\ncharlie\ndelta\nepsilon\n"


def test_prepend_ensure_newline_adds_separator_when_missing(lf_file):
    prepend_to_file(lf_file, content="HEAD", ensure_newline_after=True)
    assert _read(lf_file) == b"HEAD\nalpha\nbravo\ncharlie\ndelta\nepsilon\n"


def test_prepend_ensure_newline_skips_when_present(lf_file):
    # content already ends in a newline -> no extra separator added.
    prepend_to_file(lf_file, content="HEAD\n", ensure_newline_after=True)
    assert _read(lf_file) == b"HEAD\nalpha\nbravo\ncharlie\ndelta\nepsilon\n"


def test_prepend_ensure_newline_uses_dominant_crlf(crlf_file):
    prepend_to_file(crlf_file, content="HEAD", ensure_newline_after=True)
    assert _read(crlf_file) == b"HEAD\r\none\r\ntwo\r\nthree\r\n"


# --------------------------------------------------------------------------- #
# append_to_file
# --------------------------------------------------------------------------- #


def test_append_byte_exact(lf_file):
    resp = append_to_file(lf_file, content="TAIL\n")
    assert resp["new_lines_added"] == 1
    assert resp["new_total_lines"] == 6
    assert resp["inserted_at_line"] == 6
    assert _read(lf_file) == b"alpha\nbravo\ncharlie\ndelta\nepsilon\nTAIL\n"


def test_append_no_ensure_continues_unterminated_last_line(write_bytes):
    p = write_bytes(b"alpha\nbravo", "noeol.txt")  # no trailing newline
    resp = append_to_file(p, content="MORE\n")
    assert _read(p) == b"alpha\nbravoMORE\n"
    # content continued the original final unterminated line (line 2).
    assert resp["inserted_at_line"] == 2


def test_append_ensure_newline_before_adds_separator_when_missing(write_bytes):
    p = write_bytes(b"alpha\nbravo", "noeol.txt")
    resp = append_to_file(p, content="MORE\n", ensure_newline_before=True)
    assert _read(p) == b"alpha\nbravo\nMORE\n"
    assert resp["inserted_at_line"] == 3


def test_append_ensure_newline_before_skips_when_present(lf_file):
    # File already ends with a newline -> no separator added.
    append_to_file(lf_file, content="TAIL\n", ensure_newline_before=True)
    assert _read(lf_file) == b"alpha\nbravo\ncharlie\ndelta\nepsilon\nTAIL\n"


def test_append_ensure_newline_before_uses_dominant_crlf(write_bytes):
    # Majority CRLF, no trailing newline -> separator should be CRLF.
    p = write_bytes(b"one\r\ntwo\r\nthree", "crlf_noeol.txt")
    append_to_file(p, content="four", ensure_newline_before=True)
    assert _read(p) == b"one\r\ntwo\r\nthree\r\nfour"
