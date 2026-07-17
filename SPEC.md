# file_utils MCP — Design Specification

## Purpose

A supplemental MCP server that provides **anchor-based file reading and editing** for large text files where the built-in `read_file` tool fails ("readline was closed") or where encoding issues (e.g. mojibake em-dashes) cause string-matching tools to miss their targets.

The headline insight: **content-addressed anchors survive line shifts; line numbers don't.** When a file is edited mid-session (by the user in the IDE, by a formatter, by another tool), line numbers become stale silently. Anchors travel with the content.

---

## Transport

**stdio-based MCP** — no always-on service, no port, no daemon. The host (Kilo Code / Claude Desktop) spawns the process on demand via `python server.py` (or `uvx file-utils`) and communicates over stdin/stdout using the MCP JSON-RPC protocol. The process stays alive for the duration of the session (handling many tool calls over the same stdin/stdout pipe) and exits when the host closes the pipe.

Each spawned process instance is unique to one agent/session. In-memory state (e.g. a remembered `project_root`) is safe and per-agent.

## Package Management

Managed with **uv**. The project has a `pyproject.toml` so it can be:
- Published to GitHub and called anywhere with `uvx --from git+https://github.com/JEL-LL/file_utils.git file-utils`
- Run directly from a working copy: `uv run server.py`
- Installed into a local venv: `uv pip install "git+https://github.com/JEL-LL/file_utils.git"`

No `requirements.txt` — `pyproject.toml` is the single source of truth for dependencies.

---

## Path Resolution

### project_root (session-level state)

Each server process remembers an optional `project_root` in memory for the duration of the session. It can be set via an optional `project_root` parameter on any tool call; once set it is remembered for all subsequent calls in that process.

### Resolution rules

| Path type | project_root state | Result |
|-----------|-------------------|--------|
| Absolute path | Any | Used as-is; `project_root` is ignored |
| Relative path | Set | Resolved against the remembered `project_root` |
| Relative path | Not set | **Error** — requests an absolute path or a `project_root` |

---

## Line Numbering and Span Model

### 1-based positive indexing

Line numbers are **1-based**. Line 1 is the first line of the file.

### Negative indexing

Negative values count backward from the end of the file:
- `-1` = last line (line `L` in an `L`-line file)
- `-N` = line `L - N + 1`

Negative and positive line numbers may be mixed freely (e.g. `from_line=100, to_line=-1` reads from line 100 to EOF).

### Line counting

A final line without a trailing newline still counts as a line. A file containing `foo\nbar` has 2 lines.

> **A note on "lines" vs. substrings.** Internally the tool matches **substrings**, not lines. A run of text only becomes a distinct "line" once it is terminated by a newline (`\n`). This matters for callers supplying `new_content`: the tool splices your bytes in exactly as given, so whether your inserted text forms one line or several depends entirely on the newlines *you* include. The line-counting fields in responses (`new_lines`, `new_total_lines`, etc.) are computed after the splice by counting newline-terminated runs plus any trailing unterminated run.

### Span semantics

- Spans are **inclusive** on both ends: `from_line=5, to_line=5` is a valid single-line span.
- The replaced span in `edit_file_range` includes the line terminator of `to_line`. `new_content` must supply its own trailing newline if one is needed.
- `from_line` must not be greater than `to_line` after resolution. A crossed range is an `INVALID_PARAMETERS` error.

### Resolution order and out-of-range clamping

Endpoints are resolved in a fixed sequence:

1. **Negative-index conversion** — convert any negative value to its positive equivalent against the file's line count `L`.
2. **Clamping** — if a value still falls outside `[1, L]`, clamp it to the nearest bound. A `warnings` entry is added when clamping occurs (the `warnings` field is omitted entirely when there are no warnings).
3. **Crossed-range check** — verify `from_line <= to_line`.

**Clamping never rescues a crossed range.** Clamping only pulls out-of-bounds values back to `[1, L]`; it does not reorder endpoints. If, after steps 1 and 2, `from_line > to_line` (for example `from_line=5, to_line=-9999` where `to_line` clamps to `1`), the request is rejected with `INVALID_PARAMETERS`. A crossed range indicates the caller's intent was logically malformed and the request should be resubmitted with corrected endpoints rather than silently "fixed."

---

## Anchor Model

### Matching

Anchor matching is **substring-based and case-sensitive**. A line matches an anchor if the anchor string appears anywhere within that line.

### Progressive-disclosure ambiguity guard

The tool uses a **progressive-disclosure** model. Defaults of `occurrence = 1` and `total = 1` act as the implicit ambiguity check. If the actual count of matches does not equal the supplied (or defaulted) total, the tool errors and reports the real count so the caller can adapt.

| Parameter | Default | Scope |
|-----------|---------|-------|
| `from_anchor_occurrence` | 1 | Which occurrence to use (1-based, whole-file count) |
| `from_anchor_total` | 1 | Expected total occurrences in the whole file |
| `to_anchor_occurrence` | 1 | Which occurrence to use (1-based, counted **after the resolved start line**) |
| `to_anchor_total` | *(none)* | Expected total occurrences **after the resolved start line**. Optional — see the note below. |

> **Trailing-anchor total is optional.** Unlike `from_anchor_total` (which defaults to `1` and always enforces the ambiguity guard), `to_anchor_total` has **no default**. When it is omitted, the ambiguity guard for the trailing anchor is **skipped entirely**: any number of matches after the start is accepted and the `to_anchor_occurrence`-th match (default: the first match after the start, i.e. the one nearest the start) is selected. The selected occurrence must still exist — if it does not, `ANCHOR_NOT_FOUND` is returned reporting the real count. Supplying an explicit `to_anchor_total` re-enables the guard exactly as before (a mismatch is `ANCHOR_AMBIGUOUS`).

> **Resolution order:** `from_anchor` is fully resolved before `to_anchor` is evaluated. You will not see `to_anchor` errors until all `from_anchor` errors are resolved.

> **Same-line edge case:** `to_anchor` is counted on lines **strictly after** the resolved `from_anchor` line — a `to_anchor` match that falls on the *same* line as the resolved start does **not** count and is not selectable. To produce a single-line span, use `from_anchor` alone with line-number addressing for the end, or use `from_line`/`to_line` with equal values.

**Progressive-disclosure example** (logical flow):

1. Caller: `from_anchor="bob"`, `to_anchor="joe"`, `new_content="sue\njane\nsmith"`
2. Tool errors: `"bob" found 3 times in file` → caller re-issues with `from_anchor_occurrence=2, from_anchor_total=3`
3. Tool errors: `"joe" found 2 times after the selected start` → caller re-issues with `to_anchor_occurrence=1, to_anchor_total=2`
4. Tool succeeds.

When line numbers are used (`from_line` / `to_line`), occurrence/total parameters are irrelevant and ignored.

---

## Tools Exposed

### 1. `read_file_range`

Read a contiguous span of a file, addressed either by **anchors** (primary) or by **line numbers** (fallback).

#### Parameters

| Name | Type | Required | Description |
|------|------|----------|-------------|
| `path` | string | yes | Absolute or workspace-relative path to the file |
| `project_root` | string | no | Sets (and remembers) the project root for resolving relative paths |
| `from_anchor` | string | no | Start reading from the matching line (inclusive). Mutually exclusive with `from_line`. |
| `to_anchor` | string | no | Stop reading at the matching line after the start (inclusive). Mutually exclusive with `to_line`. |
| `from_anchor_occurrence` | integer | no | Which occurrence of `from_anchor` to use (default: 1) |
| `from_anchor_total` | integer | no | Expected total occurrences in the file (default: 1) |
| `to_anchor_occurrence` | integer | no | Which occurrence of `to_anchor` after the start to use (default: 1) |
| `to_anchor_total` | integer | no | Expected total occurrences of `to_anchor` after the start. **Optional, no default:** if omitted, the ambiguity guard is skipped and the `to_anchor_occurrence`-th match after the start is selected; supply a value to re-enable the guard. |
| `from_line` | integer | no | 1-based line number to start from. Supports negative indexing (see [Line Numbering and Span Model](#line-numbering-and-span-model)): `-1` = last line, `-20` = 20th from end. Mutually exclusive with `from_anchor`. |
| `to_line` | integer | no | 1-based line number to stop at, inclusive. Supports negative indexing: `-1` = last line. Example: `from_line=-20, to_line=-1` reads the last 20 lines. Mutually exclusive with `to_anchor`. |
| `encoding` | string | no | File encoding. Default: `utf-8`. Pass `utf-8-sig` to strip a BOM. |
| `max_output_chars` | integer | no | Maximum number of characters of `content` the tool will return. If the resolved span exceeds this budget, the tool returns an `OUTPUT_TOO_LARGE` error (reporting the span's actual size) instead of a truncated body, so the caller can narrow the span or re-issue with a larger budget. Default: `100000`. |

> **Validation:** Supplying both `from_anchor` and `from_line` (or both `to_anchor` and `to_line`) for the same endpoint is an `INVALID_PARAMETERS` error. If the resolved start line is after the resolved end line, that is also an `INVALID_PARAMETERS` error.

#### Response

```json
{
  "content": "...the text of the matched span...",
  "from_line": 1490,
  "to_line": 1554,
  "total_file_lines": 1554,
  "encoding_used": "utf-8",
  "from_anchor_matched": "### Next Steps",
  "to_anchor_matched": null,
  "content_hash": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
  "warnings": ["to_line clamped from 9999 to 1554"]
}
```

- `content` — the raw text of the span, preserving original line endings (CRLF or LF as found on disk).
- `from_line` / `to_line` — the resolved 1-based line numbers of the span (after clamping).
- `total_file_lines` — total line count of the file.
- `encoding_used` — the encoding the file was opened with (echoes the `encoding` parameter; the tool does not auto-detect).
- `from_anchor_matched` / `to_anchor_matched` — the anchor strings that were resolved (`null` if line-number addressing was used).
- `content_hash` — SHA-256 hex digest of the **raw on-disk bytes** of the span (the exact bytes of the file from the first byte of `from_line` through the line terminator of `to_line`, before any decoding). Because it is computed over raw bytes, it is encoding-independent and detects any byte-level change. Pass this as `expected_content_hash` to `edit_file_range` to guard against stale edits.
- `warnings` — array of non-fatal advisory strings (e.g. clamping notices). **Omitted entirely when empty.**

---

### 2. `edit_file_range`

Replace a contiguous span of a file with new content, addressed by **anchors** (primary) or **line numbers** (fallback).

#### Parameters

| Name | Type | Required | Description |
|------|------|----------|-------------|
| `path` | string | yes | Absolute or workspace-relative path to the file |
| `project_root` | string | no | Sets (and remembers) the project root for resolving relative paths |
| `new_content` | string | yes | The replacement text. Written byte-for-byte (after encoding); caller is responsible for correct line endings and trailing newline. |
| `from_anchor` | string | no | Same semantics as `read_file_range`. Mutually exclusive with `from_line`. |
| `to_anchor` | string | no | Same semantics as `read_file_range`. Mutually exclusive with `to_line`. |
| `from_anchor_occurrence` | integer | no | Default: 1 |
| `from_anchor_total` | integer | no | Default: 1 |
| `to_anchor_occurrence` | integer | no | Default: 1 |
| `to_anchor_total` | integer | no | Optional, no default. If omitted, the ambiguity guard is skipped and the `to_anchor_occurrence`-th match after the start is selected; supply a value to re-enable the guard. |
| `from_line` | integer | no | Fallback: 1-based start line. Supports negative indexing. Mutually exclusive with `from_anchor`. |
| `to_line` | integer | no | Fallback: 1-based end line (inclusive). Supports negative indexing. Mutually exclusive with `to_anchor`. |
| `expected_content_hash` | string | no | SHA-256 hex digest of the span's current content (as returned by `read_file_range`). If provided and the current span does not match, the edit is **rejected** with a `HASH_MISMATCH` error. |
| `encoding` | string | no | Default: `utf-8` |

#### Staleness guard (`expected_content_hash`)

Recommended workflow:
1. Call `read_file_range` to get the span and its `content_hash`.
2. Pass that hash as `expected_content_hash` to `edit_file_range`.
3. If the file was modified between read and edit, the hash won't match and the edit is rejected cleanly.

Hash is computed as: SHA-256 of the **raw on-disk bytes** of the span (the exact file bytes from the first byte of `from_line` through the line terminator of `to_line`, before decoding). This is the same definition used by `read_file_range`'s `content_hash`, so a hash obtained from a read can be passed straight back. Being byte-based, it is encoding-independent and catches any byte-level change to the span.

Optional but strongly recommended for any edit that isn't purely an append.

#### Atomic write

1. Read the full file into memory.
2. Splice in `new_content` at the resolved span.
3. Write to a temp file in the same directory.
4. `fsync` the temp file.
5. Rename (atomic on all major OS) over the original.

#### Response

```json
{
  "success": true,
  "replaced_lines": 12,
  "new_lines": 8,
  "from_line": 1490,
  "to_line": 1501,
  "new_total_lines": 1618,
  "warnings": ["to_line clamped from 9999 to 1554"]
}
```

- `replaced_lines` — number of lines removed from the original span.
- `new_lines` — number of lines in `new_content`.
- `from_line` / `to_line` — the resolved span boundaries (before replacement).
- `new_total_lines` — total line count of the file after the edit.
- `warnings` — array of non-fatal advisory strings (e.g. clamping notices). **Omitted entirely when empty** (as shown, it is present only when there is at least one warning).

---

### 3. `insert_at`

Insert content at a single target location **without replacing any existing content**. The target line is identified by a single anchor or line number; `new_content` is spliced in **before or after** that line according to the `position` parameter. The target line itself is never modified or removed — this is a true insertion, not a replace.

**Anchor target:** The anchor resolves to a single target line (via `anchor_occurrence` / `anchor_total`, same progressive-disclosure rules as the other tools). `position` controls whether the new content lands immediately before or immediately after that line.

**Line number target:** Positive `N` targets line N. Negative values count from the end (`-1` = last line). `position` then controls before/after. To prepend at the very start of the file, use `line_number=1, position="before"`; to append at the very end, use `line_number=-1, position="after"` (or use the dedicated `prepend_to_file` / `append_to_file` tools).

#### Parameters

| Name | Type | Required | Description |
|------|------|----------|-------------|
| `path` | string | yes | Absolute or workspace-relative path to the file |
| `project_root` | string | no | Sets (and remembers) the project root for resolving relative paths |
| `new_content` | string | yes | Text to insert. Written byte-for-byte; caller is responsible for line endings (including any newline needed to keep the insertion on its own line). |
| `position` | string | no | Where to splice relative to the target line: `"before"` or `"after"`. Default: `"after"`. |
| `anchor` | string | no | The target line (substring match, case-sensitive). Mutually exclusive with `line_number`. |
| `anchor_occurrence` | integer | no | Which occurrence to use (default: 1) |
| `anchor_total` | integer | no | Expected total occurrences in the file (default: 1) |
| `line_number` | integer | no | Target line (positive = 1-based, negative = from end). Mutually exclusive with `anchor`. |
| `expected_content_hash` | string | no | SHA-256 hex digest of the **raw on-disk bytes** of the target line (including its line terminator). Rejected with `HASH_MISMATCH` if it doesn't match. |
| `encoding` | string | no | Default: `utf-8` |

> **Validation:** Supplying both `anchor` and `line_number` (or neither) is an `INVALID_PARAMETERS` error. `position` must be `"before"` or `"after"` if supplied.

#### Response

```json
{
  "success": true,
  "target_line": 42,
  "position": "after",
  "inserted_at_line": 43,
  "new_lines_inserted": 3,
  "new_total_lines": 1623,
  "warnings": ["line_number clamped from 9999 to 1554"]
}
```

- `target_line` — the resolved 1-based line number of the target (after negative-index conversion and clamping).
- `position` — the effective position used (`"before"` or `"after"`).
- `inserted_at_line` — the 1-based line number at which `new_content` begins after the splice (`target_line` for `"before"`, `target_line + 1` for `"after"`).
- `new_lines_inserted` — number of lines added.
- `new_total_lines` — total line count after the insert.
- `warnings` — array of non-fatal advisory strings (e.g. clamping notices). **Omitted entirely when empty.**

---

### 4. `prepend_to_file`

Insert content at the very beginning of a file. Pure byte concatenation — the caller supplies all newlines.

#### Parameters

| Name | Type | Required | Description |
|------|------|----------|-------------|
| `path` | string | yes | Path to the file |
| `project_root` | string | no | Sets (and remembers) the project root for resolving relative paths |
| `content` | string | yes | Text to prepend. Written byte-for-byte; caller is responsible for all line endings and spacing. |
| `ensure_newline_after` | boolean | no | If `true`, the tool inspects the file's dominant line-ending style (majority of `\r\n` vs `\n`; `\n` on tie) and inserts a **single line terminator** of that style between `content` and the original first line, but only if the boundary does not already end with one. This guarantees the original content starts on its own line without forcing the caller to manage the join. Default: `false`. |
| `encoding` | string | no | Default: `utf-8` |

#### Response

```json
{
  "success": true,
  "inserted_at_line": 1,
  "new_lines_added": 5,
  "new_total_lines": 1628,
  "warnings": []
}
```

- `inserted_at_line` — the 1-based line number at which `content` begins after the prepend (always `1`).
- `new_lines_added` — number of lines added (includes any separator added by `ensure_newline_after`).
- `new_total_lines` — total line count after the prepend.
- `warnings` — array of non-fatal advisory strings. **Omitted entirely when empty** (shown here for illustration only).

---

### 5. `append_to_file`

Append content to the end of a file. Pure byte concatenation — the caller supplies all newlines.

#### Parameters

| Name | Type | Required | Description |
|------|------|----------|-------------|
| `path` | string | yes | Path to the file |
| `project_root` | string | no | Sets (and remembers) the project root for resolving relative paths |
| `content` | string | yes | Text to append. Written byte-for-byte; caller is responsible for all line endings and spacing. |
| `ensure_newline_before` | boolean | no | If `true`, the tool inspects the file's dominant line-ending style (majority of `\r\n` vs `\n`; `\n` on tie) and inserts a **single line terminator** of that style between the original last line and `content`, but only if the file does not already end with one. This guarantees `content` starts on its own line without forcing the caller to manage the join. Default: `false`. |
| `encoding` | string | no | Default: `utf-8` |

#### Response

```json
{
  "success": true,
  "inserted_at_line": 1556,
  "new_lines_added": 5,
  "new_total_lines": 1620,
  "warnings": []
}
```

- `inserted_at_line` — the 1-based line number at which `content` begins after the append (includes any separator added by `ensure_newline_before`).
- `new_lines_added` — number of lines added (includes any separator added by `ensure_newline_before`).
- `new_total_lines` — total line count after the append.
- `warnings` — array of non-fatal advisory strings. **Omitted entirely when empty** (shown here for illustration only).

---

### 6. `strip_conflict_markers`

Remove all Git merge conflict markers from a file in a single operation, keeping both sides of every conflict (ours + theirs concatenated). This tool exists because conflict markers (`<<<<<<<`, `=======`, `>>>>>>>`) are notoriously difficult for diff-based and string-matching editing tools to handle — the marker characters are often interpreted as patch syntax or require pixel-perfect targeting. A single call strips every marker and reports exactly where they were.

Only standard two-way conflict markers are handled (not diff3 `|||||||` ancestor markers).

#### Marker patterns

A line is considered a conflict marker if it **starts with** one of these exact sequences:

| Marker | Characters | Role |
|--------|-----------|------|
| `<<<<<<<` | 7 less-than signs | Start of conflict (ours) |
| `=======` | 7 equals signs | Separator between ours and theirs |
| `>>>>>>>` | 7 greater-than signs | End of conflict (theirs) |

The remainder of the line (typically a space followed by a branch name) is ignored for matching purposes but the entire line is removed.

#### Parameters

| Name | Type | Required | Description |
|------|------|----------|-------------|
| `path` | string | yes | Absolute or workspace-relative path to the file |
| `project_root` | string | no | Sets (and remembers) the project root for resolving relative paths |
| `encoding` | string | no | File encoding. Default: `utf-8`. Pass `utf-8-sig` to strip a BOM. |

#### Behavior

1. Read the entire file into memory.
2. Scan every line. If a line starts with `<<<<<<<`, `=======`, or `>>>>>>>`, record its 1-based line number and remove the line entirely.
3. All non-marker lines (both "ours" and "theirs" content) are kept, concatenated in their original order.
4. Write the result atomically (temp file → fsync → rename).
5. If no conflict markers are found, the file is **not written** and the response indicates zero conflicts resolved.

#### Response

```json
{
  "success": true,
  "conflicts_resolved": 3,
  "marker_lines": {
    "<<<<<<<": [10, 45, 102],
    "=======": [15, 52, 110],
    ">>>>>>>": [20, 58, 115]
  },
  "original_total_lines": 460,
  "new_total_lines": 451
}
```

- `conflicts_resolved` — number of complete conflict blocks removed (i.e. the count of `<<<<<<<` markers found, which should equal the count of `>>>>>>>` markers in a well-formed file).
- `marker_lines` — object mapping each marker type to an array of 1-based line numbers where that marker was found (in the **original** file, before removal).
- `original_total_lines` — total line count of the file before stripping.
- `new_total_lines` — total line count of the file after stripping.
- `warnings` — array of non-fatal advisory strings. **Omitted entirely when empty.** A warning is emitted if the marker counts are unbalanced (e.g. more `<<<<<<<` than `>>>>>>>`), which indicates a malformed conflict region.

---

## Encoding Discipline

- All files are opened with the specified encoding (default `utf-8`). Em-dashes (`—`, U+2014), curly quotes, and other non-ASCII characters round-trip correctly **for new content**.
- **Existing corrupted content** (e.g. mojibake already on disk) is returned as-is. The tool cannot heal bytes that are already wrong. Practical discipline: **pick anchors that are ASCII-safe** (Markdown headers like `## Session 22`, `### Follow-ups` are ideal).
- The tool reports `encoding_used` in read responses (it echoes the requested encoding; it does not auto-detect).
- **Default discipline:** these files are expected to be Markdown or source code and therefore UTF-8-compatible in practice. The tool opens files as `utf-8` by default. If decoding fails, it returns `ENCODING_ERROR` and the caller can retry with an explicit `encoding` (e.g. `utf-8-sig`, `latin-1`). The tool does **not** silently fall back to a lossy codec, because that would corrupt anchors and hashes.
- `new_content` / `content` is written **byte-for-byte** after encoding. The tool does not normalize or auto-detect line-ending style (except when `ensure_newline_before` / `ensure_newline_after` is `true`).

---

## Anchor Selection Discipline (for AI callers)

Good anchors:
- Markdown section headers (`## Phase 10`, `### Task 10.11`)
- Unique prose phrases that appear exactly once in the file
- Pure ASCII (avoids the mojibake matching problem)

Bad anchors:
- Lines containing em-dashes, curly quotes, or other non-ASCII if the file has encoding issues
- Very short strings that appear many times (`- `, `**Status:**`)
- Line numbers (use `from_line`/`to_line` only as a fallback when no good textual anchor exists)

---

## Implementation Notes

### Language

Python 3.10+ preferred (already available in the project venv). The MCP SDK for Python (`mcp` package) handles the stdio JSON-RPC transport.

### Reading strategy (large-file handling)

This tool exists precisely because the native `read_file` tool chokes on large files, so the read path is designed to **stream rather than slurp** wherever possible:

- **Line/positive-index addressing:** the file is scanned line-by-line, accumulating only the bytes within the resolved span. The scan can stop as soon as `to_line` is passed.
- **Negative indexing:** a negative endpoint requires knowing the total line count `L` first. In that case the tool performs **one full streaming pass to count lines** (counting newline-terminated runs plus any trailing unterminated run), then a second streaming pass to collect the span. Counting does not hold the whole file in memory.
- **Anchor addressing:** anchors are resolved during a streaming scan that records matching line numbers; `from_anchor` is fully resolved before `to_anchor` counting begins (consistent with the resolution-order rule). When occurrence/total bookkeeping forces a full count, the scan runs to EOF.
- **Output budget:** before materializing `content`, the tool checks the span size against `max_output_chars`. If it would exceed the budget, it returns `OUTPUT_TOO_LARGE` (with the actual size) instead of building a huge string. This protects both memory and the host's token limits; the caller can narrow the span or raise `max_output_chars`.
- **Hashing during the read (no conflict with streaming):** `content_hash` is computed by feeding the **raw span bytes** into an incremental SHA-256 hasher (`hashlib.sha256().update(chunk)`) as those bytes stream past during span collection. The hasher is order-sensitive but stateless about total size, so it never needs the whole span in memory and adds no extra pass. Decoding bytes into the `content` string is a separate, parallel step and does **not** feed the hash — this is exactly why the hash is encoding-independent and stays identical whether computed during a read or recomputed during an edit's staleness check.

Edits still read the full file into memory to perform the atomic splice (see [Atomic write](#atomic-write)); the streaming optimization applies to reads. A practical soft ceiling for edits is noted in [Out of Scope](#out-of-scope).

### File structure

```
file_utils/
  server.py          # MCP server entry point
  file_ops.py        # all tool logic
  pyproject.toml     # uv-managed; single source of truth for dependencies
  README.md          # setup + VS Code / Claude Desktop config snippet
  SPEC.md            # this file
```

### VS Code / Kilo Code config snippet (to go in README.md)

```json
{
  "mcpServers": {
    "file_utils": {
      "command": "python",
      "args": ["/path/to/file_utils/server.py"],
      "env": {}
    }
  }
}
```

Coworkers copy this block into their `mcp_settings.json` (or equivalent) and point `args[0]` at their local copy of `server.py`.

---

## Error Codes

| Code | Meaning |
|------|---------|
| `FILE_NOT_FOUND` | Path does not exist |
| `ANCHOR_NOT_FOUND` | Anchor string not found in file (or not found after the resolved start, for `to_anchor`) |
| `ANCHOR_AMBIGUOUS` | Actual occurrence count does not match the supplied (or defaulted) total; error body includes the real count |
| `HASH_MISMATCH` | `expected_content_hash` does not match current span/target content |
| `ENCODING_ERROR` | File cannot be decoded with the specified encoding |
| `WRITE_ERROR` | Atomic write failed (disk full, permissions, etc.) |
| `OUTPUT_TOO_LARGE` | The resolved read span exceeds `max_output_chars`; error body includes the span's actual character size so the caller can narrow the span or raise the budget |
| `INVALID_PARAMETERS` | Both anchor and line number supplied for the same endpoint (or neither, where one is required); resolved start is after resolved end; relative path with no `project_root` set; invalid `position` value; or other parameter conflict |

---

## Out of Scope

- Binary files (images, compiled artifacts, zip files) — use the existing tools
- **Very large edits** — reads stream and stay memory-light (see [Reading strategy](#reading-strategy-large-file-handling)), but `edit_file_range` loads the full file into memory to perform the atomic splice. A soft ceiling of ~50 MB applies to *edits*; files larger than that should be handled with a different approach. Reads are bounded by `max_output_chars` rather than total file size.
- Regex anchors — substring match is sufficient and avoids regex injection; add regex as a future option if needed
- Diff/patch format output — out of scope; the caller gets the raw span and decides what to do with it
- Line-ending normalization — the tool writes content as-is (except the optional `ensure_newline_before`/`ensure_newline_after` guards on append/prepend)
