import hashlib
import json
import re

from braid.steps import CODE_TIMEOUT_MAX, MAX_TOKENS_LIMIT, TOOLS, StepError

REF = re.compile(r"\{\{\s*([^{}\s]+)\s*\}\}")
_MISSING = object()
FIELDS = ("args", "inputs", "prompt")  # node fields that hold templates


def canonical(defn: dict) -> bytes:
    return json.dumps(defn, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def digest(defn: dict) -> str:
    return hashlib.sha256(canonical(defn)).hexdigest()


def parse_ref(ref: str) -> tuple[str, list[str], bool] | None:
    opt = ref.endswith("?")
    parts = ref.removesuffix("?").split(".")
    if parts[0] == "inputs":
        return ("inputs", parts[1:], opt) if len(parts) > 1 and all(parts) else None
    if len(parts) >= 2 and parts[1] == "output" and all(parts):
        return (parts[0], parts[2:], opt)
    return None


def refs(value) -> list[str]:
    if isinstance(value, str):
        return REF.findall(value)
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        return [r for v in value for r in refs(v)]
    return []


def _get(ref: str, inputs: dict, outputs: dict):
    parsed = parse_ref(ref)
    if parsed is None:
        return _MISSING
    root, path, _ = parsed
    if root == "inputs":
        cur = inputs
    elif root in outputs:
        cur = outputs[root]
    else:
        return _MISSING
    for seg in path:
        if isinstance(cur, dict) and seg in cur:
            cur = cur[seg]
        elif isinstance(cur, list) and seg.isdecimal() and int(seg) < len(cur):
            cur = cur[int(seg)]
        else:
            return _MISSING
    return cur


def lookup(ref: str, inputs: dict, outputs: dict):
    v = _get(ref, inputs, outputs)
    if v is _MISSING:
        if ref.endswith("?"):
            return None
        raise StepError("template_missing", ref)
    return v


def resolve(value, inputs: dict, outputs: dict):
    if isinstance(value, dict):
        return {k: resolve(v, inputs, outputs) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v, inputs, outputs) for v in value]
    if not isinstance(value, str):
        return value
    m = REF.fullmatch(value)
    if m:
        return lookup(m.group(1), inputs, outputs)

    def sub(m):
        v = lookup(m.group(1), inputs, outputs)
        return v if isinstance(v, str) else json.dumps(v, separators=(",", ":"), ensure_ascii=False)

    return REF.sub(sub, value)


def when_paths(when) -> list[str]:
    if not isinstance(when, dict):
        return []
    if "all" in when or "any" in when:
        return [p for k in ("all", "any") if isinstance(when.get(k), list) for sub in when[k] for p in when_paths(sub)]
    return [when["path"]] if isinstance(when.get("path"), str) else []


def _kind(v):
    if isinstance(v, bool):
        return "bool"
    if isinstance(v, (int, float)):
        return "num"
    return {str: "str", type(None): "null", list: "list", dict: "dict"}.get(type(v))


def eval_when(when: dict, inputs: dict, outputs: dict) -> bool:
    if "all" in when:
        return all(eval_when(w, inputs, outputs) for w in when["all"])
    if "any" in when:
        return any(eval_when(w, inputs, outputs) for w in when["any"])
    got = _get(when["path"], inputs, outputs)
    op = when["op"]
    if op == "exists":
        return got is not _MISSING
    want = when.get("value")
    if got is _MISSING or _kind(got) != _kind(want):
        return False
    if op == "==":
        return got == want
    if op == "!=":
        return got != want
    if _kind(got) not in ("num", "str"):
        return False
    return {">": got > want, ">=": got >= want, "<": got < want, "<=": got <= want}.get(op, False)


def edges(node: dict) -> tuple[set[str], set[str]]:
    all_refs = [r for k in FIELDS for r in refs(node.get(k))]
    all_refs += when_paths(node.get("when"))
    parsed = (parse_ref(r) for r in all_refs)
    return {p[0] for p in parsed if p and p[0] != "inputs"}, set(node.get("after", []))


MAX_NODES = 50
MAX_DEPTH = 20
MAX_DEFINITION_BYTES = 256 * 1024
MAX_CODE_BYTES = 64 * 1024
ID_RE = re.compile(r"[a-z][a-z0-9_]{0,39}")
OPS = ("==", "!=", ">", ">=", "<", "<=", "exists")


def format_issue(i: dict) -> str:
    return f"{i['node'] or '-'}.{i['field']}: {i['message']}"


def _when_error(when) -> str | None:
    if not isinstance(when, dict):
        return "when must be an object"
    if "all" in when or "any" in when:
        subs = when["all"] if "all" in when else when["any"]
        if not isinstance(subs, list):
            return "all/any must be a list of conditions"
        if not subs:
            return "all/any must not be empty (an empty all is always true, an empty any never)"
        return next(filter(None, map(_when_error, subs)), None)
    if not isinstance(when.get("path"), str):
        return "when needs a string path"
    if when.get("op") not in OPS:
        return f"op must be one of {' '.join(OPS)}"
    if when["op"] != "exists" and "value" not in when:
        return f"op {when['op']} needs a value"
    return None


def _after_ok(after) -> bool:
    return isinstance(after, list) and all(isinstance(a, str) for a in after)


def _check_graph(nodes: dict, add) -> None:
    """Cycle, depth and may-be-skipped checks over the nodes that are objects."""
    data, order = {}, {}
    for nid, n in nodes.items():
        if isinstance(n, dict):
            d, a = edges(n) if _after_ok(n.get("after", [])) else (edges({**n, "after": []})[0], set())
            data[nid] = d & nodes.keys()
            order[nid] = (d | a) & nodes.keys()
    indeg = {k: len(v) for k, v in order.items()}
    ready = [k for k, c in indeg.items() if c == 0]
    topo = []
    while ready:
        k = ready.pop()
        topo.append(k)
        for j, ps in order.items():
            if k in ps:
                indeg[j] -= 1
                if indeg[j] == 0:
                    ready.append(j)
    if len(topo) < len(order):
        cyc = sorted(set(order) - set(topo))
        for k in cyc:
            add("error", k, "edges", f"cycle among: {', '.join(cyc)}")
        return
    depth = {}
    for k in topo:
        depth[k] = 1 + max((depth[p] for p in order[k]), default=0)
    if depth and max(depth.values()) > MAX_DEPTH:
        deepest = max(depth, key=depth.get)
        add("error", deepest, "edges", f"chain longer than {MAX_DEPTH} nodes")

    skip = {}
    for k in topo:
        skip[k] = bool(nodes[k].get("when")) or (bool(data[k]) and all(skip[p] for p in data[k]))
    for k in topo:
        n = nodes[k]
        for f in FIELDS:
            for r in refs(n.get(f)):
                p = parse_ref(r)
                if p and not p[2] and p[0] in skip and skip[p[0]]:
                    add("warning", k, f, f"{r!r} refers to a node that may be skipped")


def validate(defn: dict) -> list[dict]:
    issues: list[dict] = []

    def add(level, node, field, message):
        issues.append({"level": level, "node": node, "field": field, "message": message})

    nodes = defn.get("nodes") if isinstance(defn, dict) else None
    declared = defn.get("inputs", {}) if isinstance(defn, dict) else None
    if not isinstance(nodes, dict) or not isinstance(declared, dict):
        add("error", None, "definition", "definition must be an object with object nodes (and optional object inputs)")
        return issues
    if len(canonical(defn)) > MAX_DEFINITION_BYTES:
        add("error", None, "definition", f"definition over {MAX_DEFINITION_BYTES} bytes")
    if len(nodes) > MAX_NODES:
        add("error", None, "nodes", f"more than {MAX_NODES} nodes")

    for k, d in declared.items():
        if not isinstance(d, dict):
            add("error", None, "inputs", f"input {k!r} must be an object")

    def check_refs(nid, field, rs):
        for r in rs:
            p = parse_ref(r)
            if p is None:
                add("error", nid, field, f"bad reference {r!r}")
            elif p[0] == "inputs" and p[1][0] not in declared:
                add("error", nid, field, f"undeclared input {p[1][0]!r}")
            elif p[0] != "inputs" and p[0] not in nodes:
                add("error", nid, field, f"unknown node {p[0]!r}")

    for nid, n in nodes.items():
        if not ID_RE.fullmatch(nid) or nid == "inputs":
            add("error", nid, "id", "id must match ^[a-z][a-z0-9_]{0,39}$ and not be 'inputs'")
        if not isinstance(n, dict):
            add("error", nid, "kind", "node must be an object")
            continue
        kind = n.get("kind")
        if kind == "tool":
            if not isinstance(n.get("tool"), str) or n["tool"] not in TOOLS:
                add("error", nid, "tool", f"unknown tool {n.get('tool')!r}")
            else:
                args = n.get("args")
                for k in TOOLS[n["tool"]]["required"]:
                    if not isinstance(args, dict) or k not in args:
                        add("error", nid, "args", f"missing required arg {k!r}")
        elif kind == "code":
            code = n.get("code")
            if not isinstance(code, str):
                add("error", nid, "code", "code must be a string")
            elif len(code.encode()) > MAX_CODE_BYTES:
                add("error", nid, "code", f"code over {MAX_CODE_BYTES} bytes")
            t = n.get("timeout_seconds")
            if "timeout_seconds" in n and (
                isinstance(t, bool) or not isinstance(t, (int, float)) or not 1 <= t <= CODE_TIMEOUT_MAX
            ):
                add("error", nid, "timeout_seconds", f"must be a number in 1..{CODE_TIMEOUT_MAX}")
        elif kind == "agent":
            if not isinstance(n.get("prompt"), str):
                add("error", nid, "prompt", "prompt must be a string")
            if any(parse_ref(r) and parse_ref(r)[0] != "inputs" for r in refs(n.get("prompt"))):
                add("warning", nid, "prompt", "prompt references node outputs; pass them via inputs")
            mt = n.get("max_tokens")
            if "max_tokens" in n and (isinstance(mt, bool) or not isinstance(mt, int) or not 1 <= mt <= MAX_TOKENS_LIMIT):
                add("error", nid, "max_tokens", f"must be an integer in 1..{MAX_TOKENS_LIMIT}")
            s = n.get("schema")
            if not isinstance(s, dict) or s.get("type") != "object":
                add("error", nid, "schema", 'schema must be an object with type "object"')
        else:
            add("error", nid, "kind", "kind must be tool, code or agent")
        for f in FIELDS:
            check_refs(nid, f, refs(n.get(f)))
        check_refs(nid, "when", when_paths(n.get("when")))
        err = _when_error(n["when"]) if n.get("when") is not None else None
        if err:
            add("error", nid, "when", err)
        after = n.get("after", [])
        if not _after_ok(after) or any(a not in nodes for a in after):
            add("error", nid, "after", "after must list existing node ids")

    _check_graph(nodes, add)
    return issues


def plan(defn: dict) -> list[list[str]]:
    """Valid flow -> waves of node ids: every node in a wave only waits on earlier waves."""
    nodes = defn["nodes"]
    parents = {}
    for nid, n in nodes.items():
        data, after = edges(n)
        parents[nid] = (data | after) & nodes.keys()
    level: dict[str, int] = {}

    def lv(k):
        if k not in level:
            level[k] = 1 + max((lv(p) for p in parents[k]), default=0)
        return level[k]

    for k in nodes:
        lv(k)
    return [sorted(k for k, v in level.items() if v == n) for n in range(1, max(level.values(), default=0) + 1)]
