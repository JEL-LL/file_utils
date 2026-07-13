"""Phase 8 — anchor resolution and span mutual exclusivity.

Covers SPEC.md "Anchor Model" (progressive-disclosure guard, from-before-to
ordering, same-line to_anchor exclusion) and the per-endpoint mutual-exclusivity
validation in ``resolve_span``.
"""

from __future__ import annotations

import pytest

from file_ops import (
    ContextReadError,
    LineIndex,
    resolve_anchor,
    resolve_anchor_span,
    resolve_span,
)


def _idx(text: str) -> LineIndex:
    return LineIndex.from_bytes(text.encode("utf-8"))


# --------------------------------------------------------------------------- #
# Progressive-disclosure guard
# --------------------------------------------------------------------------- #


def test_unique_anchor_resolves():
    idx = _idx("alpha\nbravo\ncharlie\n")
    assert resolve_anchor(idx, "bravo", "utf-8") == 2


def test_ambiguous_anchor_reports_real_count():
    idx = _idx("bob\nx\nbob\ny\nbob\n")
    with pytest.raises(ContextReadError) as exc:
        resolve_anchor(idx, "bob", "utf-8")  # defaults occurrence=1, total=1
    assert exc.value.code == "ANCHOR_AMBIGUOUS"
    assert exc.value.details["found"] == 3


def test_anchor_not_found():
    idx = _idx("alpha\nbravo\n")
    with pytest.raises(ContextReadError) as exc:
        resolve_anchor(idx, "zulu", "utf-8")
    assert exc.value.code == "ANCHOR_NOT_FOUND"


def test_select_specific_occurrence_with_total():
    idx = _idx("bob\nx\nbob\ny\nbob\n")
    # Lines 1, 3, 5 match; select the 2nd of 3.
    assert resolve_anchor(idx, "bob", "utf-8", occurrence=2, total=3) == 3


def test_occurrence_exceeding_total_is_invalid():
    idx = _idx("bob\nbob\n")
    with pytest.raises(ContextReadError) as exc:
        resolve_anchor(idx, "bob", "utf-8", occurrence=3, total=2)
    assert exc.value.code == "INVALID_PARAMETERS"


def test_case_sensitive_matching():
    idx = _idx("Bob\nbob\n")
    # Only the lowercase 'bob' matches; 'Bob' does not.
    assert resolve_anchor(idx, "bob", "utf-8") == 2


# --------------------------------------------------------------------------- #
# from-before-to ordering and same-line exclusion
# --------------------------------------------------------------------------- #


def test_from_resolved_before_to():
    idx = _idx("start\nmid\nend\n")
    f, t, to_matched = resolve_anchor_span(
        idx, "utf-8", from_anchor="start", to_anchor="end"
    )
    assert (f, t) == (1, 3)
    assert to_matched == "end"


def test_to_anchor_counted_after_start_excludes_same_line():
    # 'tag' appears on lines 1 (same as from) and 3. The same-line match on
    # line 1 must NOT count; only line 3 is selectable.
    idx = _idx("from tag\nmiddle\nother tag\n")
    f, t, _ = resolve_anchor_span(
        idx, "utf-8", from_anchor="from tag", to_anchor="tag"
    )
    assert f == 1
    assert t == 3


def test_to_anchor_not_found_after_start():
    idx = _idx("alpha\nbravo\ncharlie\n")
    with pytest.raises(ContextReadError) as exc:
        resolve_anchor_span(idx, "utf-8", from_anchor="charlie", to_anchor="alpha")
    # 'alpha' exists but only before the start line -> not found after start.
    assert exc.value.code == "ANCHOR_NOT_FOUND"


def test_to_anchor_omitted_yields_single_line_span():
    idx = _idx("alpha\nbravo\ncharlie\n")
    f, t, to_matched = resolve_anchor_span(idx, "utf-8", from_anchor="bravo")
    assert (f, t) == (2, 2)
    assert to_matched is None


# --------------------------------------------------------------------------- #
# Mutual exclusivity in resolve_span
# --------------------------------------------------------------------------- #


def test_from_anchor_and_from_line_conflict():
    idx = _idx("alpha\nbravo\n")
    with pytest.raises(ContextReadError) as exc:
        resolve_span(idx, "utf-8", from_anchor="alpha", from_line=1)
    assert exc.value.code == "INVALID_PARAMETERS"


def test_to_anchor_and_to_line_conflict():
    idx = _idx("alpha\nbravo\n")
    with pytest.raises(ContextReadError) as exc:
        resolve_span(idx, "utf-8", from_line=1, to_anchor="bravo", to_line=2)
    assert exc.value.code == "INVALID_PARAMETERS"


def test_mixed_addressing_allowed():
    # from_anchor + to_line is explicitly permitted by the spec.
    idx = _idx("alpha\nbravo\ncharlie\n")
    span = resolve_span(idx, "utf-8", from_anchor="alpha", to_line=-1)
    assert (span.from_line, span.to_line) == (1, 3)
    assert span.from_anchor_matched == "alpha"
    assert span.to_anchor_matched is None


# --------------------------------------------------------------------------- #
# Loosened trailing-anchor total (to_anchor_total optional / None)
# --------------------------------------------------------------------------- #


def test_to_anchor_total_none_skips_ambiguity_guard():
    # 'tag' matches lines 2, 3, 4 after the start (line 1). With to_anchor_total
    # left unset (None), the guard is skipped and the first match is selected.
    idx = _idx("start\ntag one\ntag two\ntag three\n")
    f, t, to_matched = resolve_anchor_span(
        idx, "utf-8", from_anchor="start", to_anchor="tag"
    )
    assert f == 1
    assert t == 2  # nearest match after the start
    assert to_matched == "tag"


def test_to_anchor_total_none_selects_requested_occurrence():
    # With the guard skipped, to_anchor_occurrence still selects a later match.
    idx = _idx("start\ntag one\ntag two\ntag three\n")
    f, t, _ = resolve_anchor_span(
        idx, "utf-8", from_anchor="start", to_anchor="tag", to_anchor_occurrence=3
    )
    assert (f, t) == (1, 4)


def test_to_anchor_total_none_missing_occurrence_errors():
    # Requesting occurrence 5 when only 3 matches exist -> ANCHOR_NOT_FOUND.
    idx = _idx("start\ntag one\ntag two\ntag three\n")
    with pytest.raises(ContextReadError) as exc:
        resolve_anchor_span(
            idx, "utf-8", from_anchor="start", to_anchor="tag", to_anchor_occurrence=5
        )
    assert exc.value.code == "ANCHOR_NOT_FOUND"
    assert exc.value.details["found"] == 3


def test_to_anchor_total_none_still_errors_when_none_after_start():
    # No 'tag' after the start at all -> ANCHOR_NOT_FOUND (guard-independent).
    idx = _idx("tag before\nstart\nplain\n")
    with pytest.raises(ContextReadError) as exc:
        resolve_anchor_span(idx, "utf-8", from_anchor="start", to_anchor="tag")
    assert exc.value.code == "ANCHOR_NOT_FOUND"


def test_explicit_to_anchor_total_still_enforces_guard():
    # Supplying a mismatched to_anchor_total re-enables ANCHOR_AMBIGUOUS.
    idx = _idx("start\ntag one\ntag two\ntag three\n")
    with pytest.raises(ContextReadError) as exc:
        resolve_anchor_span(
            idx, "utf-8", from_anchor="start", to_anchor="tag", to_anchor_total=2
        )
    assert exc.value.code == "ANCHOR_AMBIGUOUS"
    assert exc.value.details["found"] == 3


def test_explicit_correct_to_anchor_total_succeeds():
    idx = _idx("start\ntag one\ntag two\ntag three\n")
    f, t, _ = resolve_anchor_span(
        idx,
        "utf-8",
        from_anchor="start",
        to_anchor="tag",
        to_anchor_occurrence=2,
        to_anchor_total=3,
    )
    assert (f, t) == (1, 3)


def test_resolve_span_to_anchor_total_none_default():
    # The same loosening applies through resolve_span (the shared core).
    idx = _idx("start\ntag one\ntag two\n")
    span = resolve_span(idx, "utf-8", from_anchor="start", to_anchor="tag")
    assert (span.from_line, span.to_line) == (1, 2)


def test_from_anchor_total_still_defaults_to_one():
    # from_anchor is unchanged: multiple matches with the default total errors.
    idx = _idx("bob\nx\nbob\n")
    with pytest.raises(ContextReadError) as exc:
        resolve_span(idx, "utf-8", from_anchor="bob", to_line=-1)
    assert exc.value.code == "ANCHOR_AMBIGUOUS"
