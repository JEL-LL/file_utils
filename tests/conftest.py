"""Pytest configuration and shared fixtures for the file_utils test suite.

The project is laid out as flat top-level modules (server.py, file_ops.py) at
the repository root, so ensure that root is on sys.path for imports like
`import file_ops` from within the tests package.

Shared fixtures (a clean session, a tmp-file factory, and ready-made LF/CRLF
sample files) live here and are used across the Phase 8 suite.
"""

from __future__ import annotations

import os
import sys

import pytest

# Make the repository root importable so tests can `import file_ops` / `server`.
_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

import file_ops  # noqa: E402  (import after sys.path tweak)


@pytest.fixture(autouse=True)
def clean_session():
    """Reset the module-global session ``project_root`` around every test.

    The MCP server keeps an in-memory ``project_root`` per process; tests must
    not leak that state into one another, so we clear it before and after.
    """
    file_ops.SESSION.clear()
    yield
    file_ops.SESSION.clear()


@pytest.fixture
def write_bytes(tmp_path):
    """Return a factory that writes raw bytes to a temp file and returns its path.

    Bytes are written with no newline translation so CRLF/LF fixtures survive
    exactly as specified.
    """

    counter = {"n": 0}

    def _write(data: bytes, name: str | None = None) -> str:
        if name is None:
            counter["n"] += 1
            name = f"sample_{counter['n']}.txt"
        p = tmp_path / name
        p.write_bytes(data)
        return str(p)

    return _write


@pytest.fixture
def lf_file(write_bytes):
    """A 5-line LF file: lines 'alpha'..'epsilon', trailing newline."""
    return write_bytes(b"alpha\nbravo\ncharlie\ndelta\nepsilon\n", "lf.txt")


@pytest.fixture
def crlf_file(write_bytes):
    """A 3-line CRLF file with a trailing CRLF."""
    return write_bytes(b"one\r\ntwo\r\nthree\r\n", "crlf.txt")
