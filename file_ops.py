"""file_utils MCP — core file operation logic.

All tool logic (path resolution, line model, anchor resolution, span
extraction/hashing, encoding, atomic write, and the five tool implementations)
lives here.

Phase 2 implements the shared helpers used by every tool:

- ``ContextReadError`` — typed exception carrying one of the spec's error codes
  plus structured fields.
- Session state — an in-memory ``project_root`` holder, per-process.
- Path resolution — absolute used as-is; relative resolved against
  ``project_root``; relative with no root → ``INVALID_PARAMETERS``; missing file
  → ``FILE_NOT_FOUND``.
- ``LineIndex`` — a streaming line model that counts lines, maps line numbers to
  raw byte offsets, and detects the dominant line-ending style.
- Endpoint resolution — negative-index conversion → clamping (with warnings) →
  crossed-range check, in the spec's fixed order.
- Anchor resolution — substring, case-sensitive, progressive-disclosure;
  ``from_anchor`` resolved fully before ``to_anchor``; ``to_anchor`` counted
  strictly after the resolved start line.
- Span byte extraction + incremental SHA-256 over the raw on-disk bytes.
- Encoding open/decode with ``ENCODING_ERROR`` on failure (no lossy fallback).
- Atomic write — temp file in the same dir → ``fsync`` → atomic rename;
  ``WRITE_ERROR`` on failure.

The five tools themselves (Phases 3–6) are thin wrappers over these helpers.
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass, field
from typing import Optional

# ---------------------------------------------------------------------------
# Error model
# ---------------------------------------------------------------------------

#: The complete set of error codes defined by SPEC.md ("Error Codes").
ERROR_CODES = frozenset(
    {
        "FILE_NOT_FOUND",
        "ANCHOR_NOT_FOUND",
        "ANCHOR_AMBIGUOUS",
        "HASH_MISMATCH",
        "ENCODING_ERROR",
        "WRITE_ERROR",
        "OUTPUT_TOO_LARGE",
        "INVALID_PARAMETERS",
    }
)


class ContextReadError(Exception):
    """A typed error carrying one of the spec's error codes.

    Attributes:
        code: One of :data:`ERROR_CODES`.
        message: Human-readable description.
        details: Structured, machine-readable fields (e.g. the real anchor
            count, the actual span character size, etc.). Always a dict.

    The structured ``details`` payload is what lets callers adapt
    programmatically (progressive disclosure): for example an
    ``ANCHOR_AMBIGUOUS`` error reports ``{"found": 3}`` so the caller can
    re-issue with the correct ``*_total``.
    """

    def __init__(self, code: str, message: str, **details: object) -> None:
        if code not in ERROR_CODES:
            raise ValueError(f"Unknown error code: {code!r}")
        super().__init__(message)
        self.code = code
        self.message = message
        self.details: dict[str, object] = dict(details)

    def to_dict(self) -> dict[str, object]:
        """Render this error as a structured dict for an MCP error response."""
        payload: dict[str, object] = {"code": self.code, "message": self.message}
        if self.details:
            payload["details"] = self.details
        return payload

    def __repr__(self) -> str:  # pragma: no cover - debugging aid
        return f"ContextReadError(code={self.code!r}, message={self.message!r}, details={self.details!r})"


# ---------------------------------------------------------------------------
# Session state
# ---------------------------------------------------------------------------


class SessionState:
    """In-memory, per-process holder for the remembered ``project_root``.

    Each spawned MCP server process is unique to one agent/session, so this
    state is safe to keep in memory for the life of the process. The
    ``project_root`` can be (re)set via the optional ``project_root`` parameter
    on any tool call; once set it is remembered for subsequent calls.
    """

    def __init__(self) -> None:
        self._project_root: Optional[str] = None

    @property
    def project_root(self) -> Optional[str]:
        return self._project_root

    def set_project_root(self, project_root: Optional[str]) -> None:
        """Remember a new ``project_root``.

        A value of ``None`` (or empty string) is ignored so that omitting the
        parameter on a later call does not clear a previously-set root.
        """
        if project_root:
            self._project_root = project_root

    def clear(self) -> None:
        """Forget the remembered ``project_root`` (primarily for tests)."""
        self._project_root = None


#: Module-level session state, used by the tools. The process is single-session
#: (one agent per spawned stdio server) so a module global is appropriate.
SESSION = SessionState()


# ---------------------------------------------------------------------------
# Path resolution
# ---------------------------------------------------------------------------


def resolve_path(
    path: str,
    project_root: Optional[str] = None,
    *,
    session: SessionState = SESSION,
    must_exist: bool = True,
) -> str:
    """Resolve ``path`` to an absolute filesystem path per the spec rules.

    Resolution rules (SPEC.md "Path Resolution"):

    - Absolute path: used as-is; ``project_root`` is ignored.
    - Relative path with a ``project_root`` set (now or previously): resolved
      against the remembered root.
    - Relative path with no ``project_root``: ``INVALID_PARAMETERS``.

    If ``project_root`` is supplied here it is first recorded into ``session``
    (mirroring the tool behavior where any call may set/remember the root).

    Args:
        path: Absolute or workspace-relative path to a file.
        project_root: Optional root to set/remember for this and later calls.
        session: The session state holding the remembered root.
        must_exist: When ``True`` (default), raise ``FILE_NOT_FOUND`` if the
            resolved path is not an existing file.

    Returns:
        The resolved absolute path (normalized).

    Raises:
        ContextReadError: ``INVALID_PARAMETERS`` for a relative path with no
            root; ``FILE_NOT_FOUND`` when ``must_exist`` and the file is absent.
    """
    if path is None or path == "":
        raise ContextReadError("INVALID_PARAMETERS", "A non-empty 'path' is required.")

    # Any call may set/remember the project_root.
    session.set_project_root(project_root)

    if os.path.isabs(path):
        resolved = os.path.abspath(path)
    else:
        root = session.project_root
        if not root:
            raise ContextReadError(
                "INVALID_PARAMETERS",
                (
                    f"Relative path {path!r} requires a project_root. Pass an "
                    "absolute path or supply 'project_root'."
                ),
                path=path,
            )
        resolved = os.path.abspath(os.path.join(root, path))

    if must_exist and not os.path.isfile(resolved):
        raise ContextReadError(
            "FILE_NOT_FOUND",
            f"File does not exist: {resolved}",
            path=resolved,
        )

    return resolved


# ---------------------------------------------------------------------------
# Line model / streaming line index
# ---------------------------------------------------------------------------


@dataclass
class LineIndex:
    """A line model over a file's raw bytes.

    The index records, for each 1-based line ``n``, the raw byte offset of its
    first byte (``line_starts[n - 1]``) and the byte offset one past its line
    terminator / EOF (``line_ends[n - 1]``). A line's bytes — including its
    terminator, if any — are ``raw[line_starts[n-1]:line_ends[n-1]]``.

    Line counting follows the spec: a file is counted as newline-terminated
    runs plus any trailing unterminated run, so ``b"foo\\nbar"`` has 2 lines and
    ``b"foo\\n"`` has 1 line. An empty file has 0 lines.

    The dominant line-ending style is the majority of ``\\r\\n`` vs ``\\n`` line
    terminators (``\\n`` on a tie, and ``\\n`` when there are no terminators).
    """

    raw: bytes
    line_starts: list[int] = field(default_factory=list)
    line_ends: list[int] = field(default_factory=list)
    crlf_count: int = 0
    lf_only_count: int = 0

    @property
    def line_count(self) -> int:
        return len(self.line_starts)

    @property
    def dominant_newline(self) -> bytes:
        """Dominant terminator: ``b"\\r\\n"`` or ``b"\\n"`` (``\\n`` on tie)."""
        if self.crlf_count > self.lf_only_count:
            return b"\r\n"
        return b"\n"

    @classmethod
    def from_bytes(cls, raw: bytes) -> "LineIndex":
        """Build a :class:`LineIndex` from in-memory raw bytes.

        Splits on ``\\n``. A trailing ``\\r`` before a ``\\n`` is treated as part
        of a ``\\r\\n`` terminator. A lone trailing run with no ``\\n`` counts as
        a final (unterminated) line.
        """
        index = cls(raw=raw)
        n = len(raw)
        if n == 0:
            return index

        start = 0
        crlf = 0
        lf_only = 0
        pos = 0
        while pos < n:
            byte = raw[pos]
            if byte == 0x0A:  # b"\n"
                # End of a line; the terminator is included up to and incl. pos.
                index.line_starts.append(start)
                index.line_ends.append(pos + 1)
                if pos > start and raw[pos - 1] == 0x0D:  # preceding b"\r"
                    crlf += 1
                else:
                    lf_only += 1
                start = pos + 1
            pos += 1

        # Trailing unterminated run (no final newline).
        if start < n:
            index.line_starts.append(start)
            index.line_ends.append(n)

        index.crlf_count = crlf
        index.lf_only_count = lf_only
        return index

    @classmethod
    def from_path(cls, resolved_path: str) -> "LineIndex":
        """Build a :class:`LineIndex` by reading the file's raw bytes.

        Raises:
            ContextReadError: ``FILE_NOT_FOUND`` if the file disappeared.
        """
        try:
            with open(resolved_path, "rb") as fh:
                raw = fh.read()
        except FileNotFoundError as exc:
            raise ContextReadError(
                "FILE_NOT_FOUND", f"File does not exist: {resolved_path}", path=resolved_path
            ) from exc
        return cls.from_bytes(raw)

    def line_span_bytes(self, from_line: int, to_line: int) -> bytes:
        """Return the raw bytes of the inclusive line span ``[from_line, to_line]``.

        Both endpoints are 1-based and assumed already resolved (positive,
        within ``[1, line_count]``, and non-crossed). The returned bytes include
        ``to_line``'s terminator (if present on disk).
        """
        start = self.line_starts[from_line - 1]
        end = self.line_ends[to_line - 1]
        return self.raw[start:end]

    def line_byte_range(self, from_line: int, to_line: int) -> tuple[int, int]:
        """Return ``(start_offset, end_offset)`` for the inclusive line span."""
        return self.line_starts[from_line - 1], self.line_ends[to_line - 1]


# ---------------------------------------------------------------------------
# Endpoint resolution (negative-index → clamp → crossed-range)
# ---------------------------------------------------------------------------


def _resolve_single_endpoint(
    value: int,
    line_count: int,
    label: str,
    warnings: list[str],
) -> int:
    """Resolve one endpoint: negative-index conversion then clamping.

    Steps 1 and 2 of the spec's fixed order. A clamp emits a ``warnings``
    entry. Returns the resolved 1-based positive line number.
    """
    original = value

    # Step 1: negative-index conversion against L.
    if value < 0:
        # -1 -> L, -N -> L - N + 1
        value = line_count + value + 1

    # Step 2: clamp to [1, L]. (For an empty file L == 0; clamp to a sentinel
    # of 0 lower bound is meaningless, but callers guard empty files before
    # span resolution. We clamp to [1, L] and let crossed/empty checks handle it.)
    lower, upper = 1, line_count
    clamped = value
    if line_count >= 1:
        if clamped < lower:
            clamped = lower
        elif clamped > upper:
            clamped = upper

    if clamped != value:
        warnings.append(f"{label} clamped from {original} to {clamped}")

    return clamped


def resolve_line_endpoints(
    from_value: int,
    to_value: int,
    line_count: int,
) -> tuple[int, int, list[str]]:
    """Resolve a ``(from_line, to_line)`` pair per the spec's fixed order.

    1. Negative-index conversion against ``line_count`` (``L``).
    2. Clamp each endpoint to ``[1, L]`` (a clamp emits a ``warnings`` entry).
    3. Crossed-range check: ``from_line <= to_line`` after the above, else
       ``INVALID_PARAMETERS``. Clamping never rescues a crossed range.

    Args:
        from_value: Raw ``from_line`` (may be negative or out of range).
        to_value: Raw ``to_line`` (may be negative or out of range).
        line_count: The file's total line count ``L``.

    Returns:
        ``(from_line, to_line, warnings)`` — resolved 1-based endpoints and a
        list of advisory warning strings (possibly empty).

    Raises:
        ContextReadError: ``INVALID_PARAMETERS`` for an empty file or a crossed
            range after resolution.
    """
    if line_count < 1:
        raise ContextReadError(
            "INVALID_PARAMETERS",
            "Cannot resolve a line span in an empty file (0 lines).",
            total_file_lines=0,
        )

    warnings: list[str] = []
    from_line = _resolve_single_endpoint(from_value, line_count, "from_line", warnings)
    to_line = _resolve_single_endpoint(to_value, line_count, "to_line", warnings)

    # Step 3: crossed-range check (clamping never reorders endpoints).
    if from_line > to_line:
        raise ContextReadError(
            "INVALID_PARAMETERS",
            (
                f"Resolved start line ({from_line}) is after resolved end line "
                f"({to_line}). A crossed range cannot be rescued by clamping; "
                "resubmit with corrected endpoints."
            ),
            from_line=from_line,
            to_line=to_line,
        )

    return from_line, to_line, warnings


def resolve_single_line(
    value: int,
    line_count: int,
    label: str = "line_number",
) -> tuple[int, list[str]]:
    """Resolve a single line endpoint (negative-index + clamp).

    Used by single-target tools (e.g. ``insert_at``). Returns
    ``(resolved_line, warnings)``.

    Raises:
        ContextReadError: ``INVALID_PARAMETERS`` for an empty file.
    """
    if line_count < 1:
        raise ContextReadError(
            "INVALID_PARAMETERS",
            "Cannot resolve a target line in an empty file (0 lines).",
            total_file_lines=0,
        )
    warnings: list[str] = []
    resolved = _resolve_single_endpoint(value, line_count, label, warnings)
    return resolved, warnings


# ---------------------------------------------------------------------------
# Anchor resolution (substring, case-sensitive, progressive-disclosure)
# ---------------------------------------------------------------------------


def _find_anchor_lines(
    index: LineIndex,
    anchor: str,
    encoding: str,
    *,
    start_after_line: int = 0,
) -> list[int]:
    """Return the 1-based line numbers whose decoded text contains ``anchor``.

    Matching is substring-based and case-sensitive. Lines are decoded with
    ``encoding`` so anchors match against text, not raw bytes.

    Args:
        start_after_line: Only consider lines strictly greater than this 1-based
            line number (0 means consider all lines). Used for ``to_anchor``,
            which is counted strictly after the resolved start line.

    Raises:
        ContextReadError: ``ENCODING_ERROR`` if a candidate region cannot be
            decoded with ``encoding``.
    """
    matches: list[int] = []
    for line_no in range(start_after_line + 1, index.line_count + 1):
        start, end = index.line_byte_range(line_no, line_no)
        line_bytes = index.raw[start:end]
        try:
            text = line_bytes.decode(encoding)
        except (UnicodeDecodeError, LookupError) as exc:
            raise ContextReadError(
                "ENCODING_ERROR",
                f"Could not decode line {line_no} with encoding {encoding!r}: {exc}",
                encoding=encoding,
                line=line_no,
            ) from exc
        if anchor in text:
            matches.append(line_no)
    return matches


def resolve_anchor(
    index: LineIndex,
    anchor: str,
    encoding: str,
    *,
    occurrence: int = 1,
    total: Optional[int] = 1,
    label: str = "anchor",
    start_after_line: int = 0,
    scope_description: str = "in file",
) -> int:
    """Resolve a single anchor to a 1-based line number (progressive disclosure).

    The progressive-disclosure guard: if the actual number of matching lines
    does not equal ``total``, raise ``ANCHOR_AMBIGUOUS`` reporting the real
    count. If there are no matches at all, raise ``ANCHOR_NOT_FOUND``. The
    selected line is the ``occurrence``-th match (1-based).

    When ``total`` is ``None`` the ambiguity guard is skipped entirely: any
    number of matches is accepted and the ``occurrence``-th match is selected.
    This is used by ``to_anchor`` so callers are not forced to supply a total
    for the trailing anchor. The ``occurrence`` must still exist, otherwise
    ``ANCHOR_NOT_FOUND`` is raised reporting the real count.

    Args:
        occurrence: Which match to select (1-based). Default 1.
        total: Expected total number of matches, or ``None`` to skip the
            ambiguity guard. Default 1.
        label: Used in error messages (e.g. ``"from_anchor"``).
        start_after_line: For ``to_anchor`` — only count matches strictly after
            this resolved start line.
        scope_description: Phrase describing the search scope for messages
            (e.g. ``"in file"`` or ``"after the selected start"``).

    Returns:
        The resolved 1-based line number.

    Raises:
        ContextReadError: ``INVALID_PARAMETERS`` for bad occurrence/total;
            ``ANCHOR_NOT_FOUND``; ``ANCHOR_AMBIGUOUS``; ``ENCODING_ERROR``.
    """
    if anchor == "":
        raise ContextReadError(
            "INVALID_PARAMETERS", f"{label} must be a non-empty string."
        )
    if occurrence < 1:
        raise ContextReadError(
            "INVALID_PARAMETERS",
            f"{label}_occurrence must be >= 1 (got occurrence={occurrence}).",
        )
    if total is not None:
        if total < 1:
            raise ContextReadError(
                "INVALID_PARAMETERS",
                f"{label}_total must be >= 1 (got total={total}).",
            )
        if occurrence > total:
            raise ContextReadError(
                "INVALID_PARAMETERS",
                f"{label}_occurrence ({occurrence}) cannot exceed {label}_total ({total}).",
            )

    matches = _find_anchor_lines(
        index, anchor, encoding, start_after_line=start_after_line
    )
    found = len(matches)

    if found == 0:
        raise ContextReadError(
            "ANCHOR_NOT_FOUND",
            f"{label} {anchor!r} not found {scope_description}.",
            anchor=anchor,
            found=0,
        )

    if total is None:
        # Ambiguity guard skipped: accept any count, select the requested
        # occurrence. The occurrence must exist within the matches found.
        if occurrence > found:
            raise ContextReadError(
                "ANCHOR_NOT_FOUND",
                f"{label} {anchor!r} occurrence {occurrence} not found "
                f"{scope_description} ({found} match(es) present).",
                anchor=anchor,
                found=found,
                requested_occurrence=occurrence,
            )
        return matches[occurrence - 1]

    if found != total:
        raise ContextReadError(
            "ANCHOR_AMBIGUOUS",
            f"{anchor!r} found {found} time(s) {scope_description}; "
            f"expected {total}. Re-issue with the correct {label}_total "
            f"(and {label}_occurrence).",
            anchor=anchor,
            found=found,
            expected_total=total,
        )

    # found == total; occurrence is guaranteed <= total <= found here.
    return matches[occurrence - 1]


def resolve_anchor_span(
    index: LineIndex,
    encoding: str,
    *,
    from_anchor: str,
    to_anchor: Optional[str] = None,
    from_anchor_occurrence: int = 1,
    from_anchor_total: int = 1,
    to_anchor_occurrence: int = 1,
    to_anchor_total: Optional[int] = None,
) -> tuple[int, int, Optional[str]]:
    """Resolve an anchor-addressed span to ``(from_line, to_line, to_anchor_matched)``.

    ``from_anchor`` is resolved fully before ``to_anchor`` is evaluated. When
    ``to_anchor`` is omitted, the span is the single ``from_anchor`` line. The
    ``to_anchor`` is counted strictly after the resolved start line (same-line
    matches are excluded).

    Returns:
        ``(from_line, to_line, to_anchor_matched)`` where ``to_anchor_matched``
        is the resolved ``to_anchor`` string, or ``None`` if no ``to_anchor``
        was supplied.

    Raises:
        ContextReadError: as raised by :func:`resolve_anchor`.
    """
    from_line = resolve_anchor(
        index,
        from_anchor,
        encoding,
        occurrence=from_anchor_occurrence,
        total=from_anchor_total,
        label="from_anchor",
        scope_description="in file",
    )

    if to_anchor is None:
        return from_line, from_line, None

    to_line = resolve_anchor(
        index,
        to_anchor,
        encoding,
        occurrence=to_anchor_occurrence,
        total=to_anchor_total,
        label="to_anchor",
        start_after_line=from_line,
        scope_description="after the selected start",
    )
    return from_line, to_line, to_anchor

# ---------------------------------------------------------------------------
# Span byte extraction + incremental SHA-256
# ---------------------------------------------------------------------------

#: Chunk size used when feeding span bytes into the incremental hasher.
_HASH_CHUNK_SIZE = 1 << 16  # 64 KiB


def hash_bytes(data: bytes) -> str:
    """Return the SHA-256 hex digest of ``data``, fed incrementally.

    The bytes are streamed into the hasher in :data:`_HASH_CHUNK_SIZE` chunks so
    the hasher never needs more than a chunk in memory beyond the input itself.
    Hashing is over the raw on-disk bytes, so it is encoding-independent (the
    same definition used by both ``read_file_range`` and ``edit_file_range``'s
    staleness guard).
    """
    hasher = hashlib.sha256()
    mv = memoryview(data)
    for offset in range(0, len(mv), _HASH_CHUNK_SIZE):
        hasher.update(mv[offset : offset + _HASH_CHUNK_SIZE])
    return hasher.hexdigest()


def extract_span(
    index: LineIndex,
    from_line: int,
    to_line: int,
) -> tuple[bytes, str]:
    """Extract a resolved line span's raw bytes and their SHA-256 hex digest.

    Both endpoints are 1-based and assumed already resolved (positive, within
    ``[1, line_count]``, non-crossed). The span bytes include ``to_line``'s
    terminator if present on disk.

    Returns:
        ``(span_bytes, content_hash)`` where ``content_hash`` is the SHA-256 hex
        digest of ``span_bytes`` (the raw on-disk bytes of the span).
    """
    span_bytes = index.line_span_bytes(from_line, to_line)
    return span_bytes, hash_bytes(span_bytes)


def verify_hash(actual_bytes: bytes, expected_hash: Optional[str]) -> None:
    """Verify ``actual_bytes`` hashes to ``expected_hash`` (staleness guard).

    A ``None``/empty ``expected_hash`` is a no-op (the guard is optional). The
    comparison is case-insensitive on the hex digest.

    Raises:
        ContextReadError: ``HASH_MISMATCH`` if the digests differ.
    """
    if not expected_hash:
        return
    actual_hash = hash_bytes(actual_bytes)
    if actual_hash.lower() != expected_hash.strip().lower():
        raise ContextReadError(
            "HASH_MISMATCH",
            (
                "Content changed since it was read: expected_content_hash does "
                "not match the current bytes. Re-read the span and retry."
            ),
            expected=expected_hash,
            actual=actual_hash,
        )


# ---------------------------------------------------------------------------
# Encoding open/decode (no lossy fallback)
# ---------------------------------------------------------------------------


def decode_bytes(data: bytes, encoding: str) -> str:
    """Decode ``data`` with ``encoding``; raise ``ENCODING_ERROR`` on failure.

    The tool never falls back to a lossy codec — decoding with the wrong
    encoding would silently corrupt anchors and hashes, so a failure is surfaced
    to the caller, who may retry with an explicit ``encoding`` (e.g.
    ``utf-8-sig`` to strip a BOM, or ``latin-1``).

    Raises:
        ContextReadError: ``ENCODING_ERROR`` if ``data`` cannot be decoded with
            ``encoding`` (or ``encoding`` is not a known codec).
    """
    try:
        return data.decode(encoding)
    except (UnicodeDecodeError, LookupError) as exc:
        raise ContextReadError(
            "ENCODING_ERROR",
            f"Could not decode content with encoding {encoding!r}: {exc}",
            encoding=encoding,
        ) from exc


def encode_text(text: str, encoding: str) -> bytes:
    """Encode ``text`` with ``encoding``; raise ``ENCODING_ERROR`` on failure.

    Used for ``new_content`` / ``content`` before it is written byte-for-byte.
    Em-dashes, curly quotes, and other non-ASCII round-trip correctly under
    UTF-8.

    Raises:
        ContextReadError: ``ENCODING_ERROR`` if ``text`` cannot be encoded with
            ``encoding`` (or ``encoding`` is not a known codec).
    """
    try:
        return text.encode(encoding)
    except (UnicodeEncodeError, LookupError) as exc:
        raise ContextReadError(
            "ENCODING_ERROR",
            f"Could not encode content with encoding {encoding!r}: {exc}",
            encoding=encoding,
        ) from exc


# ---------------------------------------------------------------------------
# Atomic write (temp file -> fsync -> atomic rename)
# ---------------------------------------------------------------------------


def atomic_write(resolved_path: str, data: bytes) -> None:
    """Atomically replace ``resolved_path`` with ``data``.

    Procedure (SPEC.md "Atomic write"):

    1. Write ``data`` to a temp file in the *same directory* (so the final
       rename is a same-filesystem, atomic operation).
    2. ``flush`` + ``fsync`` the temp file so the bytes are durably on disk.
    3. ``os.replace`` (atomic on all major OSes) the temp file over the target.

    The temp file is cleaned up on any failure. Any OS-level failure (disk
    full, permissions, etc.) is surfaced as ``WRITE_ERROR``.

    Raises:
        ContextReadError: ``WRITE_ERROR`` if the write or rename fails.
    """
    directory = os.path.dirname(resolved_path) or "."
    tmp_path: Optional[str] = None
    try:
        fd, tmp_path = tempfile.mkstemp(
            dir=directory, prefix=".file_utils-", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
        except Exception:
            # fdopen took ownership of fd; ensure we don't double-close it.
            raise
        os.replace(tmp_path, resolved_path)
        tmp_path = None  # ownership transferred via successful rename
    except ContextReadError:
        raise
    except OSError as exc:
        raise ContextReadError(
            "WRITE_ERROR",
            f"Atomic write to {resolved_path} failed: {exc}",
            path=resolved_path,
        ) from exc
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# Shared span resolution (anchor vs. line addressing, mutual exclusivity)
# ---------------------------------------------------------------------------

#: Default ``max_output_chars`` budget for ``read_file_range`` (SPEC.md).
DEFAULT_MAX_OUTPUT_CHARS = 100_000


@dataclass
class ResolvedSpan:
    """The outcome of resolving a ``from``/``to`` endpoint pair.

    Attributes:
        from_line: Resolved 1-based start line (inclusive).
        to_line: Resolved 1-based end line (inclusive).
        from_anchor_matched: The resolved ``from_anchor`` string, or ``None``
            when line-number addressing was used for the start endpoint.
        to_anchor_matched: The resolved ``to_anchor`` string, or ``None`` when
            line-number addressing (or no end anchor) was used.
        warnings: Advisory strings (e.g. clamping notices); possibly empty.
    """

    from_line: int
    to_line: int
    from_anchor_matched: Optional[str]
    to_anchor_matched: Optional[str]
    warnings: list[str] = field(default_factory=list)


def resolve_span(
    index: LineIndex,
    encoding: str,
    *,
    from_anchor: Optional[str] = None,
    to_anchor: Optional[str] = None,
    from_anchor_occurrence: int = 1,
    from_anchor_total: int = 1,
    to_anchor_occurrence: int = 1,
    to_anchor_total: Optional[int] = None,
    from_line: Optional[int] = None,
    to_line: Optional[int] = None,
) -> ResolvedSpan:
    """Resolve a span addressed by anchors (primary) or line numbers (fallback).

    This is the shared core used by ``read_file_range`` and ``edit_file_range``.
    It enforces the spec's per-endpoint mutual exclusivity, then dispatches to
    anchor resolution or line-endpoint resolution.

    Per-endpoint rules (SPEC.md "Validation"):

    - The *start* endpoint is given by exactly one of ``from_anchor`` /
      ``from_line``. Supplying both → ``INVALID_PARAMETERS``. Supplying neither
      defaults the start to line ``1``.
    - The *end* endpoint is given by at most one of ``to_anchor`` / ``to_line``.
      Supplying both → ``INVALID_PARAMETERS``. Supplying neither defaults the
      end to the start line (a single-line span) when the start was an anchor,
      or to the start line when the start was a line number.

    The two endpoints may mix addressing styles freely (e.g. ``from_anchor``
    with ``to_line``), matching the negative-index examples in the spec.

    Returns:
        A :class:`ResolvedSpan` with resolved 1-based endpoints, the matched
        anchor strings (``None`` for line-addressed endpoints), and warnings.

    Raises:
        ContextReadError: ``INVALID_PARAMETERS`` for mutually exclusive
            conflicts, an empty file, or a crossed range; plus any error raised
            by anchor resolution (``ANCHOR_NOT_FOUND`` / ``ANCHOR_AMBIGUOUS`` /
            ``ENCODING_ERROR``).
    """
    if from_anchor is not None and from_line is not None:
        raise ContextReadError(
            "INVALID_PARAMETERS",
            "Supply only one of 'from_anchor' or 'from_line' for the start endpoint.",
        )
    if to_anchor is not None and to_line is not None:
        raise ContextReadError(
            "INVALID_PARAMETERS",
            "Supply only one of 'to_anchor' or 'to_line' for the end endpoint.",
        )

    if index.line_count < 1:
        raise ContextReadError(
            "INVALID_PARAMETERS",
            "Cannot resolve a line span in an empty file (0 lines).",
            total_file_lines=0,
        )

    warnings: list[str] = []
    from_anchor_matched: Optional[str] = None
    to_anchor_matched: Optional[str] = None

    # --- Start endpoint --------------------------------------------------
    if from_anchor is not None:
        resolved_from = resolve_anchor(
            index,
            from_anchor,
            encoding,
            occurrence=from_anchor_occurrence,
            total=from_anchor_total,
            label="from_anchor",
            scope_description="in file",
        )
        from_anchor_matched = from_anchor
    else:
        # Default start to line 1 when neither anchor nor line is given.
        raw_from = from_line if from_line is not None else 1
        resolved_from = _resolve_single_endpoint(
            raw_from, index.line_count, "from_line", warnings
        )

    # --- End endpoint ----------------------------------------------------
    if to_anchor is not None:
        resolved_to = resolve_anchor(
            index,
            to_anchor,
            encoding,
            occurrence=to_anchor_occurrence,
            total=to_anchor_total,
            label="to_anchor",
            start_after_line=resolved_from,
            scope_description="after the selected start",
        )
        to_anchor_matched = to_anchor
    elif to_line is not None:
        resolved_to = _resolve_single_endpoint(
            to_line, index.line_count, "to_line", warnings
        )
    else:
        # No end endpoint: single-line span at the resolved start.
        resolved_to = resolved_from

    # --- Crossed-range check (clamping never reorders endpoints) ---------
    if resolved_from > resolved_to:
        raise ContextReadError(
            "INVALID_PARAMETERS",
            (
                f"Resolved start line ({resolved_from}) is after resolved end "
                f"line ({resolved_to}). A crossed range cannot be rescued by "
                "clamping; resubmit with corrected endpoints."
            ),
            from_line=resolved_from,
            to_line=resolved_to,
        )

    return ResolvedSpan(
        from_line=resolved_from,
        to_line=resolved_to,
        from_anchor_matched=from_anchor_matched,
        to_anchor_matched=to_anchor_matched,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Tool 1: read_file_range
# ---------------------------------------------------------------------------


def read_file_range(
    path: str,
    *,
    project_root: Optional[str] = None,
    from_anchor: Optional[str] = None,
    to_anchor: Optional[str] = None,
    from_anchor_occurrence: int = 1,
    from_anchor_total: int = 1,
    to_anchor_occurrence: int = 1,
    to_anchor_total: Optional[int] = None,
    from_line: Optional[int] = None,
    to_line: Optional[int] = None,
    encoding: str = "utf-8",
    max_output_chars: int = DEFAULT_MAX_OUTPUT_CHARS,
    session: SessionState = SESSION,
) -> dict[str, object]:
    """Read a contiguous span of a file, addressed by anchors or line numbers.

    Implements SPEC.md "read_file_range". The span is resolved via
    :func:`resolve_span` (enforcing per-endpoint mutual exclusivity), the raw
    span bytes are extracted and hashed, and the decoded ``content`` is returned
    together with the resolved metadata. If the decoded span would exceed
    ``max_output_chars``, ``OUTPUT_TOO_LARGE`` is raised (reporting the actual
    character size) rather than returning a truncated body.

    Args:
        path: Absolute or workspace-relative path to the file.
        project_root: Optional root to set/remember for relative-path resolution.
        from_anchor / to_anchor: Anchor-addressed span endpoints.
        from_anchor_occurrence / from_anchor_total / to_anchor_occurrence /
            to_anchor_total: Progressive-disclosure occurrence/total guards.
            ``to_anchor_total`` defaults to ``None``, which skips the ambiguity
            guard for the trailing anchor (any number of matches is accepted and
            the ``to_anchor_occurrence``-th match after the start is selected);
            supply an explicit value to re-enable the guard.
        from_line / to_line: Line-number-addressed span endpoints (negative
            indexing supported). Mutually exclusive with the matching anchor.
        encoding: File encoding (default ``utf-8``; ``utf-8-sig`` strips a BOM).
        max_output_chars: Maximum decoded character budget for ``content``.

    Returns:
        A response dict matching the spec (``content``, ``from_line``,
        ``to_line``, ``total_file_lines``, ``encoding_used``,
        ``from_anchor_matched``, ``to_anchor_matched``, ``content_hash``, and
        ``warnings`` — the last omitted entirely when empty).

    Raises:
        ContextReadError: any of the spec's error codes as raised by path
            resolution, span resolution, decoding, or the output-budget check.
    """
    resolved_path = resolve_path(path, project_root, session=session)
    index = LineIndex.from_path(resolved_path)

    span = resolve_span(
        index,
        encoding,
        from_anchor=from_anchor,
        to_anchor=to_anchor,
        from_anchor_occurrence=from_anchor_occurrence,
        from_anchor_total=from_anchor_total,
        to_anchor_occurrence=to_anchor_occurrence,
        to_anchor_total=to_anchor_total,
        from_line=from_line,
        to_line=to_line,
    )

    span_bytes, content_hash = extract_span(index, span.from_line, span.to_line)
    content = decode_bytes(span_bytes, encoding)

    # Output budget check is against decoded character count (SPEC.md).
    if max_output_chars is not None and len(content) > max_output_chars:
        raise ContextReadError(
            "OUTPUT_TOO_LARGE",
            (
                f"Resolved span is {len(content)} characters, exceeding "
                f"max_output_chars={max_output_chars}. Narrow the span or raise "
                "the budget."
            ),
            actual_chars=len(content),
            max_output_chars=max_output_chars,
            from_line=span.from_line,
            to_line=span.to_line,
        )

    response: dict[str, object] = {
        "content": content,
        "from_line": span.from_line,
        "to_line": span.to_line,
        "total_file_lines": index.line_count,
        "encoding_used": encoding,
        "from_anchor_matched": span.from_anchor_matched,
        "to_anchor_matched": span.to_anchor_matched,
        "content_hash": content_hash,
    }
    if span.warnings:
        response["warnings"] = span.warnings
    return response


# ---------------------------------------------------------------------------
# Tool 2: edit_file_range
# ---------------------------------------------------------------------------


def edit_file_range(
    path: str,
    *,
    new_content: str,
    project_root: Optional[str] = None,
    from_anchor: Optional[str] = None,
    to_anchor: Optional[str] = None,
    from_anchor_occurrence: int = 1,
    from_anchor_total: int = 1,
    to_anchor_occurrence: int = 1,
    to_anchor_total: Optional[int] = None,
    from_line: Optional[int] = None,
    to_line: Optional[int] = None,
    expected_content_hash: Optional[str] = None,
    encoding: str = "utf-8",
    session: SessionState = SESSION,
) -> dict[str, object]:
    """Replace a contiguous span of a file with ``new_content``.

    Implements SPEC.md "edit_file_range". The span is resolved via
    :func:`resolve_span` (the same shared core used by ``read_file_range``,
    enforcing per-endpoint mutual exclusivity). When ``expected_content_hash``
    is supplied it is checked against the SHA-256 of the span's current raw
    on-disk bytes (the staleness guard); a mismatch raises ``HASH_MISMATCH``
    before any write occurs. The encoded ``new_content`` is then spliced in
    byte-for-byte over the resolved span and the whole file is rewritten
    atomically (temp file → ``fsync`` → atomic rename).

    The replaced span includes ``to_line``'s line terminator, so ``new_content``
    must supply its own trailing newline if one is needed. ``new_content`` is
    written exactly as given; whether it forms one line or several depends
    entirely on the newlines it contains.

    Args:
        path: Absolute or workspace-relative path to the file.
        new_content: Replacement text, written byte-for-byte after encoding.
        project_root: Optional root to set/remember for relative-path resolution.
        from_anchor / to_anchor: Anchor-addressed span endpoints.
        from_anchor_occurrence / from_anchor_total / to_anchor_occurrence /
            to_anchor_total: Progressive-disclosure occurrence/total guards.
            ``to_anchor_total`` defaults to ``None``, which skips the ambiguity
            guard for the trailing anchor (any number of matches is accepted and
            the ``to_anchor_occurrence``-th match after the start is selected);
            supply an explicit value to re-enable the guard.
        from_line / to_line: Line-number-addressed span endpoints (negative
            indexing supported). Mutually exclusive with the matching anchor.
        expected_content_hash: Optional SHA-256 hex digest of the span's current
            raw bytes; mismatch → ``HASH_MISMATCH``.
        encoding: File encoding (default ``utf-8``).

    Returns:
        A response dict matching the spec (``success``, ``replaced_lines``,
        ``new_lines``, ``from_line``, ``to_line``, ``new_total_lines``, and
        ``warnings`` — the last omitted entirely when empty).

    Raises:
        ContextReadError: any of the spec's error codes as raised by path
            resolution, span resolution, the staleness guard, encoding, or the
            atomic write.
    """
    resolved_path = resolve_path(path, project_root, session=session)
    index = LineIndex.from_path(resolved_path)

    span = resolve_span(
        index,
        encoding,
        from_anchor=from_anchor,
        to_anchor=to_anchor,
        from_anchor_occurrence=from_anchor_occurrence,
        from_anchor_total=from_anchor_total,
        to_anchor_occurrence=to_anchor_occurrence,
        to_anchor_total=to_anchor_total,
        from_line=from_line,
        to_line=to_line,
    )

    start_offset, end_offset = index.line_byte_range(span.from_line, span.to_line)
    original_span_bytes = index.raw[start_offset:end_offset]

    # Staleness guard: verify the span's current raw bytes before writing.
    verify_hash(original_span_bytes, expected_content_hash)

    new_content_bytes = encode_text(new_content, encoding)

    # Splice byte-for-byte: [..before..] + new_content + [..after..].
    spliced = index.raw[:start_offset] + new_content_bytes + index.raw[end_offset:]

    atomic_write(resolved_path, spliced)

    # Line accounting is computed after the splice by counting newline-terminated
    # runs plus any trailing unterminated run (the LineIndex line model).
    replaced_lines = span.to_line - span.from_line + 1
    new_lines = LineIndex.from_bytes(new_content_bytes).line_count
    new_total_lines = LineIndex.from_bytes(spliced).line_count

    response: dict[str, object] = {
        "success": True,
        "replaced_lines": replaced_lines,
        "new_lines": new_lines,
        "from_line": span.from_line,
        "to_line": span.to_line,
        "new_total_lines": new_total_lines,
    }
    if span.warnings:
        response["warnings"] = span.warnings
    return response


# ---------------------------------------------------------------------------
# Tool 3: insert_at
# ---------------------------------------------------------------------------


def insert_at(
    path: str,
    *,
    new_content: str,
    project_root: Optional[str] = None,
    position: str = "after",
    anchor: Optional[str] = None,
    anchor_occurrence: int = 1,
    anchor_total: int = 1,
    line_number: Optional[int] = None,
    expected_content_hash: Optional[str] = None,
    encoding: str = "utf-8",
    session: SessionState = SESSION,
) -> dict[str, object]:
    """Insert ``new_content`` before/after a single target line (no replacement).

    Implements SPEC.md "insert_at". The target line is identified by exactly one
    of ``anchor`` (substring match, progressive-disclosure occurrence/total) or
    ``line_number`` (1-based positive, or negative from the end, with clamping).
    ``new_content`` is spliced in immediately ``before`` or ``after`` that line
    according to ``position``; the target line itself is never modified or
    removed — this is a true insertion, not a replace.

    When ``expected_content_hash`` is supplied it is checked against the SHA-256
    of the target line's current raw on-disk bytes (including its line
    terminator); a mismatch raises ``HASH_MISMATCH`` before any write occurs.
    The encoded ``new_content`` is written byte-for-byte and the whole file is
    rewritten atomically (temp file → ``fsync`` → atomic rename).

    Args:
        path: Absolute or workspace-relative path to the file.
        new_content: Text to insert, written byte-for-byte after encoding. The
            caller is responsible for any line endings needed to keep the
            insertion on its own line.
        project_root: Optional root to set/remember for relative-path resolution.
        position: ``"before"`` or ``"after"`` the target line. Default
            ``"after"``.
        anchor: Target-line anchor (substring, case-sensitive). Mutually
            exclusive with ``line_number``.
        anchor_occurrence: Which occurrence of ``anchor`` to use (default 1).
        anchor_total: Expected total occurrences in the file (default 1).
        line_number: Target line (positive = 1-based, negative = from end).
            Mutually exclusive with ``anchor``.
        expected_content_hash: Optional SHA-256 hex digest of the target line's
            current raw bytes (including its terminator); mismatch →
            ``HASH_MISMATCH``.
        encoding: File encoding (default ``utf-8``).

    Returns:
        A response dict matching the spec (``success``, ``target_line``,
        ``position``, ``inserted_at_line``, ``new_lines_inserted``,
        ``new_total_lines``, and ``warnings`` — the last omitted entirely when
        empty).

    Raises:
        ContextReadError: ``INVALID_PARAMETERS`` (both or neither of
            ``anchor``/``line_number``; invalid ``position``; empty file);
            ``ANCHOR_NOT_FOUND`` / ``ANCHOR_AMBIGUOUS`` / ``ENCODING_ERROR`` from
            anchor resolution; ``HASH_MISMATCH`` from the staleness guard;
            ``FILE_NOT_FOUND`` / ``WRITE_ERROR`` from path resolution / write.
    """
    # --- Validate position ------------------------------------------------
    if position not in ("before", "after"):
        raise ContextReadError(
            "INVALID_PARAMETERS",
            f"'position' must be 'before' or 'after' (got {position!r}).",
        )

    # --- Validate mutual exclusivity (exactly one target) -----------------
    if anchor is not None and line_number is not None:
        raise ContextReadError(
            "INVALID_PARAMETERS",
            "Supply only one of 'anchor' or 'line_number' to identify the target line.",
        )
    if anchor is None and line_number is None:
        raise ContextReadError(
            "INVALID_PARAMETERS",
            "Supply exactly one of 'anchor' or 'line_number' to identify the target line.",
        )

    resolved_path = resolve_path(path, project_root, session=session)
    index = LineIndex.from_path(resolved_path)

    if index.line_count < 1:
        raise ContextReadError(
            "INVALID_PARAMETERS",
            "Cannot resolve a target line in an empty file (0 lines).",
            total_file_lines=0,
        )

    warnings: list[str] = []

    # --- Resolve the single target line -----------------------------------
    if anchor is not None:
        target_line = resolve_anchor(
            index,
            anchor,
            encoding,
            occurrence=anchor_occurrence,
            total=anchor_total,
            label="anchor",
            scope_description="in file",
        )
    else:
        # line_number is not None here (guaranteed by the validation above).
        assert line_number is not None
        target_line, warnings = resolve_single_line(
            line_number, index.line_count, "line_number"
        )

    # --- Staleness guard on the target line (incl. its terminator) --------
    start_offset, end_offset = index.line_byte_range(target_line, target_line)
    target_line_bytes = index.raw[start_offset:end_offset]
    verify_hash(target_line_bytes, expected_content_hash)

    new_content_bytes = encode_text(new_content, encoding)

    # --- Splice before/after without removing the target line -------------
    if position == "before":
        splice_offset = start_offset
        inserted_at_line = target_line
    else:  # "after"
        splice_offset = end_offset
        inserted_at_line = target_line + 1

    spliced = index.raw[:splice_offset] + new_content_bytes + index.raw[splice_offset:]

    atomic_write(resolved_path, spliced)

    # Line accounting computed after the splice (LineIndex line model).
    new_lines_inserted = LineIndex.from_bytes(new_content_bytes).line_count
    new_total_lines = LineIndex.from_bytes(spliced).line_count

    response: dict[str, object] = {
        "success": True,
        "target_line": target_line,
        "position": position,
        "inserted_at_line": inserted_at_line,
        "new_lines_inserted": new_lines_inserted,
        "new_total_lines": new_total_lines,
    }
    if warnings:
        response["warnings"] = warnings
    return response


# ---------------------------------------------------------------------------
# Tool 4: prepend_to_file
# ---------------------------------------------------------------------------


def prepend_to_file(
    path: str,
    *,
    content: str,
    project_root: Optional[str] = None,
    ensure_newline_after: bool = False,
    encoding: str = "utf-8",
    session: SessionState = SESSION,
) -> dict[str, object]:
    """Insert ``content`` at the very beginning of a file (byte concatenation).

    Implements SPEC.md "prepend_to_file". ``content`` is encoded and written
    byte-for-byte ahead of the existing file bytes; the caller supplies all
    newlines and spacing.

    When ``ensure_newline_after`` is ``True`` the tool inspects the file's
    dominant line-ending style (majority of ``\\r\\n`` vs ``\\n``; ``\\n`` on a
    tie) and inserts a **single line terminator** of that style between
    ``content`` and the original first line — but only if the boundary does not
    already end with one (i.e. ``content`` does not already end in ``\\n``). This
    guarantees the original content starts on its own line without forcing the
    caller to manage the join. The separator (when added) counts toward
    ``new_lines_added``.

    The whole file is rewritten atomically (temp file → ``fsync`` → atomic
    rename).

    Args:
        path: Absolute or workspace-relative path to the file.
        content: Text to prepend, written byte-for-byte after encoding.
        project_root: Optional root to set/remember for relative-path resolution.
        ensure_newline_after: Add a single dominant-style terminator between
            ``content`` and the original first line if the boundary lacks one.
        encoding: File encoding (default ``utf-8``).

    Returns:
        A response dict matching the spec (``success``, ``inserted_at_line``
        (always ``1``), ``new_lines_added``, ``new_total_lines``, and
        ``warnings`` — omitted entirely when empty).

    Raises:
        ContextReadError: ``FILE_NOT_FOUND`` / ``INVALID_PARAMETERS`` from path
            resolution; ``ENCODING_ERROR`` from encoding; ``WRITE_ERROR`` from
            the atomic write.
    """
    resolved_path = resolve_path(path, project_root, session=session)
    index = LineIndex.from_path(resolved_path)

    content_bytes = encode_text(content, encoding)

    separator = b""
    if ensure_newline_after and content_bytes and not content_bytes.endswith(b"\n"):
        separator = index.dominant_newline

    prefix = content_bytes + separator
    spliced = prefix + index.raw

    atomic_write(resolved_path, spliced)

    # Line accounting computed after the splice (LineIndex line model).
    new_lines_added = LineIndex.from_bytes(prefix).line_count
    new_total_lines = LineIndex.from_bytes(spliced).line_count

    response: dict[str, object] = {
        "success": True,
        "inserted_at_line": 1,
        "new_lines_added": new_lines_added,
        "new_total_lines": new_total_lines,
    }
    return response


# ---------------------------------------------------------------------------
# Tool 5: append_to_file
# ---------------------------------------------------------------------------


def append_to_file(
    path: str,
    *,
    content: str,
    project_root: Optional[str] = None,
    ensure_newline_before: bool = False,
    encoding: str = "utf-8",
    session: SessionState = SESSION,
) -> dict[str, object]:
    """Append ``content`` to the end of a file (byte concatenation).

    Implements SPEC.md "append_to_file". ``content`` is encoded and written
    byte-for-byte after the existing file bytes; the caller supplies all
    newlines and spacing.

    When ``ensure_newline_before`` is ``True`` the tool inspects the file's
    dominant line-ending style (majority of ``\\r\\n`` vs ``\\n``; ``\\n`` on a
    tie) and inserts a **single line terminator** of that style between the
    original last line and ``content`` — but only if the file does not already
    end with one. This guarantees ``content`` starts on its own line without
    forcing the caller to manage the join. The separator (when added) counts
    toward ``new_lines_added``.

    The whole file is rewritten atomically (temp file → ``fsync`` → atomic
    rename).

    Args:
        path: Absolute or workspace-relative path to the file.
        content: Text to append, written byte-for-byte after encoding.
        project_root: Optional root to set/remember for relative-path resolution.
        ensure_newline_before: Add a single dominant-style terminator between
            the original last line and ``content`` if the file lacks a trailing
            one.
        encoding: File encoding (default ``utf-8``).

    Returns:
        A response dict matching the spec (``success``, ``inserted_at_line``
        (the 1-based line at which ``content`` begins after the append,
        including any separator), ``new_lines_added``, ``new_total_lines``, and
        ``warnings`` — omitted entirely when empty).

    Raises:
        ContextReadError: ``FILE_NOT_FOUND`` / ``INVALID_PARAMETERS`` from path
            resolution; ``ENCODING_ERROR`` from encoding; ``WRITE_ERROR`` from
            the atomic write.
    """
    resolved_path = resolve_path(path, project_root, session=session)
    index = LineIndex.from_path(resolved_path)

    content_bytes = encode_text(content, encoding)

    separator = b""
    if ensure_newline_before and index.raw and not index.raw.endswith(b"\n"):
        separator = index.dominant_newline

    suffix = separator + content_bytes
    spliced = index.raw + suffix

    atomic_write(resolved_path, spliced)

    # Line accounting computed after the splice (LineIndex line model).
    original_total = index.line_count
    new_total_lines = LineIndex.from_bytes(spliced).line_count
    new_lines_added = new_total_lines - original_total

    # ``inserted_at_line`` is the 1-based line at which ``content`` begins.
    # If the original file ended with a newline (or was empty), the original
    # last line is complete and ``content`` begins on the next line. Otherwise
    # ``content`` continues the original final (unterminated) line — unless a
    # separator was inserted to push it onto its own line.
    if original_total == 0:
        inserted_at_line = 1
    elif index.raw.endswith(b"\n") or separator:
        inserted_at_line = original_total + 1
    else:
        # Continues the original final unterminated line.
        inserted_at_line = original_total

    response: dict[str, object] = {
        "success": True,
        "inserted_at_line": inserted_at_line,
        "new_lines_added": new_lines_added,
        "new_total_lines": new_total_lines,
    }
    return response



# ---------------------------------------------------------------------------
# Tool 6: strip_conflict_markers
# ---------------------------------------------------------------------------

# The three standard two-way Git conflict marker prefixes (7 characters each).
_CONFLICT_MARKER_OPEN = "<<<<<<<" 
_CONFLICT_MARKER_SEP = "======="
_CONFLICT_MARKER_CLOSE = ">>>>>>>"


def strip_conflict_markers(
    path: str,
    *,
    project_root: Optional[str] = None,
    encoding: str = "utf-8",
    session: SessionState = SESSION,
) -> dict[str, object]:
    """Remove all Git merge conflict markers from a file in one operation.

    Implements SPEC.md "strip_conflict_markers".  Scans every line of the file
    and removes lines that start with ``<<<<<<<``, ``=======``, or ``>>>>>>>``.
    Both sides of each conflict (ours + theirs) are kept; only the marker lines
    themselves are stripped.

    The file is rewritten atomically (temp file -> ``fsync`` -> atomic rename).
    If no conflict markers are found the file is **not** rewritten and the
    response indicates zero conflicts resolved.

    Args:
        path: Absolute or workspace-relative path to the file.
        project_root: Optional root to set/remember for relative-path resolution.
        encoding: File encoding (default ``utf-8``).

    Returns:
        A response dict matching the spec (``success``, ``conflicts_resolved``,
        ``marker_lines``, ``original_total_lines``, ``new_total_lines``, and
        ``warnings`` -- omitted entirely when empty).

    Raises:
        ContextReadError: ``FILE_NOT_FOUND`` / ``INVALID_PARAMETERS`` from path
            resolution; ``ENCODING_ERROR`` from encoding; ``WRITE_ERROR`` from
            the atomic write.
    """
    resolved_path = resolve_path(path, project_root, session=session)
    index = LineIndex.from_path(resolved_path)
    original_total_lines = index.line_count

    # Decode lines for marker detection.
    try:
        text = index.raw.decode(encoding)
    except (UnicodeDecodeError, LookupError) as exc:
        raise ContextReadError(
            "ENCODING_ERROR",
            f"Cannot decode {resolved_path} with encoding {encoding!r}: {exc}",
            path=resolved_path,
        ) from exc

    # Split into lines preserving terminators so we can reconstruct exactly.
    # We iterate over the LineIndex entries to get each raw line.
    kept_lines: list[bytes] = []
    open_lines: list[int] = []   # 1-based line numbers of <<<<<<< markers
    sep_lines: list[int] = []    # 1-based line numbers of ======= markers
    close_lines: list[int] = []  # 1-based line numbers of >>>>>>> markers

    for i in range(original_total_lines):
        line_bytes = index.raw[index.line_starts[i]:index.line_ends[i]]
        # Decode just this line for prefix checking.  We already validated the
        # full file decodes, so per-line decode should not fail.
        line_text = line_bytes.decode(encoding)
        line_num = i + 1  # 1-based

        if line_text.startswith(_CONFLICT_MARKER_OPEN):
            open_lines.append(line_num)
        elif line_text.startswith(_CONFLICT_MARKER_SEP):
            sep_lines.append(line_num)
        elif line_text.startswith(_CONFLICT_MARKER_CLOSE):
            close_lines.append(line_num)
        else:
            kept_lines.append(line_bytes)

    total_markers = len(open_lines) + len(sep_lines) + len(close_lines)

    # If nothing to strip, return early without rewriting.
    if total_markers == 0:
        response: dict[str, object] = {
            "success": True,
            "conflicts_resolved": 0,
            "marker_lines": {
                "<<<<<<<": [],
                "=======": [],
                ">>>>>>>": [],
            },
            "original_total_lines": original_total_lines,
            "new_total_lines": original_total_lines,
        }
        return response

    # Reassemble the file from kept lines.
    new_raw = b"".join(kept_lines)
    atomic_write(resolved_path, new_raw)

    new_total_lines = LineIndex.from_bytes(new_raw).line_count

    # Determine conflicts_resolved as the count of <<<<<<< markers (one per
    # conflict block in a well-formed file).
    conflicts_resolved = len(open_lines)

    # Build warnings for unbalanced markers.
    warnings: list[str] = []
    if len(open_lines) != len(close_lines):
        warnings.append(
            f"Unbalanced markers: {len(open_lines)} <<<<<<< vs "
            f"{len(close_lines)} >>>>>>>."
        )
    if len(open_lines) != len(sep_lines):
        warnings.append(
            f"Unbalanced markers: {len(open_lines)} <<<<<<< vs "
            f"{len(sep_lines)} =======."
        )

    response = {
        "success": True,
        "conflicts_resolved": conflicts_resolved,
        "marker_lines": {
            "<<<<<<<": open_lines,
            "=======": sep_lines,
            ">>>>>>>": close_lines,
        },
        "original_total_lines": original_total_lines,
        "new_total_lines": new_total_lines,
    }
    if warnings:
        response["warnings"] = warnings
    return response
