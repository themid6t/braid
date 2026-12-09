# braid v1 scope

braid is a tiny, standalone DAG runner for fixed automations: a JSON definition of typed steps (`tool`, `code`, `agent`) that the engine runs in dependency order. It is a standalone take on an "Automations" design written for a larger product; only the engine parts that make sense on one machine are in scope.

## In scope (follow the source design's semantics exactly)

**Definition**: `{"inputs": {...}, "nodes": {id: node}}`. A definition is pinned by its digest (sha256 of canonical JSON); every run records the digest it ran.

**Templates**
- `{{inputs.x}}` and `{{node.output.a.b}}` are the only way data moves; array indexes are written `.0`.
- A string that is exactly one reference passes the value with its type. A reference inside longer text becomes text (strings as is, anything else as compact JSON).
- A reference to a missing path fails the step (`template_missing`).
- `{{node.output…?}}` (trailing `?`) is optional: if the node was skipped or the path is missing it resolves to `null`.
- No expression language.
- Edges come from references (in `args`, `inputs`, `prompt` and `when`) and from `after: [node ids]` (ordering edge, no data).

**Conditions and skipping**
- `when` is one comparison `{path, op, value}` (`== != > >= < <= exists`) or `{"all": [...]}` / `{"any": [...]}`. Its paths are edges. A root step's `when` is evaluated at start against `inputs`. A type mismatch is false, never an error.
- A false `when` marks the step `skipped`.
- A step whose data parents (non-`after` edges) are all `skipped` is skipped.
- An `after` edge is satisfied by a parent that is `done`, `skipped` or `resolved`.
- A non-optional reference to a skipped parent fails the step (`template_missing`); validation warns about it.

**Validation** (`braid validate`, and before every run): every problem returned with its node and field.
- references resolve to `inputs` or a node; no cycles (Kahn's sort, report cycle members); node ids match `^[a-z][a-z0-9_]{0,39}$`;
- each `tool` step names a registered tool and its literal args include the tool's required keys;
- `agent` step `schema` is an object schema;
- limits: MAX_NODES 50, MAX_DEPTH 20, MAX_DEFINITION_BYTES 256 KB, MAX_CODE_BYTES 64 KB per step.

**Steps**: JSON in, JSON out, a timeout, a retry rule and an output cap (STEP_OUTPUT_MAX_BYTES 10 MB, larger fails `output_too_large`).
- `tool`: calls a tool from a local registry. Each tool declares `effect` (`read` or `write`) and required args. Built-ins: `echo` (read, returns its args), `read_file` (read), `write_file` (write), `http_get` (read, stdlib urllib). Timeout 120 s.
- `code`: runs a Python script as a subprocess in its own directory `<runs_dir>/<run_id>/<node>-<attempt>/`. The engine writes `input.json`; the script reads it and writes `output.json`, which becomes the output. stdout+stderr are kept only as a log file. Timeout default 300 s, max 900 s (`timeout_seconds`), killed at timeout.
- `agent`: one Claude call with the Anthropic Python SDK: the prompt, the resolved inputs as clearly delimited untrusted data (at most AGENT_INPUT_MAX_BYTES 200 KB), and structured output via `output_config={"format": {"type": "json_schema", "schema": ...}}` on `client.messages.create`. Default model `claude-haiku-5-5` (the "light model"), overridable per step with `model`. No tools. Output not matching the schema is retried once, then `schema_mismatch`. Check `stop_reason` (`refusal`) before reading content. Timeout 120 s. The client must be injectable so tests never call the network.

**Running**
- Step states: `pending ready running done skipped failed needs_attention cancelled resolved`.
- Ready steps run concurrently, at most MAX_CONCURRENCY 4 at once (thread pool).
- Retries:
  | Step | On error |
  |---|---|
  | `tool`, read | up to 3 attempts, backoff 5 s, 30 s, 120 s |
  | `tool`, write | no automatic retry, `needs_attention` |
  | `code` | no automatic retry, `needs_attention` |
  | `agent` | up to 2 attempts |
  Backoff durations must be scalable to zero for tests.
- Every attempt counts toward MAX_RUN_STEPS 200.
- A failed step fails the run once the active steps settle; steps not yet started are cancelled. `needs_attention` on any step makes the run `needs_attention` once the rest settle. Otherwise the run is `completed`.
- `braid resolve <run> <node>` marks a `needs_attention` step `resolved` (output `null`) for the record. Re-running continuation is out of scope.
- Each run writes `<runs_dir>/<run_id>/run.json`: digest, inputs, run state, and per step: state, attempts, started/finished, error class, output (or a pointer to `<node>.output.json` when above 64 KB).

**CLI**: `braid validate FLOW.json`, `braid run FLOW.json [--input key=value ...] [--runs-dir DIR]` (prints a per-step table and the run state; exit 0 only when completed), `braid show RUN_DIR`.
`--agent-fake` makes `agent` steps return the smallest value matching their schema (0, "", false, [], and objects with their required keys) without calling the API, so examples and demos run offline.

**Example**: `examples/invoices/` mirroring the source example: read local sample emails (`read_file`), extract rows with a `code` step, classify overdue with an `agent` step, write a summary with `write_file` only `when` overdue_count > 0.

## Out of scope (v1)
Postgres and its claim/lease/slot machinery, approvals and arming, vault secrets, connectors (Composio/MCP), triggers and scheduling, budgets, telemetry, the `pure` WASI runtime, rate-limit (429) backoff, a UI.

## Constraints
- Python 3.12+, managed with `uv`. Standard library only, plus `anthropic` (imported lazily, only for `agent` steps) and `pytest` for tests.
- Small: aim for a few hundred lines of engine code. No plugin frameworks, no class hierarchies for one implementation.
