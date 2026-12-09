import json
import threading
import time
from itertools import pairwise

import pytest

from braid import engine, steps


def flow(nodes, inputs=None):
    return {"inputs": inputs or {}, "nodes": nodes}


def echo(args=None, **extra):
    return {"kind": "tool", "tool": "echo", "args": args or {}, **extra}


def go(defn, tmp_path, inputs=None, **kw):
    return engine.run(defn, inputs or {}, tmp_path, backoff_scale=0, **kw)


def states(rec):
    return {k: v["state"] for k, v in rec["steps"].items()}


def test_linear_chain_passes_typed_data(tmp_path):
    defn = flow({
        "a": echo({"n": "{{inputs.n}}", "o": {"k": [1, 2]}}),
        "b": echo({"n": "{{a.output.n}}", "second": "{{a.output.o.k.1}}"}),
    }, {"n": {"type": "integer"}})
    run_dir, rec = go(defn, tmp_path, {"n": 7})
    assert rec["state"] == "completed"
    assert rec["steps"]["b"]["output"] == {"n": 7, "second": 2}
    on_disk = json.loads((run_dir / "run.json").read_text())
    assert on_disk["digest"] == engine.digest(defn) and on_disk["state"] == "completed"
    assert on_disk["steps"]["b"]["state"] == "done"


def test_invalid_flow_raises(tmp_path):
    with pytest.raises(ValueError):
        go(flow({"A": echo()}), tmp_path)


def test_false_when_skips_and_cascades(tmp_path):
    defn = flow({
        "a": echo({"x": 1}, when={"path": "inputs.go", "op": "==", "value": True}),
        "b": echo({"x": "{{a.output.x}}"}),
        "c": echo({"y": 1}, after=["a"]),
    }, {"go": {"type": "boolean"}})
    _, rec = go(defn, tmp_path, {"go": False})
    assert states(rec) == {"a": "skipped", "b": "skipped", "c": "done"}
    assert rec["state"] == "completed"


def test_required_ref_to_skipped_fails_and_cancels(tmp_path):
    defn = flow({
        "ok": echo({"v": 1}),
        "skip": echo({}, when={"path": "inputs.go", "op": "==", "value": True}),
        "bad": echo({"a": "{{ok.output.v}}", "b": "{{skip.output.v}}"}),
        "later": echo({"a": "{{bad.output.a}}"}),
    }, {"go": {"type": "boolean"}})
    _, rec = go(defn, tmp_path, {"go": False})
    assert states(rec) == {"ok": "done", "skip": "skipped", "bad": "failed", "later": "cancelled"}
    assert rec["steps"]["bad"]["error"] == "template_missing"
    assert rec["state"] == "failed"


def test_optional_ref_to_skipped_is_null(tmp_path):
    defn = flow({
        "ok": echo({"v": 1}),
        "skip": echo({}, when={"path": "inputs.go", "op": "==", "value": True}),
        "use": echo({"a": "{{ok.output.v}}", "b": "{{skip.output.v?}}"}),
    }, {"go": {"type": "boolean"}})
    _, rec = go(defn, tmp_path, {"go": False})
    assert rec["steps"]["use"]["state"] == "done"
    assert rec["steps"]["use"]["output"] == {"a": 1, "b": None}


def flaky(fail_times, calls):
    def fn(args, timeout):
        calls.append(1)
        if len(calls) <= fail_times:
            raise OSError("boom")
        return {"ok": True}
    return {"effect": "read", "required": [], "fn": fn}


def test_read_tool_retries_up_to_three_attempts(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setitem(steps.TOOLS, "flaky", flaky(2, calls))
    _, rec = go(flow({"a": {"kind": "tool", "tool": "flaky", "args": {}}}), tmp_path)
    assert rec["steps"]["a"]["state"] == "done" and rec["steps"]["a"]["attempts"] == 3

    calls2 = []
    monkeypatch.setitem(steps.TOOLS, "flaky", flaky(99, calls2))
    _, rec = go(flow({"a": {"kind": "tool", "tool": "flaky", "args": {}}}), tmp_path)
    a = rec["steps"]["a"]
    assert (a["state"], a["attempts"], a["error"]) == ("failed", 3, "OSError")
    assert rec["state"] == "failed" and len(calls2) == 3


def test_write_tool_failure_needs_attention(tmp_path, monkeypatch):
    def fn(args, timeout):
        raise OSError("disk")
    monkeypatch.setitem(steps.TOOLS, "boomw", {"effect": "write", "required": [], "fn": fn})
    defn = flow({
        "w": {"kind": "tool", "tool": "boomw", "args": {}},
        "c": echo({"x": "{{w.output}}"}),
    })
    run_dir, rec = go(defn, tmp_path)
    assert (rec["steps"]["w"]["state"], rec["steps"]["w"]["attempts"]) == ("needs_attention", 1)
    assert rec["steps"]["c"]["state"] == "cancelled"
    assert rec["state"] == "needs_attention"

    rec = engine.resolve_step(run_dir, "w")
    assert rec["steps"]["w"]["state"] == "resolved" and rec["steps"]["w"]["output"] is None
    assert rec["state"] == "needs_attention"
    with pytest.raises(ValueError):
        engine.resolve_step(run_dir, "w")
    with pytest.raises(ValueError):
        engine.resolve_step(run_dir, "c")


def agent_flow():
    schema = {"type": "object", "required": ["n"], "properties": {"n": {"type": "integer"}}}
    return flow({"a": {"kind": "agent", "prompt": "go", "inputs": {}, "schema": schema}})


def test_agent_retries_once_on_bad_output(tmp_path, fake_client):
    client, calls = fake_client(["not json", '{"n": 1}'])
    _, rec = go(agent_flow(), tmp_path, client=client)
    a = rec["steps"]["a"]
    assert (a["state"], a["attempts"], a["output"]) == ("done", 2, {"n": 1})
    assert len(calls) == 2


def test_agent_always_bad_fails_after_two_calls(tmp_path, fake_client):
    client, calls = fake_client(["nope"])
    _, rec = go(agent_flow(), tmp_path, client=client)
    a = rec["steps"]["a"]
    assert (a["state"], a["attempts"], a["error"]) == ("failed", 2, "schema_mismatch")
    assert len(calls) == 2


def test_agent_fake_needs_no_client(tmp_path):
    _, rec = go(agent_flow(), tmp_path, agent_fake=True)
    assert rec["steps"]["a"]["output"] == {"n": 0}


def test_concurrency_is_bounded_and_parallel(tmp_path, monkeypatch):
    lock = threading.Lock()
    # a full wave must be inside at once; the pause keeps over-launched steps overlapping
    barrier = threading.Barrier(engine.MAX_CONCURRENCY, timeout=10)
    cur = peak = 0

    def fn(args, timeout):
        nonlocal cur, peak
        with lock:
            cur += 1
            peak = max(peak, cur)
        barrier.wait()
        time.sleep(0.05)
        with lock:
            cur -= 1
        return {}

    monkeypatch.setitem(steps.TOOLS, "slow", {"effect": "read", "required": [], "fn": fn})
    defn = flow({f"n{i}": {"kind": "tool", "tool": "slow", "args": {}} for i in range(2 * engine.MAX_CONCURRENCY)})
    _, rec = go(defn, tmp_path)
    assert rec["state"] == "completed"
    assert peak == engine.MAX_CONCURRENCY


def test_max_run_steps(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "MAX_RUN_STEPS", 1)
    _, rec = go(flow({"a": echo(), "b": echo()}), tmp_path)
    errors = [s["error"] for s in rec["steps"].values()]
    assert errors.count("max_run_steps") == 1
    assert rec["state"] == "failed"


def test_large_output_goes_to_file(tmp_path):
    big = "x" * (engine.STEP_OUTPUT_INLINE_BYTES + 10)
    run_dir, _ = go(flow({"a": echo({"t": big})}), tmp_path)
    on_disk = json.loads((run_dir / "run.json").read_text())
    assert on_disk["steps"]["a"]["output"] is None
    assert on_disk["steps"]["a"]["output_ref"] == "a.output.json"
    assert json.loads((run_dir / "a.output.json").read_text()) == {"t": big}


def test_output_too_large_is_final(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "STEP_OUTPUT_MAX_BYTES", 10)
    _, rec = go(flow({"a": echo({"t": "x" * 50})}), tmp_path)
    assert (rec["steps"]["a"]["state"], rec["steps"]["a"]["error"]) == ("failed", "output_too_large")


@pytest.mark.parametrize("effect,state,attempts,run_state", [
    ("read", "failed", 3, "failed"),
    ("write", "needs_attention", 1, "needs_attention"),
])
def test_tool_timeout_is_an_error_class(tmp_path, monkeypatch, effect, state, attempts, run_state):
    release = threading.Event()
    monkeypatch.setattr(engine, "TOOL_TIMEOUT", 0.2)
    monkeypatch.setitem(steps.TOOLS, "hang", {"effect": effect, "required": [], "fn": lambda a, t: release.wait(3)})
    try:
        _, rec = go(flow({"a": {"kind": "tool", "tool": "hang", "args": {}}}), tmp_path)
    finally:
        release.set()
    a = rec["steps"]["a"]
    assert (a["state"], a["attempts"], a["error"]) == (state, attempts, "timeout")
    assert rec["state"] == run_state


def test_backoff_gaps_follow_the_table(tmp_path, monkeypatch):
    scale, times = 0.05, []

    def fn(args, timeout):
        times.append(time.monotonic())
        raise OSError("boom")

    monkeypatch.setitem(steps.TOOLS, "bad", {"effect": "read", "required": [], "fn": fn})
    defn = flow({"a": {"kind": "tool", "tool": "bad", "args": {}}})
    _, rec = engine.run(defn, {}, tmp_path, backoff_scale=scale)
    assert rec["steps"]["a"]["attempts"] == 3
    gaps = [b - a for a, b in pairwise(times)]
    assert len(gaps) == len(engine.BACKOFF)
    for gap, base in zip(gaps, engine.BACKOFF):
        assert base * scale <= gap < base * scale + 0.4  # never undershoots; small slack above
    assert gaps[0] < engine.BACKOFF[1] * scale  # a first gap using the second entry would fail here


def test_failure_cancels_sibling_in_backoff(tmp_path, monkeypatch):
    monkeypatch.setitem(steps.TOOLS, "bad", flaky(99, []))
    defn = flow({
        "r": {"kind": "tool", "tool": "bad", "args": {}},
        "skip": echo({}, when={"path": "inputs.go", "op": "==", "value": True}),
        "ok": echo({"v": 1}),
        "bad": echo({"a": "{{ok.output.v}}", "x": "{{skip.output.v}}"}),
    }, {"go": {"type": "boolean"}})
    _, rec = engine.run(defn, {"go": False}, tmp_path, backoff_scale=1000)
    assert (rec["steps"]["r"]["state"], rec["steps"]["r"]["attempts"]) == ("cancelled", 1)
    assert rec["steps"]["bad"]["state"] == "failed" and rec["state"] == "failed"


def test_failing_code_step_needs_attention_and_keeps_log(tmp_path):
    defn = flow({"c": {"kind": "code", "code": "print('hello'); raise SystemExit(3)"}})
    run_dir, rec = go(defn, tmp_path)
    assert (rec["steps"]["c"]["state"], rec["steps"]["c"]["error"]) == ("needs_attention", "code_error")
    assert "hello" in (run_dir / "c-1" / "log.txt").read_text()


def test_default_client_is_built_lazily(tmp_path, monkeypatch, fake_client):
    client, _ = fake_client(['{"n": 1}'])
    monkeypatch.setattr(engine, "default_client", lambda: client)
    _, rec = go(agent_flow(), tmp_path)
    assert rec["steps"]["a"]["output"] == {"n": 1}


def test_default_client_not_built_for_tool_only_flow(tmp_path, monkeypatch):
    def boom():
        raise AssertionError("client built")

    monkeypatch.setattr(engine, "default_client", boom)
    _, rec = go(flow({"a": echo({"v": 1})}), tmp_path)
    assert rec["state"] == "completed"


def test_tool_finishing_just_past_deadline_keeps_its_result(tmp_path, monkeypatch):
    real_wait = engine.wait

    def late_wait(*a, **k):
        res = real_wait(*a, **k)
        time.sleep(0.5)  # the tool finishes while we are "between" wait() and the deadline check
        return res

    monkeypatch.setattr(engine, "wait", late_wait)
    monkeypatch.setattr(engine, "TOOL_TIMEOUT", 0.2)
    monkeypatch.setitem(steps.TOOLS, "slow", {"effect": "read", "required": [], "fn": lambda a, t: (time.sleep(0.3), {"v": 1})[1]})
    _, rec = go(flow({"a": {"kind": "tool", "tool": "slow", "args": {}}}), tmp_path)
    assert (rec["steps"]["a"]["state"], rec["steps"]["a"]["output"]) == ("done", {"v": 1})
