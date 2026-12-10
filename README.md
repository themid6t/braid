# braid

A small runner for JSON DAG flows. A flow is a set of nodes of three kinds: `tool` (built-in `read_file`, `write_file`, `http_get`), `code` (a Python script run as a subprocess) and `agent` (one Claude call returning schema-checked JSON). Steps pass data with `{{node.output.field}}` templates, can be gated with `when`, run in parallel where the graph allows, and each run is recorded in `runs/<run_id>/run.json`. The full spec is `docs/scope.md`.

## Install

```
uv sync
```

Real `agent` steps need `ANTHROPIC_API_KEY`. Use `--agent-fake` to run offline.

## Commands

```
uv run braid validate FLOW
uv run braid run FLOW [--input key=value ...] [--runs-dir DIR] [--agent-fake]
uv run braid show RUN_DIR
uv run braid resolve RUN_DIR NODE    # mark a needs_attention step resolved
uv run braid init [PATH]             # write a starter flow
uv run braid list [--runs-dir DIR]   # list past runs
```

`run` also takes `--input-file FILE.json` (inputs as a JSON object; `--input` wins), `--dry-run` (show the order of steps, run nothing), `--block-private-hosts` and `--json`. `validate`, `show` and `list` take `--json`. `braid --version` prints the version.

`run` exits 0 only if the run completed; 2 for bad inputs, an invalid flow or an unwritable runs dir; 130 after Ctrl-C (the run is recorded as `cancelled`). Validation warnings are printed to stderr.

Agent steps accept an optional `max_tokens` (default 4096, max 64000). A reply cut off by the limit fails as `truncated` without a retry. `run` checks for `ANTHROPIC_API_KEY` and the `anthropic` package before starting. Code steps run in their own process group, so a timeout also stops anything the script started.

Safety notes: `http_get` only accepts `http://` and `https://` URLs. Code steps run with a minimal environment (`PATH`, `HOME`, `LANG`, ...), so API keys in your shell are not visible to them. `run.json` stores inputs and outputs as plain text, so don't pass secrets as `--input`.

## Example

From the repo root:

```
uv run braid validate examples/invoices/flow.json
uv run braid run examples/invoices/flow.json --input since=2026-11-01 --agent-fake
```

The flow reads sample emails, extracts invoices with a code step, has an agent count the overdue ones, and writes a summary only if any are overdue (`post` is `skipped` under `--agent-fake`).

## Out of scope

Postgres, claims, leases and slots; approvals; vault; connectors; triggers and scheduling; budgets; telemetry; UI; re-running or continuing a run after `resolve`; cancelling a run from outside; full JSON Schema validation.

## How it was built

braid was built end to end by [kiln](https://github.com/themid6t/kiln), an AI software factory for Claude Code. See [docs/built-by-kiln.md](docs/built-by-kiln.md).

## License

MIT. See [LICENSE](LICENSE).
