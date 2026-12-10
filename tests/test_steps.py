import os
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from braid.steps import TOOLS, StepError, run_code, run_tool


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


@pytest.mark.parametrize("raw", ["NaN", "Infinity", '{"a": -Infinity}', "\xff"])
def test_code_bad_output_values(tmp_path, raw):
    code = f"open('output.json','wb').write({raw!r}.encode('latin-1'))"
    with pytest.raises(StepError) as e:
        run_code(code, {}, tmp_path / "w", 10)
    assert e.value.error_class == "bad_output"


def test_code_stdin_is_closed(tmp_path):
    code = "import sys, json; json.dump(sys.stdin.read(), open('output.json','w'))"
    assert run_code(code, {}, tmp_path / "w", 10) == ""


def test_code_output_too_large(tmp_path, monkeypatch):
    monkeypatch.setattr("braid.steps.STEP_OUTPUT_MAX_BYTES", 10)
    with pytest.raises(StepError) as e:
        run_code("open('output.json','w').write('\"' + 'x' * 50 + '\"')", None, tmp_path, 10)
    assert e.value.error_class == "output_too_large"


def test_http_get_local_server():
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write("héllo".encode())

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        out = run_tool("http_get", {"url": f"http://127.0.0.1:{srv.server_port}/"})
    finally:
        srv.shutdown()
        srv.server_close()
    assert out == {"status": 200, "text": "héllo"}


@pytest.mark.parametrize("url", ["file:///etc/hostname", "ftp://example.com/x", "data:text/plain,hi", "/etc/hostname", 5])
def test_http_get_refuses_non_http_urls(url):
    with pytest.raises(StepError) as e:
        run_tool("http_get", {"url": url})
    assert e.value.error_class == "bad_url"


def test_code_step_does_not_see_secrets(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-secret")
    monkeypatch.setenv("MY_TOKEN", "tok")
    code = "import json, os; json.dump(sorted(os.environ), open('output.json', 'w'))"
    seen = run_code(code, {}, tmp_path / "w", 30)
    assert "ANTHROPIC_API_KEY" not in seen and "MY_TOKEN" not in seen
    assert ("PATH" in seen) == ("PATH" in os.environ)


def test_timeout_kills_processes_the_script_started(tmp_path):
    code = (
        "import subprocess, time\n"
        "p = subprocess.Popen(['sleep', '60'])\n"
        "open('child.pid', 'w').write(str(p.pid))\n"
        "time.sleep(60)\n"
    )
    wd = tmp_path / "w"
    with pytest.raises(StepError) as e:
        run_code(code, {}, wd, 1)
    assert e.value.error_class == "timeout"
    pid = int((wd / "child.pid").read_text())
    for _ in range(40):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    else:
        os.kill(pid, 9)
        pytest.fail("grandchild process survived the timeout")


def test_files_are_utf8(tmp_path):
    p = tmp_path / "u.txt"
    run_tool("write_file", {"path": str(p), "text": "héllo ✓"})
    assert p.read_bytes() == "héllo ✓".encode()
    assert run_tool("read_file", {"path": str(p)})["text"] == "héllo ✓"
    out = run_code("import json; json.dump('✓', open('output.json', 'w', encoding='utf-8'))", {}, tmp_path / "w", 30)
    assert out == "✓"


@pytest.fixture
def private_hosts_blocked():
    from braid import steps

    steps.set_block_private_hosts(True)
    yield
    steps.set_block_private_hosts(False)


def _serve():
    class H(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *a):
            pass

    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_loopback_allowed_by_default_and_blocked_when_asked(private_hosts_blocked):
    from braid import steps

    srv = _serve()
    url = f"http://127.0.0.1:{srv.server_port}/"
    try:
        with pytest.raises(StepError) as e:
            run_tool("http_get", {"url": url})
        assert e.value.error_class == "blocked_host"
        steps.set_block_private_hosts(False)
        assert run_tool("http_get", {"url": url})["text"] == "ok"
    finally:
        srv.shutdown()


@pytest.mark.parametrize("host", ["localhost", "10.0.0.5", "192.168.1.1", "169.254.169.254", "[::1]"])
def test_private_addresses_are_blocked(private_hosts_blocked, host):
    with pytest.raises(StepError) as e:
        run_tool("http_get", {"url": f"http://{host}/"})
    assert e.value.error_class == "blocked_host"


def test_redirect_to_private_host_is_blocked(private_hosts_blocked):
    import urllib.request

    from braid.steps import _Redirects

    req = urllib.request.Request("http://example.com/")
    with pytest.raises(StepError) as e:
        _Redirects().redirect_request(req, None, 302, "Found", {}, "http://169.254.169.254/latest")
    assert e.value.error_class == "blocked_host"
