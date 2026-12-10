# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""End-to-end check for the programs stage gate."""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import select
import shlex
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_checkpoint_matrix import _assert_completed, _object_snapshot

from hopcopy.follow import attempt_is_busy
from support.launcher import ROOT
from support.relay import StandInRelay
from support.sites import stand_in_home, tool_env, write_config, write_site
from support.sshd import PrivateSSHServer


def _setup(tmp_path: Path, server: PrivateSSHServer, relay: StandInRelay):
    env = tool_env(tmp_path)
    user = pwd.getpwuid(os.getuid()).pw_name
    workstation = Path(env["HOME"])
    remote_home = stand_in_home(tmp_path, "cluster1-home")
    homes = {"workstation": workstation, "cluster1": remote_home}
    for home in homes.values():
        (home / "work").mkdir()
        (home / "incoming").mkdir()
        (home / "outgoing").mkdir()

    relay.config.chmod(0o600)
    route = {"direct": "never", "direct_max_bytes": 1, "fallback": "evidence"}
    wrapper, failure_marker, delete_trace = _payload_delete_fault(tmp_path, relay)
    relay_root = os.path.relpath(relay.backing, "/")
    common_relay = {
        "config": str(relay.config),
        "remote": "standin",
        "root": relay_root,
        "require_encrypted_config": False,
        "args": ["--bwlimit", "2M"],
        "secrets": {},
    }
    write_site(
        env,
        "workstation",
        user=user,
        alias="local",
        tables={
            "work": {"parents": [str(workstation / "work")], "synced_roots": []},
            "route": route,
            "relay": {**common_relay, "rclone": str(wrapper)},
        },
    )
    write_site(
        env,
        "cluster1",
        user=user,
        alias=server.alias,
        python=sys.executable,
        tables={
            "work": {"parents": [str(remote_home / "work")], "synced_roots": []},
            "route": route,
            "relay": {**common_relay, "rclone": str(wrapper)},
        },
    )
    write_config(env, aliases={"workstation": "local", "cluster1": server.alias})
    ssh_dir = workstation / ".ssh"
    ssh_dir.mkdir()
    (ssh_dir / "config").write_text(server.ssh_config.read_text(encoding="utf-8"), encoding="utf-8")
    ssh_binary = shutil.which("ssh")
    assert ssh_binary is not None
    ssh_bin = tmp_path / "ssh-bin"
    ssh_bin.mkdir()
    ssh_wrapper = ssh_bin / "ssh"
    ssh_wrapper.write_text(
        f'#!/bin/sh\nexec {shlex.quote(ssh_binary)} -F "$HOPCOPY_TEST_SSH_CONFIG" "$@"\n',
        encoding="utf-8",
    )
    ssh_wrapper.chmod(0o700)

    source = workstation / "outgoing" / "payload.bin"
    with source.open("wb") as output:
        block = bytes(range(256)) * 4096
        for _ in range(16):
            output.write(block)
    destination = remote_home / "incoming" / "copied.bin"
    state = Path(env["XDG_STATE_HOME"]) / "hopcopy"
    transports = {
        "workstation": {"kind": "local-process", "python": sys.executable, "home": str(workstation), "cwd": "/"},
        "cluster1": {"kind": "ssh", "ssh_config": str(server.ssh_config)},
    }
    transport_path = workstation / "transports.json"
    transport_path.write_text(json.dumps(transports), encoding="utf-8")
    env.update(
        HOPCOPY_TEST_TRANSPORTS=str(transport_path),
        HOPCOPY_TEST_SSH_CONFIG=str(server.ssh_config),
        PYTHONPATH=os.pathsep.join((str(ROOT / "src"), str(ROOT / "tests"))),
        PATH=os.pathsep.join((str(ssh_bin), env["PATH"])),
    )
    return env, homes, source, destination, state, relay.backing, failure_marker, delete_trace


def _payload_delete_fault(root: Path, relay: StandInRelay) -> tuple[Path, Path, Path]:
    wrapper = root / "rclone-fail-payload-delete-once"
    marker = root / "payload-delete-failed"
    trace = root / "delete-trace.log"
    wrapper.write_text(
        "#!/bin/sh\n"
        "cd /\n"
        "command=\nlast=\n"
        'for arg do\n  [ "$arg" = "deletefile" ] && command=deletefile\n  last=$arg\ndone\n'
        'if [ "$command" = "deletefile" ]; then\n'
        '  case "$last" in\n'
        "    */payload)\n"
        f"      if [ ! -e {shlex.quote(str(marker))} ]; then\n"
        f"        : > {shlex.quote(str(marker))}\n"
        f"        printf 'failed %s\\n' \"$last\" >> {shlex.quote(str(trace))}\n"
        "        exit 23\n"
        "      fi\n"
        f"      printf 'passed %s\\n' \"$last\" >> {shlex.quote(str(trace))}\n"
        "      ;;\n"
        f"    *) printf 'passed %s\\n' \"$last\" >> {shlex.quote(str(trace))} ;;\n"
        "  esac\n"
        "fi\n"
        f'exec {shlex.quote(relay.binary)} "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    return wrapper, marker, trace


def _mcp_client(env: dict[str, str]) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "support.launcher", "mcp"],
        cwd=ROOT / "tests",
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )


def _rpc(client: subprocess.Popen[str], request_id: int, method: str, params: dict) -> dict:
    assert client.stdin is not None and client.stdout is not None
    client.stdin.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}) + "\n")
    client.stdin.flush()
    line = client.stdout.readline()
    assert line, f"MCP server exited with {client.poll()} before responding to {method}"
    response = json.loads(line)
    assert response["id"] == request_id
    return response


def _mcp_tool(client: subprocess.Popen[str], request_id: int, name: str, arguments: dict) -> dict:
    response = _rpc(
        client,
        request_id,
        "tools/call",
        {"name": name, "arguments": arguments},
    )
    assert response.get("error") is None, response
    return response["result"]["structuredContent"]


def _start_follow(env: dict[str, str], attempt: str) -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, "-m", "support.launcher", "follow", attempt, "--json"],
        cwd=ROOT / "tests",
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )


def _read_first_byte_event(process: subprocess.Popen[str], attempt_dir: Path, timeout: float = 45) -> list[str]:
    assert process.stdout is not None
    lines = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        readable, _, _ = select.select([process.stdout], [], [], 0.2)
        if not readable:
            if process.poll() is not None:
                break
            continue
        line = process.stdout.readline()
        if not line:
            break
        lines.append(line)
        item = json.loads(line)
        if item.get("event") in {"upload", "download"} and item.get("bytes_done", 0) > 0:
            assert process.poll() is None, "follow finished before the first byte event was observed"
            assert attempt_is_busy(attempt_dir), "the detached copy ended before follow observed a byte event"
            return lines
        assert "ok" not in item, "follow returned its final envelope before a byte event"
    raise AssertionError(f"follow did not show a live byte event within {timeout} seconds; saw {lines!r}")


def _wait_busy(attempt_dir: Path, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if attempt_is_busy(attempt_dir):
            return
        time.sleep(0.05)
    raise AssertionError("detached child did not acquire the attempt lock")


def _independent_manifest(source: Path) -> dict:
    info = source.lstat()
    content = source.read_bytes()
    return {
        "schema": 1,
        "entries": [
            {
                "path": ".",
                "type": "file",
                "mode": stat.S_IMODE(info.st_mode),
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        ],
    }


@pytest.mark.sshd
@pytest.mark.rclone
def test_mcp_detached_relay_follow_and_cleanup_pending(tmp_path):
    relay = StandInRelay(tmp_path / "relay", "plain")
    with PrivateSSHServer(tmp_path / "sshd") as server:
        env, homes, source, destination, state, relay_root, failure_marker, delete_trace = _setup(
            tmp_path, server, relay
        )
        source_before = _object_snapshot(source)
        manifest = _independent_manifest(source)
        client = _mcp_client(env)
        follow = None
        try:
            initialized = _rpc(client, 1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}})
            assert initialized["result"]["protocolVersion"] == "2025-06-18"
            tools = _rpc(client, 2, "tools/list", {})["result"]["tools"]
            assert "start_transfer" in {tool["name"] for tool in tools}

            started = _mcp_tool(
                client,
                3,
                "start_transfer",
                {
                    "source": str(source),
                    "destination": f"cluster1:{destination}",
                    "request_id": "programs-gate-copy",
                },
            )
            assert started["ok"] is True, started
            attempt = started["result"]["attempt"]
            assert started["result"]["detached"] is True
            assert started["result"]["next"] == f"hopcopy follow {attempt}"
            attempt_dir = state / "attempts" / attempt

            _wait_busy(attempt_dir)
            follow = _start_follow(env, attempt)
            live_lines = _read_first_byte_event(follow, attempt_dir)
            remaining, stderr = follow.communicate(timeout=90)
            follow_text = "".join(live_lines) + remaining
            follow_lines = follow_text.splitlines()
            follow_envelope = json.loads(follow_lines[-1])
            assert follow.returncode == 6, (follow.returncode, follow_text, stderr)
            assert follow_envelope["error"]["code"] == "attempt_open"
            assert follow_envelope["result"]["outcome"] == "published"
            assert follow_envelope["result"]["phase"] == "published"
            assert follow_envelope["result"]["cleanup"] == "pending"
            assert any(json.loads(line).get("event") in {"upload", "download"} for line in follow_lines[:-1])

            assert failure_marker.is_file(), "the payload delete fault did not fire"
            delete_calls = delete_trace.read_text(encoding="utf-8").splitlines()
            assert sum(line.startswith("failed ") and line.endswith("/payload") for line in delete_calls) == 1
            assert any(line.startswith("passed ") and line.endswith("/nonce") for line in delete_calls)
            detached_log = (attempt_dir / "detached.log").read_text(encoding="utf-8")
            assert "outcome: published" in detached_log
            assert f"next: hopcopy cleanup {attempt}" in detached_log

            shown = _mcp_tool(client, 4, "get_transfer", {"attempt": attempt})
            assert shown["ok"] is True, shown
            assert shown["result"]["phase"] == "published"
            assert shown["result"]["next"] == f"hopcopy cleanup {attempt}"
            assert any(action["action"] == "cleanup" for action in shown["result"]["available_actions"])
            record = json.loads((attempt_dir / "record.json").read_text(encoding="utf-8"))
            assert record["cleanup"] == "pending"

            cleaned = _mcp_tool(client, 5, "cleanup_transfer", {"attempt": attempt})
            assert cleaned["ok"] is True, cleaned
            assert cleaned["result"]["cleanup"] == "done"
            assert list(relay.backing.iterdir()) == []
            delete_calls = delete_trace.read_text(encoding="utf-8").splitlines()
            assert sum(line.startswith("passed ") and line.endswith("/payload") for line in delete_calls) == 1
            record = json.loads((attempt_dir / "record.json").read_text(encoding="utf-8"))
            assert record["cleanup"] == "done"
            _assert_completed(env, homes, source, destination, source_before, manifest, attempt, relay_root)
        finally:
            if follow is not None and follow.poll() is None:
                follow.terminate()
                follow.wait(timeout=10)
            if client.stdin is not None:
                client.stdin.close()
            client.wait(timeout=20)
            if client.returncode != 0:
                assert client.stderr is not None
                diagnostics = client.stderr.read()
                assert not diagnostics, f"MCP server wrote diagnostics: {diagnostics}"
