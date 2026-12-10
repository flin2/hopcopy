# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import re
import subprocess
import sys
from io import StringIO
from pathlib import Path

from hopcopy.common import runner

ROOT = Path(__file__).resolve().parents[1]


def _run(*arguments: str) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(filter(None, [str(ROOT / "src"), env.get("PYTHONPATH", "")]))
    return subprocess.run(
        [sys.executable, "-m", "hopcopy", *arguments],
        cwd=ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def _usage_envelope(stdout: str) -> dict:
    lines = stdout.splitlines()
    assert len(lines) == 1
    result = json.loads(lines[0])
    assert list(result) == ["schema", "ok", "result", "error"]
    assert result["schema"] == 1
    assert result["ok"] is False
    assert result["error"]["code"] == "usage"
    assert re.fullmatch(r"^[a-z][a-z0-9_]*$", result["error"]["code"])
    assert list(result["error"]) == ["code", "message", "retry", "fix"]
    return result


def test_json_without_a_subcommand_returns_usage_envelope():
    result = _run("--json")
    assert result.returncode == 2
    assert result.stderr == ""
    _usage_envelope(result.stdout)


def test_json_parse_error_returns_usage_envelope():
    result = _run("--json", "--unknown-option")
    assert result.returncode == 2
    assert result.stderr == ""
    _usage_envelope(result.stdout)


def test_help_still_exits_successfully():
    result = _run("--help")
    assert result.returncode == 0
    assert "usage: hopcopy" in result.stdout


def test_runner_preserves_result_attached_to_interrupts():
    result = {"attempt": "attempt-1", "next": "hopcopy resume attempt-1"}
    for exception_type, status, message in (
        (KeyboardInterrupt, 130, "interrupted by SIGINT"),
        (runner._Terminated, 143, "interrupted by SIGTERM"),
    ):

        def command(kind=exception_type):
            error = kind()
            error.result = result
            raise error

        stdout = StringIO()
        stderr = StringIO()
        assert runner.run(command, json_output=True, stdout=stdout, stderr=stderr) == status
        response = json.loads(stdout.getvalue())
        assert response["result"] == result
        assert response["error"]["code"] == "interrupted"
        assert response["error"]["message"] == message
        assert stderr.getvalue() == ""

        stdout = StringIO()
        stderr = StringIO()
        assert (
            runner.run(
                command,
                json_output=False,
                stdout=stdout,
                stderr=stderr,
                render=lambda value: value["attempt"],
            )
            == status
        )
        assert stdout.getvalue() == "attempt-1\n"
        assert message in stderr.getvalue()
