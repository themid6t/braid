import json
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import Any

STEP_OUTPUT_MAX_BYTES = 10 * 1024 * 1024
AGENT_INPUT_MAX_BYTES = 200 * 1024
TOOL_TIMEOUT = 120
AGENT_TIMEOUT = 120
CODE_TIMEOUT_DEFAULT = 300
CODE_TIMEOUT_MAX = 900
DEFAULT_MODEL = "claude-haiku-5-5"


class StepError(Exception):
    def __init__(self, error_class: str, message: str = ""):
        super().__init__(message)
        self.error_class = error_class


def _read_file(args, timeout):
    p = args["path"]
    return {"path": p, "text": Path(p).read_text()}


def _write_file(args, timeout):
    p, text = args["path"], args["text"]
    if not isinstance(text, str):
        text = json.dumps(text)
    path = Path(p)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return {"path": p, "bytes": len(text.encode())}


def _http_get(args, timeout):
    with urllib.request.urlopen(args["url"], timeout=timeout) as r:
        body = r.read(STEP_OUTPUT_MAX_BYTES + 1)
        return {"status": r.status, "text": body.decode("utf-8", errors="replace")}


TOOLS: dict[str, dict] = {
    "echo": {"effect": "read", "required": [], "fn": lambda args, timeout: args},
    "read_file": {"effect": "read", "required": ["path"], "fn": _read_file},
    "write_file": {"effect": "write", "required": ["path", "text"], "fn": _write_file},
    "http_get": {"effect": "read", "required": ["url"], "fn": _http_get},
}


def run_tool(name: str, args: dict, timeout: float = TOOL_TIMEOUT):
    return TOOLS[name]["fn"](args, timeout)


def run_code(code: str, input_value, workdir: Path, timeout: float) -> Any:
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    (workdir / "step.py").write_text(code)
    (workdir / "input.json").write_text(json.dumps(input_value))
    try:
        with open(workdir / "log.txt", "w") as log:
            # ponytail: grandchildren not killed; use a process group if scripts spawn
            rc = subprocess.run(
                [sys.executable, "step.py"], cwd=workdir, stdout=log,
                stderr=subprocess.STDOUT, timeout=timeout, check=False,
            ).returncode
    except subprocess.TimeoutExpired:
        raise StepError("timeout") from None
    if rc != 0:
        raise StepError("code_error", f"exit {rc}, see log.txt")
    out = workdir / "output.json"
    if not out.exists():
        raise StepError("no_output")
    if out.stat().st_size > STEP_OUTPUT_MAX_BYTES:
        raise StepError("output_too_large")
    try:
        return json.loads(out.read_text())
    except json.JSONDecodeError:
        raise StepError("bad_output") from None
