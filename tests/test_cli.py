import json
from pathlib import Path

from braid.cli import format_run, main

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
