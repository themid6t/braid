import hashlib
import json
import re

from braid.steps import StepError

REF = re.compile(r"\{\{\s*([^{}\s]+)\s*\}\}")
_MISSING = object()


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
        elif isinstance(cur, list) and seg.isdigit() and int(seg) < len(cur):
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
        return [p for sub in when.get("all", []) + when.get("any", []) for p in when_paths(sub)]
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
    all_refs = [r for k in ("args", "inputs", "prompt") for r in refs(node.get(k))]
    all_refs += when_paths(node.get("when"))
    parsed = (parse_ref(r) for r in all_refs)
    return {p[0] for p in parsed if p and p[0] != "inputs"}, set(node.get("after", []))
