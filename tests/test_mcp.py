# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import pwd
import shutil
import subprocess
import sys
import time
from io import StringIO
from pathlib import Path

import pytest

from hopcopy import plan
from hopcopy.contract import MCP_TOOLS
from hopcopy.follow import attempt_is_busy
from hopcopy.mcp import _validate_input, serve_stream
from support.launcher import ROOT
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
        real_ssh = shutil.which("ssh")
        assert real_ssh is not None
        wrapper = wrapper_dir / "ssh"
        wrapper.write_text(
            '#!/bin/sh\nwhile [ ! -e "$HOPCOPY_TEST_SSH_RELEASE" ]; do sleep 0.05; done\n'
            f'exec "{real_ssh}" -F "$HOPCOPY_TEST_SSH_CONFIG" "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        env["PATH"] = os.pathsep.join((str(wrapper_dir), env["PATH"]))
        env["HOPCOPY_TEST_SSH_RELEASE"] = str(tmp_path / "release-ssh")
        env["HOPCOPY_TEST_SSH_CONFIG"] = str(ssh_dir / "config")
    source = local_home / "payload.bin"
    source.write_bytes(b"mcp payload")
    state = Path(env["XDG_STATE_HOME"]) / "hopcopy"
    transports = {
        "cluster1": {"kind": "local-process", "python": sys.executable, "home": str(remote_home), "cwd": "/"},
        "workstation": {"kind": "local-process", "python": sys.executable, "home": str(local_home), "cwd": "/"},
    }
    transports_path = tmp_path / "transports.json"
    transports_path.write_text(json.dumps(transports), encoding="utf-8")
    env["HOPCOPY_TEST_TRANSPORTS"] = str(transports_path)
    env["PYTHONPATH"] = os.pathsep.join((str(ROOT / "src"), str(ROOT / "tests")))
    return env, source, incoming, state


def _run_mcp(env, messages, *, timeout=30):
    return subprocess.run(
        [sys.executable, "-m", "support.launcher", "mcp"],
        cwd=ROOT / "tests",
        env=env,
        input="".join(json.dumps(message) + "\n" for message in messages),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _example(schema):
    example = {}
    for name in schema.get("required", []):
        prop = schema["properties"][name]
        kind = prop["type"]
        example[name] = {"string": "example", "boolean": False, "array": []}.get(kind)
        if "enum" in prop:
            example[name] = prop["enum"][0]
    return example


def _response(client, method, params, request_id):
    client.stdin.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}) + "\n")
    client.stdin.flush()
    line = client.stdout.readline()
    assert line, client.stderr.read()
    response = json.loads(line)
    assert response["id"] == request_id
    return response


def test_protocol_errors_notifications_and_pre_initialize_requests(tmp_path):
    env, _source, _incoming, _state = _setup(tmp_path)
    client = subprocess.run(
        [sys.executable, "-m", "support.launcher", "mcp"],
        cwd=ROOT / "tests",
        env=env,
        input=(
            '{"jsonrpc":"2.0","id":1,"method":"tools/list"}\n'
            "not-json\n"
            '["batch"]\n'
            '{"jsonrpc":"2.0","id":2,"method":"missing"}\n'
            '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"missing","arguments":{}}}\n'
            '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"get_transfer","arguments":{"attempt":5}}}\n'
            '{"jsonrpc":"2.0","method":"unknown/notification"}\n'
            '{"jsonrpc":"2.0","id":5,"method":"ping"}\n'
        ),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert client.returncode == 0
    responses = [json.loads(line) for line in client.stdout.splitlines()]
    assert len(responses) == 7
    assert responses[0]["result"]["tools"]
    assert [item["error"]["code"] for item in responses[1:6]] == [-32700, -32600, -32601, -32602, -32602]
    assert responses[6] == {"jsonrpc": "2.0", "id": 5, "result": {}}
    assert all(set(line) >= {"jsonrpc"} for line in responses)


def test_notification_does_not_run_tool_command(monkeypatch):
    from hopcopy import cli

    calls = []
    monkeypatch.setattr(cli, "main", calls.append)
    output = StringIO()
    notification = '{"jsonrpc":"2.0","method":"tools/call","params":{"name":"list_transfers"}}\n'

    assert serve_stream(StringIO(notification), output) == 0
    assert output.getvalue() == ""
    assert calls == []


def test_initialize_versions_and_tool_schemas_validate_examples(tmp_path):
    env, _source, _incoming, _state = _setup(tmp_path)
    client = subprocess.run(
        [sys.executable, "-m", "support.launcher", "mcp"],
        cwd=ROOT / "tests",
        env=env,
        input=(
            '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05"}}\n'
            '{"jsonrpc":"2.0","id":2,"method":"initialize","params":{"protocolVersion":"unsupported"}}\n'
            '{"jsonrpc":"2.0","id":3,"method":"tools/list"}\n'
        ),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert client.returncode == 0
    initialized, fallback, tools_response = [json.loads(line) for line in client.stdout.splitlines()]
    assert initialized["result"]["protocolVersion"] == "2024-11-05"
    assert fallback["result"]["protocolVersion"] == "2025-06-18"
    assert initialized["result"]["capabilities"] == {"tools": {"listChanged": False}}
    assert initialized["result"]["serverInfo"]["name"] == "hopcopy"
    listed = tools_response["result"]["tools"]
    assert [tool["name"] for tool in listed] == list(MCP_TOOLS)
    for tool in listed:
        _validate_input(_example(tool["inputSchema"]), tool["inputSchema"], "example")


def test_request_id_is_only_a_start_tool_input():
    schemas = {name: tool["inputSchema"] for name, tool in MCP_TOOLS.items()}
    arguments = {"source": "source", "destination": "cluster1:destination", "request_id": "my-request"}
    with pytest.raises(ValueError, match="unknown property 'request_id'"):
        _validate_input(arguments, schemas["plan_transfer"], "arguments")
    _validate_input(arguments, schemas["start_transfer"], "arguments")
    del arguments["request_id"]
    with pytest.raises(ValueError, match="missing required property 'request_id'"):
        _validate_input(arguments, schemas["start_transfer"], "arguments")


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("start_transfer", {"source": "payload.bin", "destination": "cluster1:copy.bin", "request_id": "-Nabc"}),
        ("plan_transfer", {"source": "-payload.bin", "destination": "cluster1:copy.bin"}),
        ("cleanup_transfer", {"attempt": "20261207T120000Z-0123abcd", "abandon": True, "reason": "-cancelled"}),
    ],
)
def test_tool_passes_leading_dash_strings_to_the_command(monkeypatch, name, arguments):
    from hopcopy import cli

    def capture(parsed):
        return {key: getattr(parsed, key) for key in arguments}

    monkeypatch.setattr(cli, "_copy", capture)
    monkeypatch.setattr(cli, "_cleanup", capture)
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    output = StringIO()
    assert serve_stream(StringIO(json.dumps(request) + "\n"), output) == 0

    content = json.loads(output.getvalue())["result"]["structuredContent"]
    assert content["ok"] is True, content
    assert content["result"] == arguments


@pytest.mark.parametrize("name", ["plan_transfer", "start_transfer"])
def test_explicit_empty_selection_skips_sessions_and_attempts(tmp_path, monkeypatch, name):
    env, source, incoming, state = _setup(tmp_path)
    for key in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(key, env[key])
    sessions = []

    def open_session(site, config):
        sessions.append(site.key)
        raise AssertionError("an empty selection must not open a session")

    monkeypatch.setattr(plan, "open_endpoint_session", open_session)
    arguments = {"source": str(source), "destination": f"cluster1:{incoming / 'copy'}", "only": []}
    if name == "start_transfer":
        arguments["request_id"] = "empty-selection"
    request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}
    output = StringIO()
    assert serve_stream(StringIO(json.dumps(request) + "\n"), output) == 0

    assert sessions == []
    content = json.loads(output.getvalue())["result"]["structuredContent"]
    assert content["ok"] is True
    assert content["result"]["outcome"] == "nothing_selected"
    assert content["result"]["attempt"] is None
    assert not (state / "attempts").exists()


def test_tools_return_command_envelopes_and_capture_progress_lines(tmp_path, monkeypatch):
    from hopcopy import cli

    def fake_main(_argv):
        print('{"schema":1,"event":"phase"}')
        print('{"schema":1,"ok":true,"result":{"items":[],"cursor":null,"unreadable":[]},"error":null}')
        return 0

    monkeypatch.setattr(cli, "main", fake_main)
    output = StringIO()
    request = '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"list_transfers","arguments":{}}}\n'
    assert serve_stream(StringIO(request), output) == 0
    lines = output.getvalue().splitlines()
    assert len(lines) == 1
    response = json.loads(lines[0])
    result = response["result"]
    assert result["structuredContent"]["ok"] is True
    assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
    assert result["isError"] is False


def test_plan_failure_and_unknown_attempt_are_tool_results(tmp_path):
    env, source, incoming, _state = _setup(tmp_path)
    planned = _run_mcp(
        env,
        [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "plan_transfer",
                    "arguments": {"source": str(source), "destination": f"cluster1:{incoming / 'planned.bin'}"},
                },
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "get_transfer", "arguments": {"attempt": "missing"}},
            },
        ],
    )
    assert planned.returncode == 0, planned.stderr
    plan_response, missing_response = [json.loads(line) for line in planned.stdout.splitlines()]
    assert plan_response.get("error") is None
    assert plan_response["result"]["structuredContent"]["result"]["plan"]
    assert missing_response.get("error") is None
    assert missing_response["result"]["isError"] is True
    assert missing_response["result"]["structuredContent"]["error"]["code"] == "attempt_not_found"


@pytest.mark.sshd
def test_scripted_client_starts_gets_resumes_busy_and_cleans_transfer(tmp_path):
    with PrivateSSHServer(tmp_path / "sshd") as server:
        env, source, incoming, state = _setup(tmp_path, server)
        client = subprocess.Popen(
            [sys.executable, "-m", "support.launcher", "mcp"],
            cwd=ROOT / "tests",
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        try:
            initialized = _response(client, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}}, 1)
            assert initialized["result"]["protocolVersion"] == "2025-06-18"
            listing = _response(client, "tools/list", {}, 2)
            assert len(listing["result"]["tools"]) == 6
            attempt = None
            started = _response(
                client,
                "tools/call",
                {
                    "name": "start_transfer",
                    "arguments": {
                        "source": str(source),
                        "destination": f"cluster1:{incoming / 'mcp.bin'}",
                        "request_id": "mcp-e2e-transfer",
                    },
                },
                3,
            )
            assert started.get("error") is None
            start_content = started["result"]["structuredContent"]
            assert start_content["ok"] is True
            attempt = start_content["result"]["attempt"]
            directory = state / "attempts" / attempt
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not attempt_is_busy(directory):
                time.sleep(0.05)
            assert attempt_is_busy(directory)

            busy_resume = _response(
                client,
                "tools/call",
                {"name": "resume_transfer", "arguments": {"attempt": attempt}},
                4,
            )
            busy_envelope = busy_resume["result"]["structuredContent"]
            assert busy_resume["result"]["isError"] is True
            assert busy_envelope["error"]["code"] == "busy"

            Path(env["HOPCOPY_TEST_SSH_RELEASE"]).touch()
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                shown = _response(
                    client,
                    "tools/call",
                    {"name": "get_transfer", "arguments": {"attempt": attempt}},
                    5,
                )
                show_envelope = shown["result"]["structuredContent"]
                if show_envelope["ok"] and show_envelope["result"]["status"] == "closed":
                    break
                time.sleep(0.1)
            else:
                raise AssertionError("detached transfer did not settle")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and attempt_is_busy(directory):
                time.sleep(0.05)
            assert not attempt_is_busy(directory)

            cleaned = _response(
                client,
                "tools/call",
                {"name": "cleanup_transfer", "arguments": {"attempt": attempt}},
                6,
            )
            assert cleaned["result"]["structuredContent"]["ok"] is True
            assert (incoming / "mcp.bin").read_bytes() == b"mcp payload"
        finally:
            if client.stdin:
                client.stdin.close()
            client.wait(timeout=20)
            if client.returncode != 0:
                assert client.stderr is not None
                assert not client.stderr.read(), "MCP client wrote diagnostics: " + client.stderr.read()
