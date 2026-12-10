# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import pty
import pwd
import select
import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hopcopy.common import transport as transport_module
from hopcopy.common.transport import SSHTransport
from support.launcher import ROOT, run_tool
from support.relay import StandInRelay
from support.sites import stand_in_home, tool_env, write_config, write_site


def _result(process):
    return json.loads(process.stdout.splitlines()[-1])


def _run_in_pty(args, env, transports, *, timeout=30):
    transport_file = Path(env["HOME"]) / "setup-transports.json"
    transport_file.write_text(json.dumps(transports), encoding="utf-8")
    environment = dict(env)
    environment["HOPCOPY_TEST_TRANSPORTS"] = str(transport_file)
    environment["PYTHONPATH"] = os.pathsep.join((str(ROOT / "src"), str(ROOT / "tests")))
    environment["RCLONE_STANDIN_LEAK"] = "1"
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-m", "support.launcher", *args],
        cwd=ROOT / "tests",
        env=environment,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        close_fds=True,
        start_new_session=True,
    )
    os.close(slave)
    output = bytearray()
    sent_quit = False
    sent_password = False
    sent_confirmation = False
    deadline = time.monotonic() + timeout
    try:
        while process.poll() is None:
            if time.monotonic() >= deadline:
                os.killpg(process.pid, signal.SIGKILL)
                break
            ready, _write, _error = select.select([master], [], [], 0.1)
            if not ready:
                continue
            try:
                block = os.read(master, 65536)
            except OSError:
                break
            if not block:
                break
            output.extend(block)
            if not sent_quit and b"q) Quit config" in output:
                os.write(master, b"q\n")
                sent_quit = True
            prompt = output.lower()
            if not sent_password and b"enter" in prompt and b"password" in prompt:
                os.write(master, b"standin config password\n")
                sent_password = True
            if not sent_confirmation and b"confirm" in prompt and b"password" in prompt:
                os.write(master, b"standin config password\n")
                sent_confirmation = True
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=2)
        while select.select([master], [], [], 0)[0]:
            try:
                block = os.read(master, 65536)
            except OSError:
                break
            if not block:
                break
            output.extend(block)
    finally:
        os.close(master)
    process.wait(timeout=timeout)
    return process.returncode, output.decode("utf-8", "replace")


def _recording_rclone(path, real_rclone, log):
    path.write_text(
        "#!" + sys.executable + "\n"
        "import json, os, sys\n"
        f"with open({str(log)!r}, 'a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps({'args': sys.argv[1:], 'stdin_tty': sys.stdin.isatty(), "
        "'rclone_env': sorted(key for key in os.environ if key.upper().startswith('RCLONE_'))}) + '\\n')\n"
        f"os.execv({str(real_rclone)!r}, [{str(real_rclone)!r}, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    path.chmod(0o700)


def _relay(standin, *, require_encrypted, credential):
    return {
        "rclone": standin.binary,
        "config": str(standin.config),
        "remote": "standin",
        "root": os.path.relpath(standin.backing, "/"),
        "require_encrypted_config": require_encrypted,
        "credential": {"command": [str(credential)], "timeout_seconds": 5},
    }


@pytest.mark.parametrize(
    ("python", "relative_path"),
    (("~/miniconda3/bin/python", "miniconda3/bin/python"), ("$HOME/py/bin/python3", "py/bin/python3")),
)
def test_ssh_site_setup_expands_configured_interpreter_and_quotes_arguments(
    tmp_path, monkeypatch, python, relative_path
):
    home = tmp_path / "home"
    executable = home / relative_path
    executable.parent.mkdir(parents=True)
    arguments_path = tmp_path / "arguments.txt"
    executable.write_text('#!/bin/sh\nprintf \'%s\\n\' "$@" > "$ARGUMENTS_PATH"\n', encoding="utf-8")
    executable.chmod(0o700)
    real_run = subprocess.run
    sent = {}

    def run_ssh_argv(argv, *, env, check):
        sent["command"] = argv[-1]
        shell_env = dict(env)
        shell_env.update(HOME=str(home), ARGUMENTS_PATH=str(arguments_path))
        return real_run(["sh", "-c", argv[-1]], env=shell_env, check=check)

    monkeypatch.setattr(transport_module.subprocess, "run", run_ssh_argv)
    transport = SSHTransport("cluster1", fresh_login=False, login_shell=False, python=python)
    command = ["-c", "print('hello world')", "argument with spaces", "semi;colon"]

    assert transport.run_interactive(command, interpreter=python) == 0
    assert sent["command"] == '"$HOME/' + relative_path + '" ' + shlex.join(command)
    assert arguments_path.read_text(encoding="utf-8").splitlines() == command


def test_site_setup_requires_a_terminal_before_running_anything(tmp_path):
    env = tool_env(tmp_path)
    user = pwd.getpwuid(os.getuid()).pw_name
    log = tmp_path / "rclone-calls.jsonl"
    wrapper = tmp_path / "rclone-wrapper-never-run"
    home = Path(env["HOME"])
    (home / "work").mkdir()
    write_site(
        env,
        "workstation",
        user=user,
        alias="local",
        tables={
            "work": {"parents": [str(home / "work")], "synced_roots": []},
            "relay": {
                "rclone": str(wrapper),
                "config": str(tmp_path / "unused.conf"),
                "remote": "standin",
                "root": "relay",
            },
        },
    )
    write_config(env, aliases={"workstation": "local"})

    process = run_tool(["site", "setup", "workstation", "--json"], env=env)
    assert process.returncode == 2
    assert _result(process)["error"]["code"] == "usage"
    assert "requires a terminal" in _result(process)["error"]["message"]
    assert not log.exists()

    write_site(
        env,
        "cluster2",
        user=user,
        tables={"work": {"parents": [str(home / "work")], "synced_roots": []}},
    )
    code, output = _run_in_pty(["site", "setup", "cluster2", "--json"], env, {})
    result = json.loads(output.splitlines()[-1])
    assert code == 2
    assert result["error"]["code"] == "config_invalid"
    assert "[relay]" in result["error"]["message"]


@pytest.mark.rclone
def test_site_setup_runs_dialogue_encryption_and_checks_on_local_and_local_process(tmp_path):
    env = tool_env(tmp_path)
    user = pwd.getpwuid(os.getuid()).pw_name
    local_home = Path(env["HOME"])
    (local_home / "work").mkdir()
    local = StandInRelay(tmp_path / "local-relay", "plain")
    local.config.chmod(0o600)
    local_wrapper = tmp_path / "rclone-local"
    local_log = tmp_path / "local-rclone.jsonl"
    _recording_rclone(local_wrapper, local.binary, local_log)
    password = "standin config password"
    local_password = tmp_path / "local-config-password"
    local_password.write_text("#!/bin/sh\nprintf '%s\\n' '" + password + "'\n", encoding="utf-8")
    local_password.chmod(0o700)
    local_relay = _relay(local, require_encrypted=True, credential=local_password)
    local_relay["rclone"] = str(local_wrapper)
    write_site(
        env,
        "workstation",
        user=user,
        alias="local",
        tables={"work": {"parents": [str(local_home / "work")], "synced_roots": []}, "relay": local_relay},
    )
    write_config(env, aliases={"workstation": "local"})

    remote_home = stand_in_home(tmp_path, "remote-home")
    (remote_home / "work").mkdir()
    remote = StandInRelay(tmp_path / "remote-relay", "encrypted")
    remote.config.chmod(0o600)
    remote_wrapper = tmp_path / "rclone-remote"
    remote_log = tmp_path / "remote-rclone.jsonl"
    _recording_rclone(remote_wrapper, remote.binary, remote_log)
    remote_relay = _relay(remote, require_encrypted=True, credential=remote.password_command)
    remote_relay["rclone"] = str(remote_wrapper)
    write_site(
        env,
        "cluster1",
        user=user,
        tables={"work": {"parents": [str(remote_home / "work")], "synced_roots": []}, "relay": remote_relay},
    )
    transports = {
        "cluster1": {
            "kind": "local-process",
            "python": sys.executable,
            "home": str(remote_home),
            "cwd": "/",
        }
    }

    local_code, local_output = _run_in_pty(["site", "setup", "workstation", "--json"], env, {})
    assert local_code == 0, local_output
    assert "rclone config encryption set" in local_output
    assert "relay.remote" in local_output
    local_records = [json.loads(line) for line in local_log.read_text(encoding="utf-8").splitlines()]
    local_calls = [item for item in local_records if "config" in item["args"]]
    assert local_calls[0]["args"][0] == "--config"
    assert local_calls[0]["stdin_tty"] is True
    assert local_calls[0]["rclone_env"] == []
    assert any(item["args"][-3:] == ["config", "encryption", "set"] for item in local_calls)
    assert all("--password-command" not in item["args"] for item in local_calls)

    remote_code, remote_output = _run_in_pty(["site", "setup", "cluster1", "--json"], env, transports)
    assert remote_code == 0, remote_output
    remote_records = [json.loads(line) for line in remote_log.read_text(encoding="utf-8").splitlines()]
    remote_calls = [item for item in remote_records if "config" in item["args"]]
    wizard = remote_calls[0]
    assert wizard["args"][0] == "--config"
    assert wizard["args"][-1] == "config"
    assert wizard["stdin_tty"] is True
    assert wizard["rclone_env"] == []
    password_index = wizard["args"].index("--password-command")
    password_command = wizard["args"][password_index + 1]
    assert remote.password not in " ".join(wizard["args"])
    password_script = Path(password_command.split()[-1])
    assert not password_script.exists()
    assert not password_script.parent.exists()
    assert not any(item["args"][-3:] == ["config", "encryption", "set"] for item in remote_calls)
    assert all("RCLONE_STANDIN_LEAK" not in item["rclone_env"] for item in remote_records)
