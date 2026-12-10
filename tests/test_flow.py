import pytest

from braid.flow import digest, edges, eval_when, lookup, parse_ref, refs, resolve
from braid.steps import StepError

INPUTS = {"n": 5, "name": "x"}
OUTPUTS = {"a": {"count": 3, "obj": {"k": 1}, "items": [{"v": "first"}, {"v": "second"}], "nil": None}}


def test_exact_ref_keeps_type():
    assert resolve("{{a.output.count}}", INPUTS, OUTPUTS) == 3
    assert resolve("{{ a.output.obj }}", INPUTS, OUTPUTS) == {"k": 1}
    assert resolve({"x": ["{{inputs.n}}"]}, INPUTS, OUTPUTS) == {"x": [5]}
    assert resolve(7, INPUTS, OUTPUTS) == 7


def test_embedded_refs():
    assert resolve("hi {{inputs.name}}!", INPUTS, OUTPUTS) == "hi x!"
    assert resolve("o={{a.output.obj}}", INPUTS, OUTPUTS) == 'o={"k":1}'
    assert resolve("n={{a.output.nil}}", INPUTS, OUTPUTS) == "n=null"
    assert resolve("n={{a.output.count}}", INPUTS, OUTPUTS) == "n=3"


def test_array_index():
    assert resolve("{{a.output.items.1.v}}", INPUTS, OUTPUTS) == "second"
    with pytest.raises(StepError) as e:
        resolve("{{a.output.items.2}}", INPUTS, OUTPUTS)
    assert e.value.error_class == "template_missing"


def test_missing_path():
    with pytest.raises(StepError) as e:
        lookup("a.output.nope", INPUTS, OUTPUTS)
    assert e.value.error_class == "template_missing"
    assert lookup("a.output.nope?", INPUTS, OUTPUTS) is None
    with pytest.raises(StepError):
        lookup("inputs.zzz", INPUTS, OUTPUTS)
    assert lookup("a.output.nil", INPUTS, OUTPUTS) is None


def test_ref_to_absent_node():
    with pytest.raises(StepError) as e:
        lookup("b.output", INPUTS, OUTPUTS)
    assert e.value.error_class == "template_missing"
    assert lookup("b.output?", INPUTS, OUTPUTS) is None


def test_parse_ref():
    assert parse_ref("inputs.a.b") == ("inputs", ["a", "b"], False)
    assert parse_ref("n.output") == ("n", [], False)
    assert parse_ref("n.output.x.0?") == ("n", ["x", "0"], True)
    assert parse_ref("inputs") is None
    assert parse_ref("n.result") is None


def test_refs():
    assert refs({"a": ["x {{ a.output }} {{inputs.q?}}"], "b": 1}) == ["a.output", "inputs.q?"]


CASES = [
    ("==", 3, 3, True), ("==", 3, 4, False), ("!=", 3, 4, True), ("!=", 3, 3, False),
    (">", 3, 2, True), (">=", 3, 3, True), ("<", 3, 4, True), ("<=", 3, 2, False),
    (">", "b", "a", True), ("==", "a", "a", True), ("==", True, True, True),
    ("==", None, None, True), ("==", [1], [1], True), ("==", {"a": 1}, {"a": 1}, True),
    (">", True, False, False), (">", [2], [1], False), (">", None, None, False),
    ("!=", 3, "3", False), ("==", 3, "3", False), (">", 3, "2", False),
    ("==", True, 1, False), ("==", 1, 1.0, True),
]


@pytest.mark.parametrize("op,got,want,expected", CASES)
def test_eval_when_ops(op, got, want, expected):
    cond = {"path": "inputs.v", "op": op, "value": want}
    assert eval_when(cond, {"v": got}, {}) is expected


def test_eval_when_exists_and_missing():
    ex = {"path": "a.output.count", "op": "exists"}
    assert eval_when(ex, {}, OUTPUTS) is True
    assert eval_when({"path": "a.output.nope", "op": "exists"}, {}, OUTPUTS) is False
    assert eval_when({"path": "b.output", "op": "exists"}, {}, OUTPUTS) is False
    assert eval_when({"path": "b.output", "op": "!=", "value": 1}, {}, OUTPUTS) is False
    assert eval_when({"path": "a.output.nil", "op": "exists"}, {}, OUTPUTS) is True


def test_eval_when_all_any():
    t = {"path": "inputs.n", "op": "==", "value": 5}
    f = {"path": "inputs.n", "op": "==", "value": 6}
    assert eval_when({"all": [t, t]}, INPUTS, {}) is True
    assert eval_when({"all": [t, f]}, INPUTS, {}) is False
    assert eval_when({"any": [f, t]}, INPUTS, {}) is True
    assert eval_when({"any": [f, f]}, INPUTS, {}) is False
    assert eval_when({"all": [{"any": [f, t]}, t]}, INPUTS, {}) is True


def test_edges():
    node = {
        "args": {"p": "{{a.output.x}}"},
        "inputs": {"q": "{{b.output}} {{inputs.z}}"},
        "prompt": "see {{c.output?}}",
        "when": {"all": [{"path": "d.output.n", "op": ">", "value": 1}]},
        "after": ["e"],
    }
    assert edges(node) == ({"a", "b", "c", "d"}, {"e"})
    assert edges({}) == (set(), set())


def test_digest_stable():
    assert digest({"a": 1, "b": {"x": 1, "y": 2}}) == digest({"b": {"y": 2, "x": 1}, "a": 1})
    assert digest({"a": 1}) != digest({"a": 2})


def test_superscript_index_is_missing_not_crash():
    with pytest.raises(StepError):
        lookup("a.output.²", {}, {"a": [1, 2, 3]})


def test_plan_groups_steps_into_waves():
    from braid.flow import plan

    echo = {"kind": "tool", "tool": "echo", "args": {}}
    defn = {"nodes": {
        "a": echo, "b": echo,
        "c": {**echo, "args": {"x": "{{a.output.x?}}"}},
        "d": {**echo, "after": ["b", "c"]},
    }}
    assert plan(defn) == [["a", "b"], ["c"], ["d"]]
    assert plan({"nodes": {}}) == []
