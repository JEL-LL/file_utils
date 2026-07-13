# AGENTS.md — Conventions for AI agents working in this repo

This file documents the working conventions any AI agent (or human) must follow
when making changes in the `file_utils` MCP project. Read it before starting
work. See [`SPEC.md`](SPEC.md) for the design and [`TODO.md`](TODO.md) for the
phased implementation plan.

---

## 1. Always use `uv`

This project is managed with [`uv`](https://docs.astral.sh/uv/). **Do not** call
`python`, `pip`, or `pytest` directly — always go through `uv` so the correct
environment and dependencies (from [`pyproject.toml`](pyproject.toml)) are used.

`uv` installs to `C:\Users\<you>\.local\bin` (added to PATH by the installer).
A newly opened terminal will have `uv` / `uvx` on PATH; an already-open terminal
may need to be reopened first. If `uv` is not yet installed, install it with the
official Astral installer:

```powershell
powershell -ExecutionPolicy ByPass -Command "irm https://astral.sh/uv/install.ps1 | iex"
```

Common commands:

| Task | Command |
|------|---------|
| Run the server | `uv run server.py` |
| Run the test suite | `uv run --extra dev pytest` |
| Run tests quietly | `uv run --extra dev pytest -q` |
| Add a dependency | `uv add <package>` |
| Sync the environment | `uv sync --extra dev` |

> Note: system commands are issued in **cmd**, not PowerShell (except the one-off
> `uv` install command above, which uses PowerShell explicitly).

---

## 2. Check in changes after each completed task

After **each** task/phase from [`TODO.md`](TODO.md) is complete and verified
(tests green via `uv run --extra dev pytest`), commit the changes to version
control before moving on. Keep commits scoped to one logical task so history maps
cleanly onto the phased plan.

Typical flow once a task is done:

```cmd
git add -A
git commit -m "Phase N: <short description of what was completed>"
```

Guidelines:
- Commit only after the relevant tests pass.
- Use a clear, present-tense message referencing the phase/task.
- Update the corresponding checkbox in [`TODO.md`](TODO.md) in the same commit.
- Do not bundle unrelated changes into a single commit.

---

## 3. Follow the spec and plan

- [`SPEC.md`](SPEC.md) is the source of truth for behavior, parameters,
  responses, and error codes. Match it exactly.
- [`TODO.md`](TODO.md) defines the build order; phases build on one another.
- Prefer the shared helpers in [`file_ops.py`](file_ops.py); keep the five tools
  thin once the core is in place.

---

## 4. Limit file writes to 500 lines at a time

Do **not** write more than 500 lines to a file in a single write operation.
Large writes risk hitting the model's output token limit mid-file, which can
truncate or corrupt the result. When a file needs to be larger than 500 lines,
build it up incrementally: write an initial chunk (≤ 500 lines), then append the
remaining sections with subsequent targeted edits.
