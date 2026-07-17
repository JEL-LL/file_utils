# file_utils MCP — Implementation TODO

Derived from [`SPEC.md`](SPEC.md). Steps are ordered so each builds on the last:
project scaffolding → shared core logic → the six tools → server wiring →
verification tests. Most of the heavy lifting lives in shared helpers, so the
tools themselves are thin once the core is in place.

---

## Phase 1 — Project scaffolding

- [x] Create [`pyproject.toml`](pyproject.toml) (uv-managed, single source of dependency truth)
  - Python `>=3.10`, dependency on the `mcp` package
  - Console script / `uvx` entry point (`file-utils`) pointing at `server:main`
  - Dev/test extra with `pytest`
- [x] Create package directory layout matching the spec:
  - [`server.py`](server.py) — MCP entry point (stub for now)
  - [`file_ops.py`](file_ops.py) — all tool logic (stub for now)
- [x] Add a `tests/` directory with an empty `__init__.py` / conftest placeholder

## Phase 2 — Core helpers in `file_ops.py`

These are shared by every tool; build and unit-test them before wiring tools.

> **Resume note (resolved):** All Phase 2 helpers are written in
> [`file_ops.py`](file_ops.py) and have been verified on local disk. `uv sync
> --extra dev` succeeds, an import/health smoke test exercises the line model,
> span extraction, incremental SHA-256, endpoint clamping, dominant-newline
> detection, and UTF-8 decode, and `uv run --extra dev pytest` runs cleanly
> (the dedicated unit tests arrive in Phase 8). A minimal placeholder
> [`README.md`](README.md) was added so the editable build
> (`readme = "README.md"`) succeeds; Phase 9 fleshes it out.

- [x] **Error model** — a typed exception carrying one of the spec's error codes
  (`FILE_NOT_FOUND`, `ANCHOR_NOT_FOUND`, `ANCHOR_AMBIGUOUS`, `HASH_MISMATCH`,
  `ENCODING_ERROR`, `WRITE_ERROR`, `OUTPUT_TOO_LARGE`, `INVALID_PARAMETERS`)
  plus structured fields (real count, actual span size, etc.)
- [x] **Session state** — in-memory `project_root` holder, set/remembered per process
- [x] **Path resolution** — absolute used as-is; relative resolved against
  `project_root`; relative with no root → `INVALID_PARAMETERS`; missing file → `FILE_NOT_FOUND`
- [x] **Line model / streaming line index**
  - Count lines (newline-terminated runs + trailing unterminated run; `foo\nbar` = 2)
  - Map line numbers → raw byte offsets (for span extraction and hashing)
  - Detect dominant line-ending style (`\r\n` vs `\n`, `\n` on tie)
- [x] **Endpoint resolution** in the spec's fixed order:
  1. negative-index → positive against `L`
  2. clamp to `[1, L]`, emitting a `warnings` entry on clamp
  3. crossed-range check (clamping never rescues a crossed range → `INVALID_PARAMETERS`)
- [x] **Anchor resolution** (substring, case-sensitive, progressive-disclosure)
  - `from_anchor` resolved fully before `to_anchor`
  - occurrence/total guard → `ANCHOR_AMBIGUOUS` (with real count) / `ANCHOR_NOT_FOUND`
  - `to_anchor` counted strictly **after** the resolved start line (same-line excluded)
- [x] **Span byte extraction + incremental SHA-256** over raw on-disk bytes
  (encoding-independent hash; computed during the streaming read)
- [x] **Encoding open/decode** with `ENCODING_ERROR` on failure (no lossy fallback)
- [x] **Atomic write** — temp file in same dir → `fsync` → atomic rename; `WRITE_ERROR` on failure

## Phase 3 — Tool: `read_file_range`

- [x] Validate mutual exclusivity (`from_anchor`/`from_line`, `to_anchor`/`to_line`)
- [x] Resolve span (anchor or line), enforce `max_output_chars` → `OUTPUT_TOO_LARGE` (with actual size)
- [x] Stream span bytes, decode `content`, compute `content_hash`
- [x] Build response (resolved `from_line`/`to_line`, `total_file_lines`,
  `encoding_used`, anchor-matched fields, `content_hash`, `warnings` omitted when empty)

## Phase 4 — Tool: `edit_file_range`

- [x] Reuse span resolution from Phase 2/3
- [x] Optional `expected_content_hash` staleness guard → `HASH_MISMATCH`
- [x] Splice `new_content` (byte-for-byte) and atomic-write
- [x] Response (`replaced_lines`, `new_lines`, resolved span, `new_total_lines`, `warnings`)

## Phase 5 — Tool: `insert_at`

- [x] Validate exactly one of `anchor` / `line_number`; validate `position` (`before`/`after`, default `after`)
- [x] Resolve single target line (anchor occurrence/total or line number w/ negative+clamp)
- [x] Optional `expected_content_hash` on the target line (incl. terminator) → `HASH_MISMATCH`
- [x] Splice before/after without removing the target line; atomic-write
- [x] Response (`target_line`, `position`, `inserted_at_line`, `new_lines_inserted`, `new_total_lines`, `warnings`)

## Phase 6 — Tools: `prepend_to_file` and `append_to_file`

- [x] `prepend_to_file` — byte concat at start; optional `ensure_newline_after`
  (single dominant-style terminator only if boundary lacks one); `inserted_at_line` always 1
- [x] `append_to_file` — byte concat at end; optional `ensure_newline_before` (same rule)
- [x] Both via atomic write; responses with `new_lines_added` / `new_total_lines` / `warnings`

## Phase 7 — Server wiring (`server.py`)

- [x] Initialize the MCP stdio server using the `mcp` SDK
- [x] Register all six tools with JSON schemas matching the spec parameter tables
- [x] Route the optional `project_root` parameter into shared session state on every call
- [x] Map raised core errors → structured MCP error responses with the spec's error codes
- [x] `main()` entry point for `python server.py` / `uvx` / `uv run`

## Phase 8 — Verification tests (`tests/`)

Pytest suite exercising the core helpers and each tool against on-disk temp files.
Targets the spec's edge cases, not just happy paths.

- [x] **Path resolution:** absolute as-is; relative+root; relative-no-root → `INVALID_PARAMETERS`; missing → `FILE_NOT_FOUND`
- [x] **Line counting / negative index:** `foo\nbar` = 2 lines; `-1` last line; mixed pos/neg endpoints
- [x] **Clamping & crossed range:** clamp emits warning; clamped-into-crossed → `INVALID_PARAMETERS` (e.g. `from_line=5, to_line=-9999`)
- [x] **Anchor resolution:** occurrence/total guard, `ANCHOR_AMBIGUOUS` real count, `ANCHOR_NOT_FOUND`, `from` resolved before `to`, same-line `to_anchor` excluded
- [x] **Mutual exclusivity:** anchor+line for same endpoint → `INVALID_PARAMETERS`
- [x] **`read_file_range`:** correct span/content; CRLF preserved; `content_hash` matches raw bytes; `OUTPUT_TOO_LARGE` over budget
- [x] **Hash round-trip:** read hash → pass as `expected_content_hash` → edit succeeds; modified file → `HASH_MISMATCH`; verify encoding-independence
- [x] **`edit_file_range`:** splice correctness, line counts, atomic write (original intact on simulated failure)
- [x] **`insert_at`:** before/after positioning; target line never removed; `inserted_at_line` math; bad `position`/both-or-neither → `INVALID_PARAMETERS`
- [x] **`prepend`/`append`:** byte-exact concat; `ensure_newline_*` adds separator only when missing and uses dominant style
- [x] **Encoding:** UTF-8 em-dash round-trips for new content; undecodable file → `ENCODING_ERROR`; `utf-8-sig` BOM strip
- [x] Run full suite: `uv run pytest` — confirm all green (70 passed)

## Phase 9 — Docs

- [x] Write [`README.md`](README.md): setup, `uv`/`uvx` usage, and the VS Code / Kilo Code `mcpServers` config snippet from the spec

## Phase 10 — Tool: `strip_conflict_markers`

- [x] Add spec section to [`SPEC.md`](SPEC.md) (tool 6)
- [x] Implement `strip_conflict_markers` in [`file_ops.py`](file_ops.py)
  - Scan lines for `<<<<<<<`, `=======`, `>>>>>>>` prefixes
  - Remove marker lines, keep both sides (ours + theirs)
  - Atomic write (skip if no markers found)
  - Warn on unbalanced marker counts
- [x] Wire up in [`server.py`](server.py) (tool definition + dispatch)
- [x] Tests in [`tests/test_strip_conflict_markers.py`](tests/test_strip_conflict_markers.py) (12 tests)
  - Single conflict, multiple conflicts, no-op, CRLF, unbalanced markers,
    marker-only file, empty file, branch-name suffixes, FILE_NOT_FOUND,
    partial markers in middle of line
- [x] Full suite green: `uv run --extra dev pytest` — 98 passed
