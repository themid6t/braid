import pytest

from braid.flow import validate


def flow(**nodes):
    return {"inputs": {"p": {}}, "nodes": nodes}


GOOD = flow(
    a={"kind": "tool", "tool": "read_file", "args": {"path": "{{inputs.p}}"}},
    b={"kind": "code", "code": "print(1)", "inputs": {"t": "{{a.output.text}}"}},
    c={"kind": "agent", "prompt": "x {{inputs.p}}", "inputs": {"n": "{{b.output.n}}"}, "schema": {"type": "object"}},
)


def has(issues, node, field, level="error"):
    return any(i["node"] == node and i["field"] == field and i["level"] == level for i in issues)


def test_valid():
    assert validate(GOOD) == []


def test_not_dict():
    assert has(validate({"nodes": []}), None, "definition")
    assert has(validate([]), None, "definition")


def test_node_errors():
    cases = [
        ("Bad", {"kind": "code", "code": "x"}, "id"),
        ("n", {"kind": "nope"}, "kind"),
        ("n", {"kind": "tool", "tool": "zzz", "args": {}}, "tool"),
        ("n", {"kind": "tool", "tool": "read_file", "args": {}}, "args"),
        ("n", {"kind": "tool", "tool": "echo", "args": {"x": "{{inputs.q}}"}}, "args"),
        ("n", {"kind": "tool", "tool": "echo", "args": {"x": "{{zz.output.q}}"}}, "args"),
        ("n", {"kind": "tool", "tool": "echo", "args": {}, "after": ["zz"]}, "after"),
        ("n", {"kind": "agent", "prompt": "x", "schema": {"type": "array"}}, "schema"),
        ("n", {"kind": "code", "code": "x" * 70000}, "code"),
        ("n", {"kind": "code", "code": "x", "timeout_seconds": 901}, "timeout_seconds"),
        ("n", {"kind": "code", "code": "x", "when": {"path": "inputs.p", "op": "~", "value": 1}}, "when"),
        ("n", {"kind": "code", "code": "x", "when": {"path": "inputs.q", "op": "exists"}}, "when"),
    ]
    for nid, node, field in cases:
        assert has(validate(flow(**{nid: node})), nid, field), (node, field)


def test_cycle():
    mk = lambda n: {"kind": "code", "code": "x", "after": [n]}
    issues = validate(flow(a=mk("c"), b=mk("a"), c=mk("b")))
    errs = [i for i in issues if i["field"] == "edges"]
    assert {i["node"] for i in errs} == {"a", "b", "c"}
    assert all("a" in i["message"] and "b" in i["message"] and "c" in i["message"] for i in errs)


def test_depth_and_size():
    nodes = {f"n{i}": {"kind": "code", "code": "x", "after": [f"n{i-1}"] if i else []} for i in range(21)}
    assert has(validate(flow(**nodes)), "n20", "edges")
    nodes = {f"n{i}": {"kind": "code", "code": "x"} for i in range(51)}
    assert has(validate(flow(**nodes)), None, "nodes")


def test_may_skip_warning():
    a = {"kind": "code", "code": "x", "when": {"path": "inputs.p", "op": "exists"}}
    req = flow(a=a, b={"kind": "code", "code": "x", "inputs": {"v": "{{a.output.v}}"}})
    opt = flow(a=a, b={"kind": "code", "code": "x", "inputs": {"v": "{{a.output.v?}}"}})
    assert has(validate(req), "b", "inputs", "warning")
    assert validate(opt) == []


@pytest.mark.parametrize(
    "patch,field",
    [
        ({"when": {"all": "x"}}, "when"),
        ({"when": {"any": [1]}}, "when"),
        ({"when": "x"}, "when"),
        ({"when": {"op": "=="}}, "when"),
        ({"when": {"path": "inputs.p"}}, "when"),
        ({"tool": ["x"]}, "tool"),
        ({"after": [["x"]]}, "after"),
        ({"after": [3]}, "after"),
    ],
)
def test_malformed_shapes_reported_not_crashing(patch, field):
    n = {"kind": "tool", "tool": "echo", **patch}
    assert has(validate(flow(a=n)), "a", field)


def test_agent_prompt_node_ref_warns():
    g = flow(
        a={"kind": "tool", "tool": "echo"},
        b={"kind": "agent", "prompt": "see {{a.output.x}}", "schema": {"type": "object"}},
    )
    assert has(validate(g), "b", "prompt", "warning")


def test_non_object_input_declaration_is_an_error():
    g = {"inputs": {"x": 1}, "nodes": {}}
    assert any("'x'" in i["message"] and i["level"] == "error" for i in validate(g))


@pytest.mark.parametrize("nid", ["a\n", "inputs"])
def test_bad_or_reserved_ids(nid):
    assert has(validate(flow(**{nid: {"kind": "code", "code": "x"}})), nid, "id")


def test_when_on_possibly_skipped_node_does_not_warn():
    a = {"kind": "code", "code": "x", "when": {"path": "inputs.p", "op": "exists"}}
    b = {"kind": "code", "code": "x", "when": {"path": "a.output.v", "op": "exists"}}
    assert validate(flow(a=a, b=b)) == []


def test_structural_errors():
    big = flow(a={"kind": "code", "code": "x", "inputs": {"t": "y" * 270_000}})
    assert has(validate(big), None, "definition")
    assert has(validate(flow(a={"kind": "tool", "tool": "echo", "args": {"x": "{{oops}}"}})), "a", "args")
    assert has(validate(flow(a=5)), "a", "kind")
    assert has(validate(flow(a={"kind": "code", "code": 1})), "a", "code")
    assert has(validate(flow(a={"kind": "agent", "prompt": 1, "schema": {"type": "object"}})), "a", "prompt")


def _tool_with(when):
    return {"inputs": {"x": {}}, "nodes": {"a": {"kind": "tool", "tool": "echo", "args": {}, "when": when}}}


@pytest.mark.parametrize("when", [{"all": []}, {"any": []}, {"path": "inputs.x", "op": "=="},
                                  {"all": [{"path": "inputs.x", "op": ">"}]}])
def test_when_that_can_never_work_is_an_error(when):
    assert [i for i in validate(_tool_with(when)) if i["level"] == "error" and i["field"] == "when"]


@pytest.mark.parametrize("when", [{"path": "inputs.x", "op": "exists"}, {"path": "inputs.x", "op": "==", "value": None},
                                  {"all": [{"path": "inputs.x", "op": "!=", "value": 1}]}])
def test_valid_when_still_passes(when):
    assert validate(_tool_with(when)) == []


def _agent(**extra):
    return {"nodes": {"a": {"kind": "agent", "prompt": "p", "schema": {"type": "object"}, **extra}}}


@pytest.mark.parametrize("mt", [0, -1, 64001, 1.5, "100", True])
def test_bad_max_tokens_is_an_error(mt):
    assert [i for i in validate(_agent(max_tokens=mt)) if i["field"] == "max_tokens"]


def test_good_max_tokens_passes():
    assert validate(_agent(max_tokens=8000)) == []
