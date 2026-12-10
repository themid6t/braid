import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from braid import engine
from braid.cli import _parse_inputs, format_run, main

ROOT = Path(__file__).resolve().parent.parent
FLOW = "examples/invoices/flow.json"


def test_validate_example_ok(monkeypatch, capsys):
    monkeypatch.chdir(ROOT)
    assert main(["validate", FLOW]) == 0
    assert capsys.readouterr().out.strip() == "ok"


def test_validate_bad_flow(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"nodes": {"a": {"kind": "nope"}}}))
    assert main(["validate", str(bad)]) == 1
    assert "error" in capsys.readouterr().out


def test_run_show_resolve_and_inputs(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(ROOT)
    args = ["run", FLOW, "--runs-dir", str(tmp_path), "--agent-fake"]
    assert main([*args, "--input", "since=2026-11-01"]) == 0
    out = capsys.readouterr().out
    assert "run " in out and ": completed" in out
    (run_dir,) = tmp_path.iterdir()
    rec = json.loads((run_dir / "run.json").read_text())
    st = {k: v["state"] for k, v in rec["steps"].items()}
    assert st == {"fetch": "done", "extract": "done", "classify": "done", "post": "skipped"}
    assert rec["steps"]["extract"]["output"]["rows"]
    assert rec["state"] == "completed"
    assert main(["show", str(run_dir)]) == 0
    assert "post" in capsys.readouterr().out
    assert main(["resolve", str(run_dir), "post"]) == 1
    assert main([*args, "--input", "bogus=1"]) == 2
    assert main(args) == 2  # missing declared input


def test_run_malformed_flow_exits_2(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("[]")
    assert main(["run", str(bad)]) == 2
    assert "error" in capsys.readouterr().out


def test_format_run_empty_nodes():
    assert "run r: completed" in format_run({"steps": {}, "run_id": "r", "state": "completed", "digest": "d"})


def test_missing_or_invalid_flow_file_exits_2(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    for p in (tmp_path / "nope.json", bad):
        assert main(["run", str(p)]) == 2
        assert main(["validate", str(p)]) == 2
    out = capsys.readouterr().out
    assert "nope.json" in out and "Traceback" not in out


def test_non_object_input_declaration_run_exits_2(tmp_path, capsys):
    f = tmp_path / "f.json"
    f.write_text(json.dumps({"inputs": {"x": 1}, "nodes": {}}))
    assert main(["run", str(f), "--input", "x=1"]) == 2


def test_bad_json_input_exits_2(tmp_path, capsys):
    f = tmp_path / "f.json"
    f.write_text(json.dumps({"inputs": {"n": {"type": "integer"}}, "nodes": {}}))
    assert main(["run", str(f), "--runs-dir", str(tmp_path / "r"), "--input", "n=abc"]) == 2
    assert "not valid JSON" in capsys.readouterr().out


def test_resolve_success(tmp_path, capsys):
    f = tmp_path / "f.json"
    f.write_text(json.dumps({"nodes": {"c": {"kind": "code", "code": "raise SystemExit(1)"}}}))
    assert main(["run", str(f), "--runs-dir", str(tmp_path / "r")]) == 1
    (run_dir,) = (tmp_path / "r").iterdir()
    assert main(["resolve", str(run_dir), "c"]) == 0
    assert "resolved" in capsys.readouterr().out


def test_resolve_missing_run_dir(tmp_path, capsys):
    assert main(["resolve", str(tmp_path / "nope"), "c"]) == 2
    assert "nope" in capsys.readouterr().out


def _flow(tmp_path, doc):
    f = tmp_path / "f.json"
    f.write_text(doc if isinstance(doc, str) else json.dumps(doc))
    return str(f)


def test_duplicate_node_ids_are_rejected(tmp_path, capsys):
    node = '{"kind": "tool", "tool": "echo", "args": {}}'
    f = _flow(tmp_path, '{"nodes": {"a": ' + node + ', "a": ' + node + "}}")
    assert main(["validate", f]) == 2
    assert "duplicate key 'a'" in capsys.readouterr().out
    assert main(["run", f, "--runs-dir", str(tmp_path / "r")]) == 2


def test_nan_in_flow_file_is_rejected(tmp_path, capsys):
    f = _flow(tmp_path, '{"nodes": {"a": {"kind": "tool", "tool": "echo", "args": {"x": NaN}}}}')
    assert main(["validate", f]) == 2


DECLARED = {"inputs": {"n": {"type": "integer"}, "s": {}, "u": {"type": ["string", "null"]}}}


@pytest.mark.parametrize("pairs,msg", [
    (["n=1.5", "s=x", "u=a"], "expected integer"),
    (['n="text"', "s=x", "u=a"], "expected integer"),
    (["n=NaN", "s=x", "u=a"], "not valid JSON"),
    (["n=1", "s", "u=a"], "key=value"),
    (["n=1", "s=a", "s=b", "u=a"], "given twice"),
    (["n=1", "s=a"], "missing input: u"),
])
def test_input_validation(pairs, msg):
    with pytest.raises(ValueError, match=msg):
        _parse_inputs(DECLARED, pairs)


def test_input_good_values():
    got = _parse_inputs(DECLARED, ["n=3", "s={{raw}}", "u=hello"])
    assert got == {"n": 3, "s": "{{raw}}", "u": "hello"}
    assert _parse_inputs(DECLARED, ["n=3", "s=", "u=null"])["u"] is None


def test_run_prints_warnings_to_stderr(tmp_path, capsys):
    f = _flow(tmp_path, {"inputs": {"x": {}}, "nodes": {
        "a": {"kind": "tool", "tool": "echo", "args": {}, "when": {"path": "inputs.x", "op": "==", "value": "y"}},
        "b": {"kind": "tool", "tool": "echo", "args": {"v": "{{a.output.v}}"}}}})
    assert main(["run", f, "--input", "x=n", "--runs-dir", str(tmp_path / "r")]) == 0
    assert "may be skipped" in capsys.readouterr().err


@pytest.mark.parametrize("content", ["[]", "{}", '{"steps": 5}', '{"steps": {"a": 1}}', "not json"])
def test_show_garbage_run_json_exits_cleanly(tmp_path, capsys, content):
    (tmp_path / "run.json").write_text(content)
    assert main(["show", str(tmp_path)]) == 2
    assert "Traceback" not in capsys.readouterr().out


def test_unwritable_runs_dir_exits_2(tmp_path, capsys):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    f = _flow(tmp_path, {"nodes": {"a": {"kind": "tool", "tool": "echo", "args": {}}}})
    assert main(["run", f, "--runs-dir", str(blocker / "sub")]) == 2
    assert "error" in capsys.readouterr().out


def test_ctrl_c_exits_130(tmp_path, monkeypatch, capsys):
    def interrupted(*a, **k):
        raise KeyboardInterrupt

    monkeypatch.setattr(engine, "run", interrupted)
    f = _flow(tmp_path, {"nodes": {"a": {"kind": "tool", "tool": "echo", "args": {}}}})
    assert main(["run", f]) == 130
    assert "cancelled" in capsys.readouterr().err


def test_resolve_updates_the_run_state(tmp_path, capsys):
    f = _flow(tmp_path, {"nodes": {"c": {"kind": "code", "code": "raise SystemExit(1)"}}})
    assert main(["run", f, "--runs-dir", str(tmp_path / "r")]) == 1
    (run_dir,) = (tmp_path / "r").iterdir()
    assert main(["resolve", str(run_dir), "c"]) == 0
    assert json.loads((run_dir / "run.json").read_text())["state"] == "completed"


def _agent_flow(tmp_path):
    return _flow(tmp_path, {"nodes": {"a": {"kind": "agent", "prompt": "p", "schema": {"type": "object"}}}})


def test_missing_api_key_is_caught_before_the_run(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    assert main(["run", _agent_flow(tmp_path), "--runs-dir", str(tmp_path / "r")]) == 2
    assert "ANTHROPIC_API_KEY" in capsys.readouterr().out
    assert not (tmp_path / "r").exists()  # no run directory was created


def test_agent_fake_needs_no_api_key(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert main(["run", _agent_flow(tmp_path), "--agent-fake", "--runs-dir", str(tmp_path / "r")]) == 0


def test_missing_anthropic_package_is_caught(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("braid.steps.importlib.util.find_spec", lambda name: None)
    assert main(["run", _agent_flow(tmp_path)]) == 2
    assert "not installed" in capsys.readouterr().out


@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_signal_stops_run_and_leaves_no_orphans(tmp_path, sig):
    code = ("import subprocess, time\n"
            "open('pid', 'w').write(str(subprocess.Popen(['sleep', '300']).pid))\n"
            "time.sleep(300)\n")
    f = _flow(tmp_path, {"nodes": {"c": {"kind": "code", "code": code}}})
    runs = tmp_path / "r"
    p = subprocess.Popen([sys.executable, "-m", "braid.cli", "run", f, "--runs-dir", str(runs)],
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        for _ in range(100):
            time.sleep(0.1)
            pids = list(runs.glob("*/c-1/pid")) if runs.exists() else []
            if pids and pids[0].read_text():
                break
        else:
            pytest.fail("code step never started")
        pid = int(pids[0].read_text())
        p.send_signal(sig)
        assert p.wait(timeout=15) == 130
    finally:
        p.kill()
        p.wait()
    (run_dir,) = runs.iterdir()
    rec = json.loads((run_dir / "run.json").read_text())
    assert rec["state"] == "cancelled" and rec["steps"]["c"]["error"] == "interrupted"
    for _ in range(40):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(pid, 9)
        pytest.fail("child process outlived the run")
