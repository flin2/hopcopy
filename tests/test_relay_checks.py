# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import pty
import pwd
import select
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

from hopcopy.cli import main
from hopcopy.common.transport import SSHTransport
from support.launcher import ROOT
from support.relay import StandInRelay
from support.sites import stand_in_home, tool_env, write_config, write_site
from test_engine_relay import _setup


def _result(process):
    return json.loads(process.stdout.splitlines()[-1])


@pytest.mark.rclone
def test_doctor_offline_and_roundtrip_logic(tmp_path):
    env, _source, homes, standin, transports = _setup(tmp_path)
    check = __import__("support.launcher", fromlist=["run_tool"]).run_tool

    passed = check(["site", "check", "cluster1", "--roundtrip", "--json"], env=env, transports=transports)
    assert passed.returncode == 0, passed.stderr + passed.stdout
    result = _result(passed)["result"]
    assert [item["name"] for item in result["checks"]][-5:] == [
        "relay.rclone",
        "relay.config",
        "relay.credential",
        "relay.remote",
        "roundtrip",
    ]
    assert result["checks"][-1]["ok"] is True
    assert list(standin.backing.iterdir()) == []
    own_work = Path(homes["cluster1"]) / "work"
    assert [path.name for path in own_work.iterdir()] == []
    assert [path.name for path in (Path(env["HOME"]) / "work").iterdir()] == []
    journal = Path(env["XDG_STATE_HOME"]) / "hopcopy" / "journal.jsonl"
    checked = json.loads(journal.read_text(encoding="utf-8").splitlines()[-1])
    assert checked["outcome"] == "checked" and checked["exit"] == 0 and checked["error"] is None
    assert checked["attempt"] is None and checked["request_id"] is None and checked["route"] == "relay"

    (Path(homes["cluster1"]) / "incoming" / "input.txt").write_text("same relay\n", encoding="utf-8")
    paired = check(
        ["site", "check", "cluster1", "--roundtrip", "--with", "cluster2", "--json"],
        env=env,
        transports=transports,
    )
    assert paired.returncode == 0, paired.stderr
    pair_path = Path(env["XDG_STATE_HOME"]) / "hopcopy" / "relay_pairs.json"
    pair = json.loads(pair_path.read_text(encoding="utf-8"))["pairs"]["cluster1|cluster2"]
    assert pair["attempt"] is None
    assert list(standin.backing.iterdir()) == []

    copied = check(
        [
            "copy",
            "cluster1:" + str(Path(homes["cluster1"]) / "incoming" / "input.txt"),
            "cluster2:" + str(Path(homes["cluster2"]) / "incoming" / "copied.txt"),
            "--json",
        ],
        env=env,
        transports=transports,
    )
    assert copied.returncode == 0, copied.stderr
    assert pair_path.exists()
    assert json.loads(pair_path.read_text(encoding="utf-8"))["pairs"]["cluster1|cluster2"]["attempt"] is None


@pytest.mark.rclone
def test_roundtrip_fails_for_different_crypt_secrets_and_cleans_objects(tmp_path):
    from support.launcher import run_tool

    env = tool_env(tmp_path)
    user = pwd.getpwuid(os.getuid()).pw_name
    homes = {key: stand_in_home(tmp_path, key + "-home") for key in ("cluster1", "cluster2")}
    for home in homes.values():
        (home / "work").mkdir()
        (home / "incoming").mkdir()
    standin = StandInRelay(tmp_path / "crypt", "crypt")
    standin.config.chmod(0o600)
    bad_password = tmp_path / "wrong-password"
    bad_password.write_text("#!/bin/sh\nprintf '%s\\n' 'different password'\n", encoding="utf-8")
    bad_password.chmod(0o700)
    secrets = {
        "crypt_password": {"command": [str(standin.crypt_password_command)], "obscure": True},
        "crypt_password2": {"command": [str(standin.crypt_password2_command)], "obscure": True},
    }
    for key, home in homes.items():
        own_secrets = dict(secrets)
        if key == "cluster2":
            own_secrets["crypt_password"] = {"command": [str(bad_password)], "obscure": True}
        write_site(
            env,
            key,
            user=user,
            tables={
                "work": {"parents": [str(home / "work")], "synced_roots": []},
                "relay": {
                    "rclone": standin.binary,
                    "config": str(standin.config),
                    "remote": "standin-crypt",
                    "root": os.path.relpath(standin.crypt_backing, "/"),
                    "require_encrypted_config": False,
                    "args": [],
                    "secrets": own_secrets,
                },
            },
        )
    transports = {
        key: {"kind": "local-process", "python": sys.executable, "home": str(home), "cwd": "/"}
        for key, home in homes.items()
    }
    process = run_tool(
        ["site", "check", "cluster1", "--roundtrip", "--with", "cluster2", "--json"],
        env=env,
        transports=transports,
    )
    assert process.returncode == 1
    result = _result(process)["result"]
    roundtrip = result["checks"][-1]
    assert roundtrip["name"] == "roundtrip"
    assert not roundtrip["ok"]
    assert "cluster1 to cluster2" in roundtrip["detail"]
    assert "relay_unavailable" in roundtrip["detail"] or "verification_mismatch" in roundtrip["detail"]
    journal = Path(env["XDG_STATE_HOME"]) / "hopcopy" / "journal.jsonl"
    entry = json.loads(journal.read_text(encoding="utf-8").splitlines()[-1])
    assert entry["outcome"] == "checked"
    assert entry["attempt"] is None and entry["request_id"] is None and entry["exit"] == 1
    assert entry["error"] is not None
    assert not (Path(env["XDG_STATE_HOME"]) / "hopcopy" / "relay_pairs.json").exists()
    assert list(standin.crypt_backing.iterdir()) == []


@pytest.mark.rclone
def test_rclone_passthrough_refuses_config_before_running(tmp_path):
    from support.launcher import run_tool

    env, _source, _homes, _standin, transports = _setup(tmp_path)
    process = run_tool(["--json", "rclone", "cluster1", "--", "config", "show"], env=env, transports=transports)
    assert process.returncode == 2
    assert _result(process)["error"]["code"] == "config_invalid"
    allowed = run_tool(["rclone", "cluster1", "--", "listremotes"], env=env, transports=transports)
    assert allowed.returncode == 0, allowed.stderr
    assert allowed.stdout == "standin:\n"


@pytest.mark.rclone
def test_site_check_reports_ordered_credential_failure(tmp_path):
    from support.launcher import run_tool

    env, _source, _homes, _standin, transports = _setup(tmp_path, bad_credential=True)
    process = run_tool(["site", "check", "cluster1", "--json"], env=env, transports=transports)
    assert process.returncode == 1
    result = _result(process)
    checks = result["result"]["checks"]
    relay_checks = [item for item in checks if item["name"].startswith("relay.")]
    assert [item["name"] for item in relay_checks] == [
        "relay.rclone",
        "relay.config",
        "relay.credential",
        "relay.remote",
    ]
    assert [item["ok"] for item in relay_checks] == [True, True, False, False]
    assert relay_checks[-1]["detail"] == "not run"


def test_site_check_keeps_its_session_error_class(tmp_path):
    from support.launcher import run_tool

    env, _source, _homes, _standin, transports = _setup(tmp_path)
    broken_transports = dict(transports)
    broken_transports["cluster1"] = {"kind": "local-process", "python": "/missing/hopcopy-python"}
    process = run_tool(
        ["--json", "site", "check", "cluster1"],
        env=env,
        transports=broken_transports,
    )
    assert process.returncode == 4
    assert _result(process)["error"]["code"] == "interpreter_missing"


def _run_in_pty(args, env, transports):
    transport_file = Path(env["HOME"]) / "unlock-transports.json"
    transport_file.write_text(json.dumps(transports), encoding="utf-8")
    environment = dict(env)
    environment["HOPCOPY_TEST_TRANSPORTS"] = str(transport_file)
    environment["PYTHONPATH"] = os.pathsep.join((str(ROOT / "src"), str(ROOT / "tests")))
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [sys.executable, "-m", "support.launcher", *args],
        cwd=ROOT / "tests",
        env=environment,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        close_fds=True,
    )
    os.close(slave)
    output = bytearray()
    while process.poll() is None:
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
    # Linux raises EIO at the end of a pseudo-terminal's output; macOS returns b"".
    try:
        while True:
            block = os.read(master, 65536)
            if not block:
                break
            output.extend(block)
    except OSError:
        pass
    os.close(master)
    process.wait(timeout=15)
    return process.returncode, output.decode("utf-8", "replace")


@pytest.mark.rclone
def test_site_unlock_runs_once_with_terminal_for_local_and_local_process(tmp_path):
    from support.launcher import run_tool

    env = tool_env(tmp_path)
    user = pwd.getpwuid(os.getuid()).pw_name
    standin = StandInRelay(tmp_path / "relay", "plain")
    standin.config.chmod(0o600)
    unlock_code = (
        "import pathlib,sys; p=pathlib.Path(sys.argv[1]); p.open('a').write('tty='+str(sys.stdin.isatty())+'\\n')"
    )
    relay = {
        "rclone": standin.binary,
        "config": str(standin.config),
        "remote": "standin",
        "root": os.path.relpath(standin.backing, "/"),
        "require_encrypted_config": False,
        "args": [],
        "unlock_command": [
            sys.executable,
            "-c",
            unlock_code,
            str(tmp_path / "unlock.log"),
        ],
    }
    local_home = Path(env["HOME"])
    local_site_tables = {"work": {"parents": [str(local_home)], "synced_roots": []}, "relay": relay}
    write_site(env, "workstation", user=user, alias="local", tables=local_site_tables)
    remote_home = stand_in_home(tmp_path, "remote-home")
    remote_tables = {"work": {"parents": [str(remote_home)], "synced_roots": []}, "relay": relay}
    write_site(env, "cluster1", user=user, tables=remote_tables)
    write_config(env, aliases={"workstation": "local"})
    transports = {"cluster1": {"kind": "local-process", "python": sys.executable, "home": str(remote_home), "cwd": "/"}}
    for target, mapped in (("workstation", None), ("cluster1", transports)):
        code, _output = _run_in_pty(["site", "unlock", target], env, mapped or {})
        assert code == 0
    assert (tmp_path / "unlock.log").read_text(encoding="utf-8").splitlines() == ["tty=True", "tty=True"]

    refused = run_tool(["site", "unlock", "workstation"], env=env)
    assert refused.returncode == 2
    assert "requires a terminal" in refused.stderr


def test_site_unlock_missing_command_names_key(tmp_path, monkeypatch, capsys):
    env = tool_env(tmp_path)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    write_site(env, "cluster1", user=pwd.getpwuid(os.getuid()).pw_name)

    class Tty:
        def isatty(self):
            return True

    monkeypatch.setattr(sys, "stdin", Tty())
    assert main(["site", "unlock", "cluster1"]) == 2
    assert "unlock_command" in capsys.readouterr().err


def test_ssh_interactive_transport_uses_pty_profile_and_quotes_arguments(monkeypatch):
    seen = {}

    def fake_run(argv, *, env, check):
        seen["argv"] = argv
        return subprocess.CompletedProcess(argv, 17)

    monkeypatch.setattr("hopcopy.common.transport.subprocess.run", fake_run)
    transport = SSHTransport(
        "cluster1",
        fresh_login=True,
        login_shell=True,
        python="python3",
        ssh_config="/path/with spaces/ssh config",
        extra_options=("-p", "2222"),
    )
    assert transport.run_interactive(["printf", "%s", "a; b"]) == 17
    argv = seen["argv"]
    assert argv[1] == "-t"
    assert argv[argv.index("-F") + 1] == "/path/with spaces/ssh config"
    remote = shlex.split(argv[-1])
    assert remote[:3] == ["bash", "-l", "-c"]
    assert remote[3] == "exec printf %s 'a; b'"
