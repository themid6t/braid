"""argparse CLI: init, validate, run, show, list, resolve."""

import argparse
import json
import signal
import sys
from importlib import metadata
from pathlib import Path

from braid import engine
from braid.flow import format_issue, plan, validate
from braid.steps import agent_preflight, check_schema, set_block_private_hosts

STARTER = {
    "inputs": {"name": {"type": "string"}},
    "nodes": {
        "greet": {
            "kind": "code",
            "inputs": {"name": "{{inputs.name}}"},
            "code": (
                "import json\n"
                "name = json.load(open('input.json'))['name']\n"
                "json.dump({'message': f'hello {name}'}, open('output.json', 'w'))\n"
            ),
        },
        "show": {"kind": "tool", "tool": "echo", "args": {"said": "{{greet.output.message}}"}},
    },
}


def _version() -> str:
    try:
        return metadata.version("braid")
    except metadata.PackageNotFoundError:
        return "unknown"


def format_run(rec: dict) -> str:
    rows = [(n, s["kind"], s["state"], str(s["attempts"]), s["error"] or "") for n, s in rec["steps"].items()]
    w = [max((len(r[i]) for r in rows), default=0) for i in range(4)]
    lines = ["  ".join(c.ljust(w[i]) for i, c in enumerate(r[:4])) + "  " + r[4] for r in rows]
    lines = [ln.rstrip() for ln in lines]
    return "\n".join([*lines, f"run {rec['run_id']}: {rec['state']}", f"digest {rec['digest']}"])


def _issues(issues) -> str:
    return "\n".join(f"{i['level']} {format_issue(i)}" for i in issues)


def _bad_constant(name):
    raise ValueError(f"{name} is not valid JSON")


def _duplicate_keys(pairs):
    seen = set()
    for k, _ in pairs:
        if k in seen:
            raise ValueError(f"duplicate key {k!r}")
        seen.add(k)
    return dict(pairs)


def _check_value(k, value, declared):
    t = declared[k].get("type")
    if t is not None and not check_schema(value, {"type": t}):
        raise ValueError(f"input {k}: expected {t}, got {json.dumps(value)}")


def _parse_inputs(defn, pairs, base=None, require_all=True):
    """Inputs from an optional --input-file (base) and --input key=value pairs (which win)."""
    declared = defn.get("inputs", {})
    given = {}
    for k, v in (base or {}).items():
        if k not in declared:
            raise ValueError(f"undeclared input: {k}")
        _check_value(k, v, declared)
        given[k] = v
    seen = set()
    for p in pairs:
        k, eq, v = p.partition("=")
        if not eq:
            raise ValueError(f"--input expects key=value, got {p!r}")
        if k not in declared:
            raise ValueError(f"undeclared input: {k}")
        if k in seen:
            raise ValueError(f"input {k} given twice")
        seen.add(k)
        t = declared[k].get("type")
        if t is None or t == "string":
            given[k] = v
            continue
        try:
            value = json.loads(v, parse_constant=_bad_constant)
        except ValueError as e:
            if isinstance(t, list) and "string" in t:
                value = v  # a union that allows text: take the raw text
            else:
                raise ValueError(f"input {k}: not valid JSON for type {t}: {e}") from e
        _check_value(k, value, declared)
        given[k] = value
    missing = [k for k in declared if k not in given]
    if require_all and missing:
        raise ValueError(f"missing input: {', '.join(missing)}")
    return given


def _load(path, strict=False):
    text = Path(path).read_text(encoding="utf-8")
    if not strict:
        return json.loads(text)
    return json.loads(text, object_pairs_hook=_duplicate_keys, parse_constant=_bad_constant)


def _emit(a, obj, text):
    print(json.dumps(obj, indent=2) if a.json else text)


def _fail(a, msg, code):
    print(json.dumps({"error": msg}) if a.json else msg)
    return code


def _list_runs(runs_dir: Path) -> list[dict]:
    rows = []
    for d in sorted(p for p in runs_dir.iterdir() if p.is_dir()) if runs_dir.is_dir() else []:
        try:
            rec = json.loads((d / "run.json").read_text(encoding="utf-8"))
            rows.append({"run_id": rec["run_id"], "state": rec["state"], "started": rec["started"],
                         "steps": len(rec["steps"]), "dir": str(d)})
        except (OSError, ValueError, KeyError, TypeError):
            if (d / "run.json").exists():
                rows.append({"run_id": d.name, "state": "unreadable", "started": None, "steps": None, "dir": str(d)})
    return rows


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="braid")
    ap.add_argument("--version", action="version", version=f"braid {_version()}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    i = sub.add_parser("init", help="write a starter flow")
    i.add_argument("path", nargs="?", default="flow.json")
    i.add_argument("--force", action="store_true", help="overwrite an existing file")

    v = sub.add_parser("validate", help="check a flow without running it")
    v.add_argument("flow")
    v.add_argument("--json", action="store_true")

    r = sub.add_parser("run", help="run a flow")
    r.add_argument("flow")
    r.add_argument("--input", action="append", default=[], metavar="key=value")
    r.add_argument("--input-file", metavar="FILE", help="JSON object of inputs; --input values win")
    r.add_argument("--runs-dir", default="runs")
    r.add_argument("--agent-fake", action="store_true", help="agent steps return placeholder values, offline")
    r.add_argument("--dry-run", action="store_true", help="validate and show the order of steps, run nothing")
    r.add_argument("--block-private-hosts", action="store_true",
                   help="http_get refuses loopback, private and link-local addresses")
    r.add_argument("--json", action="store_true")

    s = sub.add_parser("show", help="print a finished or running run")
    s.add_argument("run_dir")
    s.add_argument("--json", action="store_true")

    ls = sub.add_parser("list", help="list runs in a runs directory")
    ls.add_argument("--runs-dir", default="runs")
    ls.add_argument("--json", action="store_true")

    rs = sub.add_parser("resolve", help="mark a needs_attention step resolved")
    rs.add_argument("run_dir")
    rs.add_argument("node")
    return ap


def _init(a) -> int:
    path = Path(a.path)
    if path.exists() and not a.force:
        print(f"error: {path} already exists (use --force to overwrite)")
        return 2
    try:
        path.write_text(json.dumps(STARTER, indent=2) + "\n", encoding="utf-8")
    except OSError as e:
        print(f"error: {e}")
        return 2
    print(f"wrote {path}\ntry: braid run {path} --input name=world")
    return 0


def _run(a, defn) -> int:
    issues = validate(defn)
    if any(i["level"] == "error" for i in issues):
        return _fail(a, json.dumps({"issues": issues}) if a.json else _issues(issues), 2)
    try:
        base = _load(a.input_file, strict=True) if a.input_file else None
        if base is not None and not isinstance(base, dict):
            raise ValueError("--input-file must hold a JSON object")
        inputs = _parse_inputs(defn, a.input, base, require_all=not a.dry_run)
    except (OSError, ValueError) as e:
        return _fail(a, str(e), 2)
    warnings = [i for i in issues if i["level"] == "warning"]
    if warnings:
        print(_issues(warnings), file=sys.stderr)
    if a.dry_run:
        waves = plan(defn)
        text = "\n".join(
            f"wave {n}: " + ", ".join(
                f"{k} ({defn['nodes'][k]['kind']}{', when' if defn['nodes'][k].get('when') else ''})" for k in w)
            for n, w in enumerate(waves, 1))
        _emit(a, {"waves": waves, "inputs": inputs, "warnings": warnings}, text + "\n(dry run: nothing was executed)")
        return 0
    if not a.agent_fake and any(n.get("kind") == "agent" for n in defn["nodes"].values()):
        problem = agent_preflight()
        if problem:
            return _fail(a, f"error: {problem}", 2)
    if a.block_private_hosts:
        set_block_private_hosts(True)
    signal.signal(signal.SIGTERM, signal.default_int_handler)  # a kill stops the run cleanly, like Ctrl-C
    try:
        run_dir, rec = engine.run(defn, inputs, a.runs_dir, agent_fake=a.agent_fake)
    except KeyboardInterrupt:
        print("interrupted: the run was recorded as cancelled", file=sys.stderr)
        return 130
    except OSError as e:
        return _fail(a, f"error: {e}", 2)
    if a.json:
        print(json.dumps({"dir": str(run_dir), "run": rec}, indent=2))
    else:
        print(format_run(rec))
        print(f"dir {run_dir}")
    return int(rec["state"] != "completed")


def main(argv: list[str] | None = None) -> int:
    a = _build_parser().parse_args(argv)

    if a.cmd == "init":
        return _init(a)
    if a.cmd == "list":
        rows = _list_runs(Path(a.runs_dir))
        text = "\n".join(f"{r['run_id']}  {r['state']}  {r['steps'] if r['steps'] is not None else '-'} steps" for r in rows)
        _emit(a, rows, text or f"no runs in {a.runs_dir}")
        return 0
    if a.cmd == "resolve":
        try:
            print(format_run(engine.resolve_step(Path(a.run_dir), a.node)))
            return 0
        except (ValueError, OSError) as e:
            print(e)
            return 2 if isinstance(e, OSError) else 1

    try:
        doc = _load(Path(a.run_dir) / "run.json") if a.cmd == "show" else _load(a.flow, strict=True)
    except (OSError, ValueError) as e:
        return _fail(a, str(e), 2)
    if a.cmd == "validate":
        issues = validate(doc)
        _emit(a, issues, _issues(issues) or "ok")
        return int(any(i["level"] == "error" for i in issues))
    if a.cmd == "run":
        return _run(a, doc)
    try:  # show
        text = format_run(doc)
    except (KeyError, TypeError, AttributeError):
        return _fail(a, f"error: {Path(a.run_dir) / 'run.json'} is not a braid run.json", 2)
    _emit(a, doc, text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
