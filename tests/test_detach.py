# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import pwd
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hopcopy.follow import attempt_is_busy
from support.launcher import ROOT, run_tool
from support.sites import stand_in_home, tool_env, write_config, write_site
from support.sshd import PrivateSSHServer


def _setup(tmp_path, server=None):
    env = tool_env(tmp_path)
    user = pwd.getpwuid(os.getuid()).pw_name
    local_home = Path(env["HOME"])
    remote_home = stand_in_home(tmp_path, "cluster1-home")
    local_work = local_home / "work"
    remote_work = remote_home / "work"
    incoming = remote_home / "incoming"
    local_work.mkdir()
    remote_work.mkdir()
    incoming.mkdir()
    route = {"direct": "allowed", "direct_max_bytes": 1_073_741_824}
    alias = "standin" if server is None else server.alias
    write_site(
        env,
        "workstation",
        user=user,
        alias="local",
        tables={"work": {"parents": [str(local_work)]}, "route": route},
    )
    write_site(
        env,
        "cluster1",
        user=user,
        hostnames=["*"],
        alias=alias,
        python=sys.executable,
        tables={"work": {"parents": [str(remote_work)]}, "route": route},
    )
    write_config(env, aliases={"workstation": "local", "cluster1": alias})
    if server is not None:
        ssh_dir = local_home / ".ssh"
        ssh_dir.mkdir()
        (ssh_dir / "config").write_text(server.ssh_config.read_text(encoding="utf-8"), encoding="utf-8")
        wrapper_dir = tmp_path / "ssh-bin"
        wrapper_dir.mkdir()
        wrapper = wrapper_dir / "ssh"
        real_ssh = shutil.which("ssh")
        assert real_ssh is not None
        wrapper.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "$PPID" >> "$HOPCOPY_TEST_SSH_CALLS"\n'
            'while [ ! -e "$HOPCOPY_TEST_SSH_RELEASE" ]; do sleep 0.05; done\n'
            f'exec "{real_ssh}" -F "$HOPCOPY_TEST_SSH_CONFIG" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        env["PATH"] = os.pathsep.join((str(wrapper_dir), env["PATH"]))
        env["HOPCOPY_TEST_SSH_RELEASE"] = str(tmp_path / "release-ssh")
        env["HOPCOPY_TEST_SSH_CONFIG"] = str(ssh_dir / "config")
        env["HOPCOPY_TEST_SSH_CALLS"] = str(tmp_path / "ssh-calls.log")
    source = local_home / "payload.bin"
    with source.open("wb"):
        pass
    state = Path(env["XDG_STATE_HOME"]) / "hopcopy"
    transports = {
        "cluster1": {"kind": "local-process", "python": sys.executable, "home": str(remote_home), "cwd": "/"},
        "workstation": {"kind": "local-process", "python": sys.executable, "home": str(local_home), "cwd": "/"},
    }
    env["PYTHONPATH"] = os.pathsep.join((str(ROOT / "src"), str(ROOT / "tests")))
    return env, source, incoming, state, transports


def _envelope(process):
    return json.loads(process.stdout.splitlines()[-1])


def _start_detached(env, source, destination, transports, request_id):
    return run_tool(
        [
            "copy",
            str(source),
            f"cluster1:{destination}",
            "--detach",
            "--request-id",
            request_id,
            "--json",
        ],
        env=env,
        transports=transports,
        timeout=20,
    )


def _wait_busy(directory, *, busy, timeout=15):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if attempt_is_busy(directory) is busy:
            return
        time.sleep(0.05)
    raise AssertionError(f"attempt lock did not become busy={busy} within {timeout} seconds")


def _ssh_call_parents(env):
    path = Path(env["HOPCOPY_TEST_SSH_CALLS"])
    if not path.exists():
        return []
    return [int(value) for value in path.read_text(encoding="utf-8").splitlines()]


def _wait_ssh_call_parents(env, *, count, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        parents = _ssh_call_parents(env)
        if len(parents) == count:
            return parents
        time.sleep(0.05)
    raise AssertionError(f"expected {count} SSH call(s), found {_ssh_call_parents(env)}")


@pytest.mark.sshd
def test_detached_copy_returns_before_transfer_and_follow_completes(tmp_path):
    with PrivateSSHServer(tmp_path / "sshd") as server:
        env, source, incoming, state, transports = _setup(tmp_path, server)
        with source.open("wb") as output:
            output.truncate(32 * 1024 * 1024)
        destination = incoming / "detached.bin"

        planning_started = time.monotonic()
        planning = run_tool(
            ["copy", str(source), f"cluster1:{destination}", "--plan", "--json"],
            env=env,
            transports=transports,
        )
        planning_elapsed = time.monotonic() - planning_started
        assert planning.returncode == 0, planning.stderr

        started = time.monotonic()
        copied = _start_detached(env, source, destination, transports, "detach-complete")
        elapsed = time.monotonic() - started

        assert copied.returncode == 0, copied.stderr
        result = _envelope(copied)["result"]
        attempt = result["attempt"]
        directory = state / "attempts" / attempt
        assert result["detached"] is True
        assert result["next"] == f"hopcopy follow {attempt}"
        assert elapsed <= planning_elapsed + 2, (planning_elapsed, elapsed)
        _wait_busy(directory, busy=True)
        assert not destination.exists(), "the gated child completed before its SSH transport was released"
        assert json.loads((directory / "record.json").read_text(encoding="utf-8"))["phase"] == "created"

        Path(env["HOPCOPY_TEST_SSH_RELEASE"]).touch()
        followed = run_tool(["follow", attempt, "--json"], env=env, timeout=30)
        assert followed.returncode == 0, followed.stderr
        lines = followed.stdout.splitlines()
        envelope = json.loads(lines[-1])
        assert envelope["result"]["outcome"] == "published"
        assert any(json.loads(line).get("event") == "transfer" for line in lines[:-1])
        assert destination.stat().st_size == 32 * 1024 * 1024
        log = (directory / "detached.log").read_text(encoding="utf-8")
        assert "published" in log


def test_detached_start_waits_for_child_lock_before_follow_and_retry(tmp_path, monkeypatch, capsys):
    from hopcopy.cli import main
    from hopcopy.common.transport import clear_transport_override
    from support.launcher import _install_transports

    with PrivateSSHServer(tmp_path / "sshd") as server:
        env, source, incoming, state, transports = _setup(tmp_path, server)
        source.write_bytes(b"payload")
        destination = incoming / "delayed.bin"
        starts_path = tmp_path / "resume-starts.log"
        wrapper = tmp_path / "delayed-python"
        real_python = sys.executable
        wrapper.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' resume >> \"$HOPCOPY_TEST_RESUME_STARTS\"\n"
            "sleep 1\n"
            f'exec "{real_python}" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        transport_path = Path(env["HOME"]) / "transports.json"
        transport_path.write_text(json.dumps(transports), encoding="utf-8")
        runtime_env = dict(env)
        runtime_env.update(
            PYTHONPATH=os.pathsep.join((str(ROOT / "src"), str(ROOT / "tests"))),
            HOPCOPY_TEST_TRANSPORTS=str(transport_path),
            HOPCOPY_TEST_RESUME_STARTS=str(starts_path),
        )
        env_keys = (
            "HOME",
            "XDG_CONFIG_HOME",
            "XDG_STATE_HOME",
            "PATH",
            "PYTHONPATH",
            "HOPCOPY_TEST_TRANSPORTS",
            "HOPCOPY_TEST_RESUME_STARTS",
            "HOPCOPY_TEST_SSH_RELEASE",
            "HOPCOPY_TEST_SSH_CONFIG",
            "HOPCOPY_TEST_SSH_CALLS",
        )
        for key in env_keys:
            monkeypatch.setenv(key, runtime_env[key])
        _install_transports(runtime_env)
        monkeypatch.setattr(sys, "executable", str(wrapper))

        def invoke(*arguments):
            code = main(list(arguments))
            captured = capsys.readouterr()
            return subprocess.CompletedProcess(arguments, code, captured.out, captured.err)

        try:
            args = (
                "copy",
                str(source),
                f"cluster1:{destination}",
                "--detach",
                "--request-id",
                "detach-delayed",
                "--json",
            )
            copied = invoke(*args)
            assert copied.returncode == 0, copied.stderr
            attempt = _envelope(copied)["result"]["attempt"]
            directory = state / "attempts" / attempt
            following = subprocess.Popen(
                [real_python, "-m", "hopcopy", "follow", attempt, "--json"],
                cwd=ROOT,
                env=runtime_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            retried = invoke(*args)
            time.sleep(0.15)
            resume_starts = starts_path.read_text(encoding="utf-8").splitlines()
            Path(env["HOPCOPY_TEST_SSH_RELEASE"]).touch()
            followed_stdout, followed_stderr = following.communicate(timeout=30)
            followed = subprocess.CompletedProcess(
                following.args, following.returncode, followed_stdout, followed_stderr
            )

            assert retried.returncode == 0, retried.stderr
            assert _envelope(retried)["result"]["attempt"] == attempt
            assert followed.returncode == 0 and _envelope(followed)["result"]["outcome"] == "published", (
                followed.returncode,
                followed.stdout,
                followed.stderr,
            )
            assert resume_starts == ["resume"], resume_starts
        finally:
            clear_transport_override()
            Path(env["HOPCOPY_TEST_SSH_RELEASE"]).touch()
            if "directory" in locals() and directory.exists():
                _wait_busy(directory, busy=False)


def test_detached_child_exit_before_lock_returns_open_attempt_state(tmp_path, monkeypatch, capsys):
    from hopcopy.cli import main
    from hopcopy.common.transport import clear_transport_override
    from support.launcher import _install_transports

    env, source, incoming, state, transports = _setup(tmp_path)
    source.write_bytes(b"payload")
    destination = incoming / "exited.bin"
    wrapper = tmp_path / "exiting-python"
    wrapper.write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
    wrapper.chmod(0o755)
    transport_path = Path(env["HOME"]) / "transports.json"
    transport_path.write_text(json.dumps(transports), encoding="utf-8")
    runtime_env = dict(env)
    runtime_env.update(
        PYTHONPATH=os.pathsep.join((str(ROOT / "src"), str(ROOT / "tests"))),
        HOPCOPY_TEST_TRANSPORTS=str(transport_path),
    )
    for key in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME", "PYTHONPATH", "HOPCOPY_TEST_TRANSPORTS"):
        monkeypatch.setenv(key, runtime_env[key])
    _install_transports(runtime_env)
    monkeypatch.setattr(sys, "executable", str(wrapper))

    try:
        code = main(["copy", str(source), f"cluster1:{destination}", "--detach", "--json"])
        captured = capsys.readouterr()
        envelope = json.loads(captured.out.splitlines()[-1])

        assert code == 6
        assert envelope["error"]["code"] == "attempt_open"
        assert envelope["result"]["attempt"]
        assert envelope["result"]["detached"] is False
        assert envelope["result"]["next"] == f"hopcopy resume {envelope['result']['attempt']}"
        assert len(list((state / "attempts").iterdir())) == 1
    finally:
        clear_transport_override()


@pytest.mark.sshd
def test_detached_human_output_names_attempt_and_follow(tmp_path):
    with PrivateSSHServer(tmp_path / "sshd") as server:
        env, source, incoming, _state, transports = _setup(tmp_path, server)
        source.write_bytes(b"payload")
        destination = incoming / "human.bin"
        copied = run_tool(
            ["copy", str(source), f"cluster1:{destination}", "--detach"],
            env=env,
            transports=transports,
        )

        assert copied.returncode == 0, copied.stderr
        lines = copied.stdout.splitlines()
        attempt_line = next((line for line in lines if line.startswith("attempt: ")), None)
        assert attempt_line is not None, copied.stdout
        attempt = attempt_line.partition(": ")[2]
        assert f"next: hopcopy follow {attempt}" in lines

        Path(env["HOPCOPY_TEST_SSH_RELEASE"]).touch()
        followed = run_tool(["follow", attempt, "--json"], env=env, timeout=30)
        assert followed.returncode == 0, followed.stderr
        assert _envelope(followed)["result"]["outcome"] == "published"


@pytest.mark.sshd
def test_detached_retries_do_not_duplicate_child_and_retry_after_kill_resumes(tmp_path):
    with PrivateSSHServer(tmp_path / "sshd") as server:
        env, source, incoming, state, transports = _setup(tmp_path, server)
        with source.open("wb") as output:
            output.truncate(16 * 1024 * 1024)
        destination = incoming / "retry.bin"
        copied = _start_detached(env, source, destination, transports, "detach-retry")
        assert copied.returncode == 0, copied.stderr
        attempt = _envelope(copied)["result"]["attempt"]
        directory = state / "attempts" / attempt
        _wait_busy(directory, busy=True)

        first_child = _wait_ssh_call_parents(env, count=1)
        for _ in range(2):
            retried = _start_detached(env, source, destination, transports, "detach-retry")
            assert retried.returncode == 0, retried.stderr
            replay = _envelope(retried)["result"]
            assert replay["attempt"] == attempt
            assert replay["detached"] is True
            assert replay["next"] == f"hopcopy follow {attempt}"
        assert _wait_ssh_call_parents(env, count=1) == first_child

        child_pid = first_child[0]
        os.killpg(child_pid, signal.SIGKILL)
        _wait_busy(directory, busy=False)

        restarted = _start_detached(env, source, destination, transports, "detach-retry")
        assert restarted.returncode == 0, restarted.stderr
        replay = _envelope(restarted)["result"]
        assert replay["attempt"] == attempt
        assert replay["detached"] is True
        _wait_busy(directory, busy=True)
        replacement = _wait_ssh_call_parents(env, count=2)
        assert replacement[0] == child_pid
        assert replacement[1] != child_pid

        Path(env["HOPCOPY_TEST_SSH_RELEASE"]).touch()
        followed = run_tool(["follow", attempt, "--json"], env=env, timeout=30)
        assert followed.returncode == 0, followed.stderr
        assert json.loads(followed.stdout.splitlines()[-1])["result"]["outcome"] == "published"
        assert destination.stat().st_size == 16 * 1024 * 1024
        journal = [
            json.loads(line)
            for line in (state / "journal.jsonl").read_text(encoding="utf-8").splitlines()
            if json.loads(line).get("attempt") == attempt
        ]
        assert len(journal) == 1
        assert len([path for path in (state / "attempts").iterdir() if path.is_dir()]) == 1


def test_detached_refusal_returns_without_creating_an_attempt_or_child(tmp_path):
    env, source, incoming, state, transports = _setup(tmp_path)
    destination = incoming / "exists.bin"
    destination.write_bytes(b"existing")
    result = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--detach", "--json"],
        env=env,
        transports=transports,
    )

    assert result.returncode == 3
    assert _envelope(result)["error"]["code"] == "destination_exists"
    assert not (state / "attempts").exists()


def test_detached_plan_matches_the_foreground_plan(tmp_path):
    env, source, incoming, _state, transports = _setup(tmp_path)
    source.write_bytes(b"payload")
    destination = incoming / "planned.bin"
    ordinary = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--plan", "--json"],
        env=env,
        transports=transports,
    )
    detached = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--plan", "--detach", "--json"],
        env=env,
        transports=transports,
    )

    assert ordinary.returncode == detached.returncode == 0
    ordinary_envelope = _normalise_space_facts(_envelope(ordinary))
    detached_envelope = _normalise_space_facts(_envelope(detached))
    assert detached_envelope == ordinary_envelope


def _normalise_space_facts(envelope):
    if isinstance(envelope, dict):
        return {
            key: _normalise_space_facts(value)
            for key, value in envelope.items()
            if key not in ("free_bytes", "free_inodes")
        }
    if isinstance(envelope, list):
        return [_normalise_space_facts(value) for value in envelope]
    return envelope
