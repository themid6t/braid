# braid

A tiny standalone DAG runner: JSON-defined automations of `tool`, `code` and `agent` steps. Scope and semantics: `docs/scope.md`.

- `src/braid/`: engine (definition, templates, validation, scheduler, step kinds, CLI)
- `tests/`: pytest suite; the agent step is tested with a fake client, never the network
- `examples/`: runnable example flows

## Kiln
- build: none
- lint: uv run --with ruff ruff check .
- test: uv run pytest -q
- run: uv run braid run examples/invoices/flow.json --input since=2026-11-01 --agent-fake
- protected: docs/scope.md
- autonomy: high
- pr: no
