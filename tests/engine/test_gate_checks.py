# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Additional end-to-end checks required by the engine stage gate."""

from __future__ import annotations

import json
import os
import pwd
import shutil
import sys
from pathlib import Path

import pytest
from test_checkpoint_matrix import (
    DIRECTIONS,
    ROUTES,
    _assert_completed,
    _copy_args,
    _object_snapshot,
    _published_manifest,
    _rooted_rclone,
    _setup,
)

from support.launcher import run_tool
from support.relay import StandInRelay
from support.sites import write_site
from support.sshd import PrivateSSHServer
from test_engine_relay import _setup as _setup_relay_checks


@pytest.fixture(scope="session")
def gate_relay(tmp_path_factory):
    if shutil.which("rclone") is None:
        return None
    relay = StandInRelay(tmp_path_factory.mktemp("gate-relay"), "plain")
    relay.config.chmod(0o600)
    return relay


def _setup_ssh_cells(tmp_path, direction, route, relay):
    env, homes, source_site, destination_site, source, destination, transports = _setup(
        tmp_path, direction, route, "directory", "ctl.transfer_done", relay
    )
    server = PrivateSSHServer(tmp_path / "private-sshd")
    server.__enter__()
    rclone = _rooted_rclone(tmp_path, relay) if route == "relay" else None
    for key in ("cluster1", "cluster2"):
        write_site(
            env,
            key,
            user=pwd.getpwuid(os.getuid()).pw_name,
            alias=server.alias,
            python=sys.executable,
            tables={
                "work": {"parents": [str(homes[key] / "work")], "synced_roots": []},
                "route": (
                    {"direct": "never", "direct_max_bytes": 1, "fallback": "evidence"}
                    if route == "relay"
                    else {"direct": "small", "direct_max_bytes": 64 * 1024 * 1024, "fallback": "evidence"}
                ),
                **(
                    {
                        "relay": {
                            "rclone": str(rclone),
                            "config": str(relay.config),
                            "remote": "standin",
                            "root": os.path.relpath(relay.backing, "/"),
                            "require_encrypted_config": False,
                            "args": [],
                            "secrets": {},
                        }
                    }
                    if route == "relay"
                    else {}
                ),
            },
        )
        transports[key] = {"kind": "ssh", "ssh_config": str(server.ssh_config)}
    return server, env, homes, source_site, destination_site, source, destination, transports


@pytest.mark.parametrize(
    ("direction", "route"),
    [
        pytest.param(
            direction,
            route,
            id=f"{direction}-{route}",
            marks=(pytest.mark.sshd, pytest.mark.rclone) if route == "relay" else pytest.mark.sshd,
        )
        for direction in DIRECTIONS
        for route in ROUTES
    ],
)
def test_checkpoint_recovery_over_private_ssh(tmp_path, gate_relay, direction, route):
    if route == "relay" and gate_relay is None:
        pytest.skip("requires rclone")
    server, env, homes, source_site, destination_site, source, destination, transports = _setup_ssh_cells(
        tmp_path, direction, route, gate_relay
    )
    try:
        name = "ctl.transfer_done"
        request_id = f"ssh-{direction}-{route}"
        args = _copy_args(source_site, destination_site, source, destination, request_id, True)
        manifest = _published_manifest(source, True)
        source_before = _object_snapshot(source)
        switch = [f"checkpoint={name}"]
        if route == "relay":
            switch.append("nonce_min_bytes=0")
        stopped = run_tool([*args, "--json"], env=env, transports=transports, test=",".join(switch))
        assert stopped.returncode == 86, (direction, route, stopped.stdout, stopped.stderr)

        attempt_open = run_tool([*args, "--json"], env=env, transports=transports)
        assert attempt_open.returncode == 6, (direction, route, attempt_open.stdout, attempt_open.stderr)
        open_envelope = json.loads(attempt_open.stdout.splitlines()[-1])
        assert open_envelope["error"]["code"] == "attempt_open"
        attempt = open_envelope["result"]["attempt"]

        resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
        assert resumed.returncode == 0, (direction, route, resumed.stdout, resumed.stderr)
        repeated = run_tool([*args, "--json"], env=env, transports=transports)
        assert repeated.returncode == 0, (direction, route, repeated.stdout, repeated.stderr)
        assert json.loads(repeated.stdout.splitlines()[-1])["result"]["attempt"] == attempt
        _assert_completed(
            env,
            homes,
            source,
            destination,
            source_before,
            manifest,
            attempt,
            gate_relay.backing if route == "relay" else None,
        )
    finally:
        server.close()


@pytest.mark.rclone
def test_site_check_roundtrip_and_with_pass_against_standin(tmp_path):
    env, _source, _homes, standin, transports = _setup_relay_checks(tmp_path)
    single = run_tool(["site", "check", "cluster1", "--roundtrip", "--json"], env=env, transports=transports)
    assert single.returncode == 0, single.stderr + single.stdout
    assert json.loads(single.stdout.splitlines()[-1])["result"]["checks"][-1]["ok"]
    assert list(standin.backing.iterdir()) == []

    pair = run_tool(
        ["site", "check", "cluster1", "--roundtrip", "--with", "cluster2", "--json"],
        env=env,
        transports=transports,
    )
    assert pair.returncode == 0, pair.stderr + pair.stdout
    assert json.loads(pair.stdout.splitlines()[-1])["result"]["checks"][-1]["ok"]
    assert list(standin.backing.iterdir()) == []


def test_missing_relay_and_missing_rclone_still_allow_large_direct_copy(tmp_path):
    env, homes, source_site, destination_site, source, destination, transports = _setup(
        tmp_path, "push", "direct", "file", "ordinary", None
    )
    user = pwd.getpwuid(os.getuid()).pw_name
    for key in ("workstation", "cluster1", "cluster2"):
        home = homes[key]
        write_site(
            env,
            key,
            user=user,
            alias="local" if key == "workstation" else None,
            tables={
                "work": {"parents": [str(home / "work")], "synced_roots": []},
                "route": {"direct": "allowed", "direct_max_bytes": 1, "fallback": "never"},
            },
        )
    for site_file in (Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "sites").glob("*.toml"):
        assert "[relay]" not in site_file.read_text(encoding="utf-8")
    source.write_bytes(b"payload" * 300_000)
    hidden_path = tmp_path / "empty-path"
    hidden_path.mkdir()
    seen = set()
    for directory in os.environ.get("PATH", "").split(os.pathsep):
        source_directory = Path(directory)
        if not source_directory.is_dir():
            continue
        for executable in source_directory.iterdir():
            if executable.name == "rclone" or executable.name in seen:
                continue
            try:
                usable = executable.is_file() and os.access(executable, os.X_OK)
            except OSError:  # macOS keeps some system executables unreadable even to stat
                continue
            if usable:
                (hidden_path / executable.name).symlink_to(executable)
                seen.add(executable.name)
    env["PATH"] = str(hidden_path)
    env["TEST_HIDE_TOOLS"] = "rclone"
    assert shutil.which("rclone", path=env["PATH"]) is None

    copied = run_tool(
        ["copy", str(source), f"{destination_site}:{destination}", "--json"], env=env, transports=transports
    )
    assert copied.returncode == 0, copied.stderr + copied.stdout
    result = json.loads(copied.stdout.splitlines()[-1])["result"]
    assert result["route"] == "direct"
    assert result["outcome"] == "published"
    assert destination.read_bytes() == source.read_bytes()
