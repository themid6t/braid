"""argparse CLI: validate, run, show, resolve."""

import argparse
import json
import sys
from pathlib import Path

from braid import engine
from braid.flow import format_issue, validate


def format_run(rec: dict) -> str:
    rows = [(n, s["kind"], s["state"], str(s["attempts"]), s["error"] or "") for n, s in rec["steps"].items()]
    w = [max((len(r[i]) for r in rows), default=0) for i in range(4)]
    lines = ["  ".join(c.ljust(w[i]) for i, c in enumerate(r[:4])) + "  " + r[4] for r in rows]
    lines = [ln.rstrip() for ln in lines]
    return "\n".join([*lines, f"run {rec['run_id']}: {rec['state']}", f"digest {rec['digest']}"])


def _issues(issues) -> str:
    return "\n".join(f"{i['level']} {format_issue(i)}" for i in issues)


def _parse_inputs(defn, pairs):
    declared = defn.get("inputs", {})
    given = {}
    for p in pairs:
        k, _, v = p.partition("=")
        if k not in declared:
            raise ValueError(f"undeclared input: {k}")
        t = declared[k].get("type")
        try:
            given[k] = v if t in (None, "string") else json.loads(v)
        except json.JSONDecodeError as e:
            raise ValueError(f"input {k}: not valid JSON for type {t}: {e}") from e
    missing = [k for k in declared if k not in given]
    if missing:
        raise ValueError(f"missing input: {', '.join(missing)}")
    return given


def _load(path):
    return json.loads(Path(path).read_text())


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
            doc = _load(Path(a.run_dir) / "run.json" if a.cmd == "show" else a.flow)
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
        run_dir, rec = engine.run(defn, inputs, a.runs_dir, agent_fake=a.agent_fake)
        print(format_run(rec))
        print(f"dir {run_dir}")
        return int(rec["state"] != "completed")
    if a.cmd == "show":
        print(format_run(doc))
        return 0
    try:
        print(format_run(engine.resolve_step(Path(a.run_dir), a.node)))
        return 0
    except (ValueError, OSError) as e:
        print(e)
        return 2 if isinstance(e, OSError) else 1


if __name__ == "__main__":
    sys.exit(main())
