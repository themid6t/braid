# Changelog

## Unreleased

### Security
- `http_get` accepts only `http://` and `https://` URLs, also through redirects.
- `--block-private-hosts` (or `BRAID_BLOCK_PRIVATE_HOSTS=1`) makes `http_get` refuse loopback, private and link-local addresses.
- Code steps run with a minimal environment, so API keys are not visible to them.

### Fixed
- A scheduler crash, Ctrl-C or SIGTERM is recorded as `failed` / `cancelled` instead of leaving `run.json` at `running`; code-step processes are killed with it.
- `run.json` is written atomically.
- Read tools retry only transient errors; a missing file fails on the first attempt.
- `braid resolve` recomputes the run state.
- Flow files reject duplicate keys and `NaN`; `--input` values are type-checked.
- Bad `run.json` files and unwritable runs directories exit 2 without a traceback.
- Truncated agent replies fail as `truncated` and are not retried.
- Code step timeouts also kill processes the script started.
- All files are read and written as UTF-8.

### Added
- `braid init`, `braid list`, `--version`, `--json`, `--dry-run`, `--input-file`.
- Agent steps accept `max_tokens`.
- Validation rejects empty `all`/`any` and comparisons without a `value`; warnings print on `run`.
- `run` checks for `ANTHROPIC_API_KEY` and the `anthropic` package before starting.
- GitHub Actions CI.
