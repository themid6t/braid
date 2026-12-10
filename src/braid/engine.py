"""Scheduler: runs a validated flow on a thread pool and records it in run.json."""

import json
import os
import secrets
import threading
import time
import urllib.error
from concurrent.futures import FIRST_COMPLETED, Future, wait
from datetime import UTC, datetime
from pathlib import Path

from braid.flow import digest, edges, eval_when, format_issue, resolve, validate
from braid.steps import (
    CODE_TIMEOUT_DEFAULT,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MODEL,
    STEP_OUTPUT_MAX_BYTES,
    TOOL_TIMEOUT,
    TOOLS,
    StepError,
    default_client,
    fake_value,
    kill_live_code,
    run_agent,
    run_code,
    run_tool,
)

MAX_CONCURRENCY = 4
MAX_RUN_STEPS = 200
STEP_OUTPUT_INLINE_BYTES = 64 * 1024
BACKOFF = (5, 30)  # waits before attempts 2 and 3
FINAL = {"template_missing", "output_too_large", "input_too_large", "refusal", "max_run_steps", "bad_url", "blocked_host", "truncated"}
# OSError subclasses that name a problem retrying cannot fix
PERMANENT_OS = (FileNotFoundError, PermissionError, IsADirectoryError, NotADirectoryError, FileExistsError)
SETTLED = {"done", "skipped", "resolved"}
TERMINAL = {"done", "skipped", "failed", "needs_attention", "cancelled", "resolved"}


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _write_atomic(path: Path, text: str) -> None:
    """Write via a temp file and rename, so a reader never sees half a file."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def transient(e: BaseException) -> bool:
    """Could trying a read tool again help? Timeouts, network trouble and HTTP 408/429/5xx can pass;
    a missing file, a bad argument or an HTTP 404 will fail the same way every time."""
    if isinstance(e, StepError):
        return e.error_class == "timeout"
    if isinstance(e, urllib.error.HTTPError):
        return e.code in (408, 429) or e.code >= 500
    if isinstance(e, PERMANENT_OS):
        return False
    return isinstance(e, OSError)  # URLError, ConnectionError, TimeoutError, socket errors


def run_state(steps: dict) -> str:
    """The run's state from its steps' states."""
    states = {s["state"] for s in steps.values()}
    for state in ("failed", "needs_attention", "cancelled"):
        if state in states:
            return state
    return "completed"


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
    return run_agent(prompt, data, node["schema"], node.get("model", DEFAULT_MODEL), client,
                     node.get("max_tokens", DEFAULT_MAX_TOKENS))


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
                _write_atomic(ref, json.dumps(s["output"], indent=2))
            s["output"], s["output_ref"] = None, ref.name
        steps[nid] = s
    _write_atomic(run_dir / "run.json", json.dumps({**rec, "steps": steps}, indent=2))


class _Run:
    """State and scheduling for one run; written to run.json as it goes."""

    def __init__(self, defn, inputs, run_dir, run_id, client, agent_fake, backoff_scale):
        self.nodes = defn["nodes"]
        self.inputs, self.run_dir = inputs, run_dir
        self.client, self.agent_fake, self.backoff_scale = client, agent_fake, backoff_scale
        self.rec = {
            "run_id": run_id,
            "digest": digest(defn),
            "inputs": inputs,
            "state": "running",
            "started": _now(),
            "finished": None,
            "steps": {
                nid: {"kind": n["kind"], "state": "pending", "attempts": 0, "started": None,
                      "finished": None, "error": None, "message": None, "output": None}
                for nid, n in self.nodes.items()
            },
        }
        self.steps = self.rec["steps"]
        self.parents = {nid: edges(n) for nid, n in self.nodes.items()}
        self.outputs: dict = {}  # done step id -> output
        self.ready_at: dict = {}  # step id -> monotonic time it may start
        self.active: dict = {}  # future -> step id
        self.deadlines: dict = {}  # tool step id -> monotonic time its attempt times out
        self.started = 0  # attempts so far, run-wide
        self.sizes: dict = {}  # done step id -> serialised output bytes
        self.written = None

    def set_state(self, nid, state):
        self.steps[nid]["state"] = state
        if state in TERMINAL:
            self.steps[nid]["finished"] = _now()

    def flush(self):
        sig = json.dumps([(s["state"], s["attempts"]) for s in self.steps.values()])
        if sig != self.written:
            self.written = sig
            _write(self.run_dir, self.rec, self.sizes)

    def settle(self):
        changed = True
        while changed:
            changed = False
            for nid, s in self.steps.items():
                if s["state"] != "pending":
                    continue
                data, after = self.parents[nid]
                if any(self.steps[p]["state"] not in SETTLED for p in data | after):
                    continue
                when = self.nodes[nid].get("when")
                all_skipped = bool(data) and all(self.steps[p]["state"] == "skipped" for p in data)
                if all_skipped or (when is not None and not eval_when(when, self.inputs, self.outputs)):
                    self.set_state(nid, "skipped")
                else:
                    self.set_state(nid, "ready")
                    self.ready_at[nid] = time.monotonic()
                changed = True

    def finish(self, nid, fut):
        s, node = self.steps[nid], self.nodes[nid]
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
                self.set_state(nid, "failed")
            elif node["kind"] == "tool" and TOOLS[node["tool"]]["effect"] == "read":
                if n < 3 and transient(e):
                    self.set_state(nid, "ready")
                    self.ready_at[nid] = time.monotonic() + BACKOFF[n - 1] * self.backoff_scale
                else:
                    self.set_state(nid, "failed")
            elif node["kind"] == "agent":
                if n < 2:
                    self.set_state(nid, "ready")
                    self.ready_at[nid] = time.monotonic()
                else:
                    self.set_state(nid, "failed")
            else:  # write tool or code: a person decides
                self.set_state(nid, "needs_attention")
        else:
            s["error"] = s["message"] = None
            s["output"] = self.outputs[nid] = out
            self.sizes[nid] = size
            self.set_state(nid, "done")

    def launch_ready(self):
        """Start every ready step whose backoff has passed, up to MAX_CONCURRENCY running."""
        for nid in [n for n, s in self.steps.items() if s["state"] == "ready"]:
            if len(self.active) >= MAX_CONCURRENCY:
                break
            if self.ready_at[nid] > time.monotonic():
                continue
            s, node = self.steps[nid], self.nodes[nid]
            if self.started >= MAX_RUN_STEPS:
                s["error"], s["message"] = "max_run_steps", f"run limit {MAX_RUN_STEPS} reached"
                self.set_state(nid, "failed")
                continue
            self.started += 1
            s["attempts"] += 1
            s["started"] = s["started"] or _now()
            s["state"] = "running"
            if node["kind"] == "agent" and not self.agent_fake and self.client is None:
                self.client = default_client()
            if node["kind"] == "tool":
                self.deadlines[nid] = time.monotonic() + TOOL_TIMEOUT
            fut = _spawn(_attempt, nid, node, self.inputs, dict(self.outputs), self.run_dir,
                         s["attempts"], self.client, self.agent_fake)
            self.active[fut] = nid

    def collect(self, now):
        """Wait for a step to end (or a backoff or tool deadline to pass) and record what ended."""
        due = [self.deadlines[nid] - now for nid in self.active.values() if nid in self.deadlines]
        if len(self.active) < MAX_CONCURRENCY:
            due += [self.ready_at[n] - now for n, s in self.steps.items() if s["state"] == "ready"]
        t = max(min(due), 0.001) if due else None
        finished, _ = wait(self.active, timeout=t, return_when=FIRST_COMPLETED)
        for fut in finished:
            nid = self.active.pop(fut)
            self.deadlines.pop(nid, None)
            self.finish(nid, fut)
        for fut, nid in list(self.active.items()):
            if nid in self.deadlines and self.deadlines[nid] <= time.monotonic() and not fut.done():
                # ponytail: the worker thread is abandoned, not killed; use a subprocess to truly stop a tool.
                # Abandoned threads don't count toward MAX_CONCURRENCY (up to 3 per hung read tool, bounded by
                # MAX_RUN_STEPS), and a timed-out write tool's write may still land after needs_attention.
                del self.active[fut], self.deadlines[nid]
                timed_out: Future = Future()
                timed_out.set_exception(StepError("timeout", f"tool step exceeded {TOOL_TIMEOUT}s"))
                self.finish(nid, timed_out)

    def loop(self):
        self.flush()
        while True:
            self.settle()
            if any(s["state"] == "failed" for s in self.steps.values()):
                for nid, s in self.steps.items():
                    if s["state"] in ("ready", "pending"):
                        self.set_state(nid, "cancelled")
            else:
                self.launch_ready()
            self.flush()
            now = time.monotonic()
            if not self.active:
                waiting = [self.ready_at[n] for n, s in self.steps.items() if s["state"] == "ready"]
                if not waiting:
                    break
                if min(waiting) > now:
                    time.sleep(min(waiting) - now)
                continue
            self.collect(now)
            self.flush()

    def close(self):
        for nid, s in self.steps.items():
            if s["state"] in ("pending", "ready"):
                self.set_state(nid, "cancelled")
        self.rec["state"] = run_state(self.steps)
        self.rec["finished"] = _now()
        _write(self.run_dir, self.rec, self.sizes)

    def abort(self, exc: BaseException):
        """The scheduler itself stopped (Ctrl-C or a bug): record that instead of leaving 'running'."""
        kill_live_code()
        for nid, s in self.steps.items():
            if s["state"] not in TERMINAL:
                if s["state"] == "running":
                    s["error"], s["message"] = "interrupted", "the run stopped while this step was running"
                self.set_state(nid, "cancelled")
        self.rec["state"] = "cancelled" if isinstance(exc, KeyboardInterrupt) else "failed"
        self.rec["error"] = f"{type(exc).__name__}: {exc}"[:500]
        self.rec["finished"] = _now()
        _write(self.run_dir, self.rec, self.sizes)


def run(defn, inputs, runs_dir, *, client=None, agent_fake=False, backoff_scale=1.0):
    errors = [i for i in validate(defn) if i["level"] == "error"]
    if errors:
        raise ValueError("; ".join(map(format_issue, errors)))
    run_id = f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}"
    run_dir = Path(runs_dir) / run_id
    run_dir.mkdir(parents=True)
    r = _Run(defn, inputs, run_dir, run_id, client, agent_fake, backoff_scale)
    try:
        r.loop()
    except BaseException as e:
        r.abort(e)
        raise
    r.close()
    return run_dir, r.rec


def resolve_step(run_dir: Path, node_id: str) -> dict:
    path = Path(run_dir) / "run.json"
    rec = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(rec, dict) or not isinstance(rec.get("steps"), dict):
        raise ValueError(f"{path} is not a braid run.json")  # noqa: TRY004 - the CLI reports ValueError
    step = rec["steps"].get(node_id)
    if step is None or step["state"] != "needs_attention":
        raise ValueError(f"{node_id} is not needs_attention")
    step.update(state="resolved", output=None, finished=_now())
    rec["state"] = run_state(rec["steps"])
    _write_atomic(path, json.dumps(rec, indent=2))
    return rec
