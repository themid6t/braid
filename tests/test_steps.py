import time

import pytest

from braid.steps import StepError, TOOLS, run_code, run_tool


def test_echo():
    assert run_tool("echo", {"a": 1}) == {"a": 1}


def test_file_roundtrip(tmp_path):
    p = str(tmp_path / "sub" / "f.txt")
    assert run_tool("write_file", {"path": p, "text": "hi"}) == {"path": p, "bytes": 2}
    assert run_tool("read_file", {"path": p}) == {"path": p, "text": "hi"}
    run_tool("write_file", {"path": p, "text": {"a": 1}})
    assert run_tool("read_file", {"path": p})["text"] == '{"a": 1}'
    assert TOOLS["write_file"]["effect"] == "write"


def test_code_doubles(tmp_path):
    code = (
        "import json\n"
        "n = json.load(open('input.json'))\n"
        "json.dump(n * 2, open('output.json', 'w'))\n"
    )
    assert run_code(code, 21, tmp_path / "w", 10) == 42


def test_code_error(tmp_path):
    with pytest.raises(StepError) as e:
        run_code("import sys; sys.exit(3)", None, tmp_path, 10)
    assert e.value.error_class == "code_error"


def test_code_timeout(tmp_path):
    t = time.time()
    with pytest.raises(StepError) as e:
        run_code("import time; time.sleep(5)", None, tmp_path, 0.5)
    assert e.value.error_class == "timeout" and time.time() - t < 4


def test_code_no_output(tmp_path):
    with pytest.raises(StepError) as e:
        run_code("pass", None, tmp_path, 10)
    assert e.value.error_class == "no_output"
