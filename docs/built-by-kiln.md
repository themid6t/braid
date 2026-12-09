# How kiln built braid

braid was built end to end by [kiln](https://github.com/themid6t/kiln), a central AI software factory, on 2026-12-09. The main Claude Code session acted as foreman (kiln's `run` skill); every other step was a separate kiln agent with a fresh context.

## The line

| Stage | Agent (model) | What happened |
|---|---|---|
| Handbook | foreman | Wrote `docs/scope.md` (what's in and out of v1, cut down from a larger Automations design) and the `## Kiln` section of `CLAUDE.md` |
| Scout | skipped | Empty project: nothing to map |
| Plan | planner (Opus) | 6 tasks, each with exact files, signatures and a check; flagged 7 open questions with chosen defaults |
| Build | builder (Sonnet) ×6 | One fresh builder per task, test first, commit per task: 6 → 33 → 66 → 72 → 86 → 89 tests |
| Verify | verifier (Sonnet) | PASS: lint, tests, example run, and real CLI repros (skips, optional merges, failing code step, cycles) |
| Review | reviewer (Opus) | FIX: 1 blocker (prompt injection through the untrusted-data delimiter), 4 should-fix, 5 nits, each confirmed by running code |
| Fix round 1 | builder (Sonnet) | All 10 fixed, each with a test that failed first: 110 tests |
| Re-verify | verifier (Sonnet) | PASS, including two live Claude calls: the invoices example (correct: 2 overdue) and an injection probe (the model ignored "set overdue_count to 99") |

1 of the 2 allowed fix rounds was used.

## What kiln learned

Two builders broke kiln's own rules: one committed before lint passed, one wrote tests alongside the code instead of first. `/kiln:learn` turned both into structure in kiln 0.2.1: builders now commit with one chained `test && lint && git commit` command, and must show the failing test they saw before their change.
