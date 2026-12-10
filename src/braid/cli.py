"""argparse CLI: validate, run, show, resolve."""

import argparse
import json
import signal
import sys
from pathlib import Path

from braid import engine
from braid.flow import format_issue, validate
from braid.steps import agent_preflight, check_schema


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


def _parse_inputs(defn, pairs):
    declared = defn.get("inputs", {})
    given = {}
    for p in pairs:
        k, eq, v = p.partition("=")
        if not eq:
            raise ValueError(f"--input expects key=value, got {p!r}")
        if k not in declared:
            raise ValueError(f"undeclared input: {k}")
        if k in given:
            raise ValueError(f"input {k} given twice")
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
        if not check_schema(value, {"type": t}):
            raise ValueError(f"input {k}: expected {t}, got {json.dumps(value)}")
        given[k] = value
    missing = [k for k in declared if k not in given]
    if missing:
        raise ValueError(f"missing input: {', '.join(missing)}")
    return given


def _load(path, strict=False):
    text = Path(path).read_text(encoding="utf-8")
    if not strict:
        return json.loads(text)
    return json.loads(text, object_pairs_hook=_duplicate_keys, parse_constant=_bad_constant)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="braid")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("validate").add_argument("flow")
    r = sub.add_parser("run")
    r.add_argument("flow")
    r.add_argument("--input", action="append", default=[], metavar="key=value")
    r.add_argument("--runs-dir", default="runs")
    r.add_argument("--agent-fake", action="store_true")
    sub.add_parser("show").add_argument("run_dir")
    s = sub.add_parser("resolve")
    s.add_argument("run_dir")
    s.add_argument("node")
    a = ap.parse_args(argv)

    if a.cmd in ("validate", "run", "show"):
        try:
            doc = _load(Path(a.run_dir) / "run.json", strict=False) if a.cmd == "show" \
                else _load(a.flow, strict=True)
        except (OSError, ValueError) as e:
            print(e)
            return 2
    if a.cmd == "validate":
        issues = validate(doc)
        print(_issues(issues) or "ok")
        return int(any(i["level"] == "error" for i in issues))
    if a.cmd == "run":
        defn = doc
        issues = validate(defn)
        if any(i["level"] == "error" for i in issues):
            print(_issues(issues))
            return 2
        try:
            inputs = _parse_inputs(defn, a.input)
        except ValueError as e:
            print(e)
            return 2
        if not a.agent_fake and any(n.get("kind") == "agent" for n in defn["nodes"].values()):
            problem = agent_preflight()
            if problem:
                print(f"error: {problem}")
                return 2
        warnings = [i for i in issues if i["level"] == "warning"]
        if warnings:
            print(_issues(warnings), file=sys.stderr)
        signal.signal(signal.SIGTERM, signal.default_int_handler)  # a kill stops the run cleanly, like Ctrl-C
        try:
            run_dir, rec = engine.run(defn, inputs, a.runs_dir, agent_fake=a.agent_fake)
        except KeyboardInterrupt:
            print("interrupted: the run was recorded as cancelled", file=sys.stderr)
            return 130
        except OSError as e:
            print(f"error: {e}")
            return 2
        print(format_run(rec))
        print(f"dir {run_dir}")
        return int(rec["state"] != "completed")
    if a.cmd == "show":
        try:
            print(format_run(doc))
        except (KeyError, TypeError, AttributeError):
            print(f"error: {Path(a.run_dir) / 'run.json'} is not a braid run.json")
            return 2
        return 0
    try:
        print(format_run(engine.resolve_step(Path(a.run_dir), a.node)))
        return 0
    except (ValueError, OSError) as e:
        print(e)
        return 2 if isinstance(e, OSError) else 1


if __name__ == "__main__":
    sys.exit(main())
