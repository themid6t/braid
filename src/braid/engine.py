"""Scheduler: runs a validated flow on a thread pool and records it in run.json."""

import json
import secrets
import threading
import time
from concurrent.futures import FIRST_COMPLETED, Future, wait
from datetime import UTC, datetime
from pathlib import Path

from braid.flow import digest, edges, eval_when, format_issue, resolve, validate
from braid.steps import (
    CODE_TIMEOUT_DEFAULT,
    DEFAULT_MODEL,
    STEP_OUTPUT_MAX_BYTES,
    TOOL_TIMEOUT,
    TOOLS,
    StepError,
    default_client,
    fake_value,
    run_agent,
    run_code,
    run_tool,
)

MAX_CONCURRENCY = 4
MAX_RUN_STEPS = 200
STEP_OUTPUT_INLINE_BYTES = 64 * 1024
BACKOFF = (5, 30)  # waits before attempts 2 and 3
FINAL = {"template_missing", "output_too_large", "input_too_large", "refusal", "max_run_steps"}
SETTLED = {"done", "skipped", "resolved"}
TERMINAL = {"done", "skipped", "failed", "needs_attention", "cancelled", "resolved"}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _attempt(node_id, node, inputs, outputs, run_dir, attempt, client, agent_fake):
    """One attempt of one step; runs in a worker thread."""
    kind = node["kind"]
    if kind == "tool":
        return run_tool(node["tool"], resolve(node.get("args", {}), inputs, outputs))
    if kind == "code":
        return run_code(
            node["code"],
            resolve(node.get("inputs", {}), inputs, outputs),
            run_dir / f"{node_id}-{attempt}",
            node.get("timeout_seconds", CODE_TIMEOUT_DEFAULT),
        )
    prompt = resolve(node["prompt"], inputs, outputs)
    data = resolve(node.get("inputs", {}), inputs, outputs)
    if agent_fake:
        return fake_value(node["schema"])
    return run_agent(prompt, data, node["schema"], node.get("model", DEFAULT_MODEL), client)


def _spawn(fn, *args) -> Future:
    """Run fn on a daemon thread (a hung tool must not block exit); the result lands in a Future."""
    fut: Future = Future()

    def target():
        try:
            fut.set_result(fn(*args))
        except BaseException as e:  # noqa: BLE001 - handed to the scheduler
            fut.set_exception(e)

    threading.Thread(target=target, daemon=True).start()
    return fut


def _write(run_dir: Path, rec: dict, sizes: dict) -> None:
    steps = {}
    for nid, s in rec["steps"].items():
        s = dict(s)
        if sizes.get(nid, 0) > STEP_OUTPUT_INLINE_BYTES:
            ref = run_dir / f"{nid}.output.json"
            if not ref.exists():
                ref.write_text(json.dumps(s["output"], indent=2))
            s["output"], s["output_ref"] = None, ref.name
        steps[nid] = s
    (run_dir / "run.json").write_text(json.dumps({**rec, "steps": steps}, indent=2))


def run(defn, inputs, runs_dir, *, client=None, agent_fake=False, backoff_scale=1.0):
    errors = [i for i in validate(defn) if i["level"] == "error"]
    if errors:
        raise ValueError("; ".join(map(format_issue, errors)))
    nodes = defn["nodes"]
    run_id = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"
    run_dir = Path(runs_dir) / run_id
    run_dir.mkdir(parents=True)
    rec = {
        "run_id": run_id,
        "digest": digest(defn),
        "inputs": inputs,
        "state": "running",
        "started": _now(),
        "finished": None,
        "steps": {
            nid: {"kind": n["kind"], "state": "pending", "attempts": 0, "started": None,
                  "finished": None, "error": None, "message": None, "output": None}
            for nid, n in nodes.items()
        },
    }
    steps = rec["steps"]
    parents = {nid: edges(n) for nid, n in nodes.items()}
    outputs: dict = {}  # done step id -> output
    ready_at: dict = {}  # step id -> monotonic time it may start
    active: dict = {}  # future -> step id
    deadlines: dict = {}  # tool step id -> monotonic time its attempt times out
    started = 0  # attempts so far, run-wide
    sizes: dict = {}  # done step id -> serialised output bytes
    written = None

    def set_state(nid, state):
        steps[nid]["state"] = state
        if state in TERMINAL:
            steps[nid]["finished"] = _now()

    def flush():
        nonlocal written
        sig = json.dumps([(s["state"], s["attempts"]) for s in steps.values()])
        if sig != written:
            written = sig
            _write(run_dir, rec, sizes)

    def settle():
        changed = True
        while changed:
            changed = False
            for nid, s in steps.items():
                if s["state"] != "pending":
                    continue
                data, after = parents[nid]
                if any(steps[p]["state"] not in SETTLED for p in data | after):
                    continue
                when = nodes[nid].get("when")
                all_skipped = bool(data) and all(steps[p]["state"] == "skipped" for p in data)
                if all_skipped or (when is not None and not eval_when(when, inputs, outputs)):
                    set_state(nid, "skipped")
                else:
                    set_state(nid, "ready")
                    ready_at[nid] = time.monotonic()
                changed = True

    def finish(nid, fut):
        s, node = steps[nid], nodes[nid]
        try:
            out = fut.result()
            size = len(json.dumps(out).encode())
            if size > STEP_OUTPUT_MAX_BYTES:
                raise StepError("output_too_large")
        except Exception as e:  # noqa: BLE001 - any failure is classified, not crashed on
            err = e.error_class if isinstance(e, StepError) else type(e).__name__
            s["error"], s["message"] = err, str(e)[:500]
            n = s["attempts"]
            if err in FINAL:
                set_state(nid, "failed")
            elif node["kind"] == "tool" and TOOLS[node["tool"]]["effect"] == "read":
                if n < 3:
                    set_state(nid, "ready")
                    ready_at[nid] = time.monotonic() + BACKOFF[n - 1] * backoff_scale
                else:
                    set_state(nid, "failed")
            elif node["kind"] == "agent":
                if n < 2:
                    set_state(nid, "ready")
                    ready_at[nid] = time.monotonic()
                else:
                    set_state(nid, "failed")
            else:  # write tool or code: a person decides
                set_state(nid, "needs_attention")
        else:
            s["error"] = s["message"] = None
            s["output"] = outputs[nid] = out
            sizes[nid] = size
            set_state(nid, "done")

    flush()
    while True:
        settle()
        if any(s["state"] == "failed" for s in steps.values()):
            for nid, s in steps.items():
                if s["state"] in ("ready", "pending"):
                    set_state(nid, "cancelled")
        else:
            for nid in [n for n, s in steps.items() if s["state"] == "ready"]:
                if len(active) >= MAX_CONCURRENCY:
                    break
                if ready_at[nid] > time.monotonic():
                    continue
                s = steps[nid]
                if started >= MAX_RUN_STEPS:
                    s["error"], s["message"] = "max_run_steps", f"run limit {MAX_RUN_STEPS} reached"
                    set_state(nid, "failed")
                    continue
                started += 1
                s["attempts"] += 1
                s["started"] = s["started"] or _now()
                s["state"] = "running"
                if nodes[nid]["kind"] == "agent" and not agent_fake and client is None:
                    client = default_client()
                if nodes[nid]["kind"] == "tool":
                    deadlines[nid] = time.monotonic() + TOOL_TIMEOUT
                fut = _spawn(_attempt, nid, nodes[nid], inputs, dict(outputs), run_dir,
                             s["attempts"], client, agent_fake)
                active[fut] = nid
        flush()
        now = time.monotonic()
        if not active:
            waiting = [ready_at[n] for n, s in steps.items() if s["state"] == "ready"]
            if not waiting:
                break
            if min(waiting) > now:
                time.sleep(min(waiting) - now)
            continue
        due = [deadlines[nid] - now for nid in active.values() if nid in deadlines]
        if len(active) < MAX_CONCURRENCY:
            due += [ready_at[n] - now for n, s in steps.items() if s["state"] == "ready"]
        t = max(min(due), 0.001) if due else None
        finished, _ = wait(active, timeout=t, return_when=FIRST_COMPLETED)
        for fut in finished:
            nid = active.pop(fut)
            deadlines.pop(nid, None)
            finish(nid, fut)
        for fut, nid in list(active.items()):
            if nid in deadlines and deadlines[nid] <= time.monotonic():
                # ponytail: the worker thread is abandoned, not killed; use a subprocess to truly stop a tool
                del active[fut], deadlines[nid]
                timed_out: Future = Future()
                timed_out.set_exception(StepError("timeout", f"tool step exceeded {TOOL_TIMEOUT}s"))
                finish(nid, timed_out)
        flush()

    for nid, s in steps.items():
        if s["state"] in ("pending", "ready"):
            set_state(nid, "cancelled")
    states = {s["state"] for s in steps.values()}
    rec["state"] = ("failed" if "failed" in states
                    else "needs_attention" if "needs_attention" in states else "completed")
    rec["finished"] = _now()
    _write(run_dir, rec, sizes)
    return run_dir, rec


def resolve_step(run_dir: Path, node_id: str) -> dict:
    path = Path(run_dir) / "run.json"
    rec = json.loads(path.read_text())
    step = rec["steps"].get(node_id)
    if step is None or step["state"] != "needs_attention":
        raise ValueError(f"{node_id} is not needs_attention")
    step.update(state="resolved", output=None, finished=_now())
    path.write_text(json.dumps(rec, indent=2))
    return rec
