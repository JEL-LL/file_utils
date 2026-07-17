"""file_utils MCP — server entry point.

stdio-based MCP server exposing anchor-based file reading and editing tools.

Phase 7 wiring (see TODO.md / SPEC.md):

- Initializes the MCP stdio server using the ``mcp`` SDK low-level ``Server``.
- Registers all six tools (``read_file_range``, ``edit_file_range``,
  ``insert_at``, ``prepend_to_file``, ``append_to_file``,
  ``strip_conflict_markers``) with JSON schemas matching the spec's parameter
  tables.
- Routes the optional ``project_root`` parameter into shared session state on
  every call (handled by :mod:`file_ops`, which records it via ``resolve_path``).
- Maps raised :class:`file_ops.ContextReadError` into structured MCP error
  responses carrying the spec's error codes (and structured ``details``).
- Provides a ``main()`` entry point for ``python server.py`` / ``uvx`` /
  ``uv run``.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Callable

import mcp.types as types
from mcp.server.lowlevel import NotificationOptions, Server
from mcp.server.models import InitializationOptions
from mcp.server.stdio import stdio_server

import file_ops
from file_ops import ContextReadError

SERVER_NAME = "file_utils"
SERVER_VERSION = "0.1.0"

server: Server = Server(SERVER_NAME)


# ---------------------------------------------------------------------------
# Shared JSON-schema fragments
# ---------------------------------------------------------------------------

# Properties shared by the anchor/line-addressed tools (read + edit).
_PATH_PROP = {
    "type": "string",
    "description": "Absolute or workspace-relative path to the file.",
}
_PROJECT_ROOT_PROP = {
    "type": "string",
    "description": (
        "Sets (and remembers) the project root for resolving relative paths "
        "for this and subsequent calls in the session."
    ),
}
_ENCODING_PROP = {
    "type": "string",
    "description": "File encoding. Default: utf-8. Pass utf-8-sig to strip a BOM.",
    "default": "utf-8",
}

_SPAN_ANCHOR_PROPS: dict[str, Any] = {
    "from_anchor": {
        "type": "string",
        "description": (
            "Start at the matching line (inclusive, substring, case-sensitive). "
            "Mutually exclusive with from_line."
        ),
    },
    "to_anchor": {
        "type": "string",
        "description": (
            "Stop at the matching line after the start (inclusive). Mutually "
            "exclusive with to_line."
        ),
    },
    "from_anchor_occurrence": {
        "type": "integer",
        "description": "Which occurrence of from_anchor to use (1-based).",
        "default": 1,
    },
    "from_anchor_total": {
        "type": "integer",
        "description": "Expected total occurrences of from_anchor in the file.",
        "default": 1,
    },
    "to_anchor_occurrence": {
        "type": "integer",
        "description": "Which occurrence of to_anchor (after the start) to use.",
        "default": 1,
    },
    "to_anchor_total": {
        "type": "integer",
        "description": (
            "Expected total occurrences of to_anchor after the start. Optional: "
            "if omitted, the ambiguity guard is skipped and the "
            "to_anchor_occurrence-th match after the start is selected. Supply a "
            "value to re-enable the guard (ANCHOR_AMBIGUOUS on mismatch)."
        ),
    },
    "from_line": {
        "type": "integer",
        "description": (
            "1-based start line. Supports negative indexing (-1 = last line). "
            "Mutually exclusive with from_anchor."
        ),
    },
    "to_line": {
        "type": "integer",
        "description": (
            "1-based end line, inclusive. Supports negative indexing. Mutually "
            "exclusive with to_anchor."
        ),
    },
}


def _tool_definitions() -> list[types.Tool]:
    """Return the six tool definitions with spec-matching JSON schemas."""
    read_props: dict[str, Any] = {
        "path": _PATH_PROP,
        "project_root": _PROJECT_ROOT_PROP,
        **_SPAN_ANCHOR_PROPS,
        "encoding": _ENCODING_PROP,
        "max_output_chars": {
            "type": "integer",
            "description": (
                "Maximum number of characters of content to return. If the "
                "resolved span exceeds this budget, OUTPUT_TOO_LARGE is returned "
                "(reporting the actual size) instead of a truncated body."
            ),
            "default": file_ops.DEFAULT_MAX_OUTPUT_CHARS,
        },
    }

    edit_props: dict[str, Any] = {
        "path": _PATH_PROP,
        "project_root": _PROJECT_ROOT_PROP,
        "new_content": {
            "type": "string",
            "description": (
                "Replacement text, written byte-for-byte after encoding. The "
                "caller is responsible for correct line endings and trailing "
                "newline."
            ),
        },
        **_SPAN_ANCHOR_PROPS,
        "expected_content_hash": {
            "type": "string",
            "description": (
                "SHA-256 hex digest of the span's current raw bytes (as returned "
                "by read_file_range). If provided and the current span does not "
                "match, the edit is rejected with HASH_MISMATCH."
            ),
        },
        "encoding": _ENCODING_PROP,
    }

    insert_props: dict[str, Any] = {
        "path": _PATH_PROP,
        "project_root": _PROJECT_ROOT_PROP,
        "new_content": {
            "type": "string",
            "description": (
                "Text to insert, written byte-for-byte. The caller is responsible "
                "for any line endings needed to keep the insertion on its own line."
            ),
        },
        "position": {
            "type": "string",
            "enum": ["before", "after"],
            "description": "Where to splice relative to the target line.",
            "default": "after",
        },
        "anchor": {
            "type": "string",
            "description": (
                "Target line (substring, case-sensitive). Mutually exclusive with "
                "line_number."
            ),
        },
        "anchor_occurrence": {
            "type": "integer",
            "description": "Which occurrence of anchor to use (1-based).",
            "default": 1,
        },
        "anchor_total": {
            "type": "integer",
            "description": "Expected total occurrences of anchor in the file.",
            "default": 1,
        },
        "line_number": {
            "type": "integer",
            "description": (
                "Target line (positive = 1-based, negative = from end). Mutually "
                "exclusive with anchor."
            ),
        },
        "expected_content_hash": {
            "type": "string",
            "description": (
                "SHA-256 hex digest of the target line's raw bytes (including its "
                "terminator). Rejected with HASH_MISMATCH if it doesn't match."
            ),
        },
        "encoding": _ENCODING_PROP,
    }

    prepend_props: dict[str, Any] = {
        "path": _PATH_PROP,
        "project_root": _PROJECT_ROOT_PROP,
        "content": {
            "type": "string",
            "description": (
                "Text to prepend, written byte-for-byte. The caller is responsible "
                "for all line endings and spacing."
            ),
        },
        "ensure_newline_after": {
            "type": "boolean",
            "description": (
                "If true, insert a single dominant-style line terminator between "
                "content and the original first line, but only if the boundary "
                "lacks one."
            ),
            "default": False,
        },
        "encoding": _ENCODING_PROP,
    }

    append_props: dict[str, Any] = {
        "path": _PATH_PROP,
        "project_root": _PROJECT_ROOT_PROP,
        "content": {
            "type": "string",
            "description": (
                "Text to append, written byte-for-byte. The caller is responsible "
                "for all line endings and spacing."
            ),
        },
        "ensure_newline_before": {
            "type": "boolean",
            "description": (
                "If true, insert a single dominant-style line terminator between "
                "the original last line and content, but only if the file lacks a "
                "trailing one."
            ),
            "default": False,
        },
        "encoding": _ENCODING_PROP,
    }

    return [
        types.Tool(
            name="read_file_range",
            description=(
                "Read a contiguous span of a file, addressed by anchors (primary) "
                "or line numbers (fallback). Streams large files and returns a "
                "content_hash for staleness-guarded edits."
            ),
            inputSchema={
                "type": "object",
                "properties": read_props,
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="edit_file_range",
            description=(
                "Replace a contiguous span of a file with new content, addressed "
                "by anchors (primary) or line numbers (fallback). Optional "
                "expected_content_hash guards against stale edits; writes atomically. "
                "IMPORTANT: the from_anchor line and the to_anchor line are BOTH "
                "included in the replaced span — they are consumed, not preserved. "
                "If you want to keep the boundary lines, you must include them "
                "verbatim in new_content. Common mistake: anchoring on the last "
                "line of content you want to keep and then omitting it from "
                "new_content — that line will be silently dropped."
            ),
            inputSchema={
                "type": "object",
                "properties": edit_props,
                "required": ["path", "new_content"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="insert_at",
            description=(
                "Insert content before or after a single target line (anchor or "
                "line number) without replacing existing content. Writes atomically."
            ),
            inputSchema={
                "type": "object",
                "properties": insert_props,
                "required": ["path", "new_content"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="prepend_to_file",
            description=(
                "Insert content at the very beginning of a file (byte "
                "concatenation). Optional ensure_newline_after. Writes atomically."
            ),
            inputSchema={
                "type": "object",
                "properties": prepend_props,
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="append_to_file",
            description=(
                "Append content to the end of a file (byte concatenation). "
                "Optional ensure_newline_before. Writes atomically."
            ),
            inputSchema={
                "type": "object",
                "properties": append_props,
                "required": ["path", "content"],
                "additionalProperties": False,
            },
        ),
        types.Tool(
            name="strip_conflict_markers",
            description=(
                "Remove all Git merge conflict markers (<<<<<<< , =======, "
                ">>>>>>>) from a file in a single operation, keeping both sides "
                "of every conflict. Reports which lines the markers were on and "
                "how many conflicts were resolved. Writes atomically."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "path": _PATH_PROP,
                    "project_root": _PROJECT_ROOT_PROP,
                    "encoding": _ENCODING_PROP,
                },
                "required": ["path"],
                "additionalProperties": False,
            },
        ),
    ]


# Map each tool name to the file_ops callable that implements it. Every
# file_ops tool takes ``path`` positionally and the rest as keyword arguments,
# and each records/honors ``project_root`` via the shared SESSION on the way in.
_DISPATCH: dict[str, Callable[..., dict[str, object]]] = {
    "read_file_range": file_ops.read_file_range,
    "edit_file_range": file_ops.edit_file_range,
    "insert_at": file_ops.insert_at,
    "prepend_to_file": file_ops.prepend_to_file,
    "append_to_file": file_ops.append_to_file,
    "strip_conflict_markers": file_ops.strip_conflict_markers,
}


@server.list_tools()
async def list_tools() -> list[types.Tool]:
    """Advertise the six file_utils tools to the host."""
    return _tool_definitions()


def _success_result(payload: dict[str, object]) -> types.CallToolResult:
    """Build a successful CallToolResult carrying ``payload`` as JSON."""
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(payload, indent=2))],
        structuredContent=payload,
        isError=False,
    )


def _error_result(error: ContextReadError) -> types.CallToolResult:
    """Build an error CallToolResult carrying the spec's structured error body."""
    payload = error.to_dict()
    return types.CallToolResult(
        content=[types.TextContent(type="text", text=json.dumps(payload, indent=2))],
        structuredContent={"error": payload},
        isError=True,
    )


@server.call_tool()
async def call_tool(name: str, arguments: dict[str, Any]) -> types.CallToolResult:
    """Dispatch a tool call to the matching :mod:`file_ops` implementation.

    The optional ``project_root`` argument is passed straight through to the
    ``file_ops`` function, which records it into the shared session state via
    ``resolve_path``. Raised :class:`ContextReadError` instances are mapped to
    structured MCP error results carrying the spec's error codes; any other
    unexpected exception is surfaced as a generic ``WRITE_ERROR``-style failure
    so the host always receives a structured body.
    """
    func = _DISPATCH.get(name)
    if func is None:
        return _error_result(
            ContextReadError("INVALID_PARAMETERS", f"Unknown tool: {name!r}.")
        )

    args = dict(arguments or {})
    path = args.pop("path", None)

    try:
        if path is None or not isinstance(path, str):
            raise ContextReadError(
                "INVALID_PARAMETERS", "A non-empty string 'path' is required."
            )
        # file_ops functions take `path` positionally and the rest as keywords
        # (including project_root, which they route into shared session state).
        result = func(path, **args)
    except ContextReadError as exc:
        return _error_result(exc)
    except TypeError as exc:
        # Unexpected/extra keyword or wrong argument type for the tool.
        return _error_result(
            ContextReadError("INVALID_PARAMETERS", f"Invalid arguments for {name!r}: {exc}")
        )

    return _success_result(result)


async def _serve() -> None:
    """Run the stdio MCP server until the host closes the pipe."""
    init_options = InitializationOptions(
        server_name=SERVER_NAME,
        server_version=SERVER_VERSION,
        capabilities=server.get_capabilities(
            notification_options=NotificationOptions(),
            experimental_capabilities={},
        ),
    )
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, init_options)


def main() -> None:
    """Entry point for `python server.py`, `uvx file-utils`, and `uv run`."""
    asyncio.run(_serve())


if __name__ == "__main__":
    main()
