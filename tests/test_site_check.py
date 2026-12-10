# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import pwd
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import hopcopy.endpoint as endpoint_package
from hopcopy import sitecmd
from hopcopy.cli import main
from hopcopy.common.session import Session, endpoint_modules
from hopcopy.common.transport import LocalProcessTransport
from support.launcher import run_tool
from support.py38 import find_python38
from support.sites import write_config, write_site
from support.sshd import PrivateSSHServer


def _local_transport(tmp_path):
    site_home = tmp_path / "endpoint-home"
    site_home.mkdir(exist_ok=True)
    return {
        "cluster1": {
            "kind": "local-process",
            "python": sys.executable,
            "home": str(site_home),
            "cwd": str(tmp_path),
        }
    }


def _check_result(process):
    assert process.stderr == ""
    assert process.stdout.endswith("\n")
    return json.loads(process.stdout)


def _write_work_site(env, *, parents, synced_roots=None, user=None, alias=None, python=None):
    return write_site(
        env,
        "cluster1",
        user=user,
        alias=alias,
        python=python,
        tables={"work": {"parents": parents, "synced_roots": synced_roots or []}},
    )


def test_site_check_local_process_checks_existing_and_creatable_parents(tmp_path, tool_env):
    existing = tmp_path / "existing-parent"
    existing.mkdir()
    transports = _local_transport(tmp_path)
    creatable = Path(transports["cluster1"]["home"]) / "creatable-parent"
    assert not creatable.exists()
    _write_work_site(tool_env, parents=[str(existing), f"$HOME/{creatable.name}"])

    process = run_tool(
        ["site", "check", "cluster1", "--json"],
        env=tool_env,
        transports=transports,
    )

    assert process.returncode == 0, process.stderr
    envelope = _check_result(process)
    assert envelope["ok"] is True
    result = envelope["result"]
    assert result["site"] == "cluster1"
    assert result["observed_at"]
    assert [item["name"] for item in result["checks"]] == [
        "site_file",
        "session",
        "identity",
        "interpreter",
        "work.parents[0]",
        "work.parents[1]",
    ]
    assert all(item["ok"] for item in result["checks"])
    assert result["checks"][1]["detail"] == "SSH alias 'cluster1' (default)"
    assert str(creatable) == result["checks"][-1]["detail"].split(" (device=", 1)[0]
    assert not creatable.exists()


def test_site_check_missing_site_is_usage_error(tool_env):
    process = run_tool(["site", "check", "missing", "--json"], env=tool_env)

    assert process.returncode == 2
    envelope = _check_result(process)
    assert envelope["error"]["code"] == "site_unknown"
    assert envelope["result"] is None


def test_site_check_text_output_has_one_line_per_check(tmp_path, tool_env):
    parent = tmp_path / "parent"
    parent.mkdir()
    _write_work_site(tool_env, parents=[str(parent)])
    write_config(tool_env, aliases={"cluster1": "local"})

    process = run_tool(["site", "check", "cluster1"], env=tool_env)

    assert process.returncode == 0, process.stderr
    lines = process.stdout.splitlines()
    assert lines[0].startswith("ok   site_file: ")
    assert lines[1] == "ok   session: in process"
    assert lines[2].startswith("ok   identity: ")
    assert lines[3].startswith("ok   interpreter: Python ")
    assert lines[4].startswith("ok   work.parents[0]: ")
    assert len(lines) == 5


def test_site_check_text_output_shows_failed_parent_and_fix(tmp_path, tool_env):
    synced = tmp_path / "synced"
    parent = synced / "work"
    parent.mkdir(parents=True)
    _write_work_site(tool_env, parents=[str(tmp_path), str(parent)], synced_roots=[str(synced)])
    write_config(tool_env, aliases={"cluster1": "local"})

    process = run_tool(["site", "check", "cluster1"], env=tool_env)

    assert process.returncode == 1
    lines = process.stdout.splitlines()
    assert len(lines) == 7
    assert lines[-2].startswith(f"FAIL work.parents[1]: {parent} ")
    assert lines[-1] == f"  fix: move it outside {synced}"
    assert process.stderr == "hopcopy: 1 of 6 checks failed\n"


def test_site_check_identity_mismatch_keeps_partial_checks(tmp_path, tool_env):
    parent = tmp_path / "parent"
    parent.mkdir()
    _write_work_site(tool_env, parents=[str(parent)], user="wrong-user")

    process = run_tool(
        ["site", "check", "cluster1", "--json"],
        env=tool_env,
        transports=_local_transport(tmp_path),
    )

    assert process.returncode == 3
    envelope = _check_result(process)
    assert envelope["error"]["code"] == "identity_mismatch"
    assert envelope["result"]["site"] == "cluster1"
    checks = envelope["result"]["checks"]
    assert [item["name"] for item in checks] == ["site_file", "session", "identity"]
    assert [item["ok"] for item in checks] == [True, True, False]
    assert "wrong-user" in checks[-1]["detail"]


def test_site_check_nonexistent_root_fails_parent(tmp_path, tool_env):
    _write_work_site(tool_env, parents=["/nonexistent-root/work"])

    process = run_tool(
        ["site", "check", "cluster1", "--json"],
        env=tool_env,
        transports=_local_transport(tmp_path),
    )

    assert process.returncode == 1
    envelope = _check_result(process)
    assert envelope["error"]["code"] == "check_failed"
    result = envelope["result"]
    parent = result["checks"][-1]
    assert parent["name"] == "work.parents[0]"
    assert parent["ok"] is False
    assert "/nonexistent-root/work" in parent["detail"]
    assert "create /nonexistent-root/work on cluster1" in parent["fix"]


def test_site_check_parent_inside_synced_root_fails(tmp_path, tool_env):
    root = tmp_path / "synced"
    root.mkdir()
    alias = tmp_path / "synced-alias"
    alias.symlink_to(root, target_is_directory=True)
    parent = alias / "work"
    parent.mkdir(parents=True)
    _write_work_site(tool_env, parents=[str(parent)], synced_roots=[str(root)])

    process = run_tool(
        ["site", "check", "cluster1", "--json"],
        env=tool_env,
        transports=_local_transport(tmp_path),
    )

    assert process.returncode == 1
    envelope = _check_result(process)
    parent_check = envelope["result"]["checks"][-1]
    assert parent_check["name"] == "work.parents[0]"
    assert parent_check["ok"] is False
    assert parent_check["detail"].endswith(f"synced_root={str(root)!r})")
    assert parent_check["fix"] == f"move it outside {root}"


def test_site_check_without_work_parents_fails(tmp_path, tool_env):
    write_site(tool_env, "cluster1")

    process = run_tool(
        ["site", "check", "cluster1", "--json"],
        env=tool_env,
        transports=_local_transport(tmp_path),
    )

    assert process.returncode == 1
    envelope = _check_result(process)
    parent_check = envelope["result"]["checks"][-1]
    assert parent_check["name"] == "work.parents"
    assert parent_check["ok"] is False
    assert parent_check["fix"] == f"add [work] parents to {tool_env['XDG_CONFIG_HOME']}/hopcopy/sites/cluster1.toml"


def test_site_check_reports_unsupported_variable(tmp_path, tool_env):
    _write_work_site(tool_env, parents=["$OTHER/x"])

    process = run_tool(
        ["site", "check", "cluster1", "--json"],
        env=tool_env,
        transports=_local_transport(tmp_path),
    )

    assert process.returncode == 1
    envelope = _check_result(process)
    parent_check = envelope["result"]["checks"][-1]
    assert parent_check["name"] == "work.parents[0]"
    assert parent_check["ok"] is False
    assert "unsupported variable" in parent_check["detail"]


def test_site_check_in_process_transport_and_direct_main(tool_env, monkeypatch, capsys):
    parent = Path(tool_env["HOME"]) / "parent"
    parent.mkdir()
    _write_work_site(tool_env, parents=["~/parent"])
    write_config(tool_env, aliases={"cluster1": "local"})

    process = run_tool(
        ["site", "check", "cluster1", "--json"],
        env=tool_env,
        transports={"cluster1": {"kind": "in-process"}},
    )

    assert process.returncode == 0, process.stderr
    envelope = _check_result(process)
    assert envelope["ok"] is True
    assert envelope["result"]["checks"][-1]["detail"].split(" (device=", 1)[0] == str(parent)
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(name, tool_env[name])
    assert main(["site", "check", "cluster1", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_site_check_fails_parent_without_a_file_publication_method(tool_env, monkeypatch, capsys):
    parent = Path(tool_env["HOME"]) / "parent"
    parent.mkdir()
    _write_work_site(tool_env, parents=[str(parent)], alias="local")

    def request(op, _args):
        assert op == "site_facts"
        return {
            "python": "3.8.0",
            "parents": [{"path": str(parent), "writable": True, "directory_method": "reserve"}],
        }

    session = SimpleNamespace(
        hello={"user": pwd.getpwuid(os.getuid()).pw_name, "host": "local"}, request=request, close=lambda: None
    )
    monkeypatch.setattr(sitecmd, "open_endpoint_session", lambda _site, _config: session)

    assert main(["site", "check", "cluster1", "--json"]) == 1

    envelope = json.loads(capsys.readouterr().out)
    assert envelope["error"]["code"] == "check_failed"
    check = envelope["result"]["checks"][-1]
    assert (check["name"], check["ok"]) == ("work.parents[0]", False)
    assert "file publication=unavailable" in check["detail"]
    assert "directory publication=reserve" in check["detail"]
    assert check["fix"]


@pytest.mark.sshd
def test_site_check_over_private_ssh_server(tmp_path, tool_env):
    parent = tmp_path / "parent"
    parent.mkdir()
    with PrivateSSHServer(tmp_path / "sshd") as server:
        _write_work_site(
            tool_env,
            parents=[str(parent)],
            alias=server.alias,
            python=sys.executable,
        )
        process = run_tool(
            ["site", "check", "cluster1", "--json"],
            env=tool_env,
            transports={"cluster1": {"kind": "ssh", "ssh_config": str(server.ssh_config)}},
        )

    assert process.returncode == 0, process.stderr
    assert _check_result(process)["ok"] is True


@pytest.mark.parametrize("absolute_home", [True, False], ids=["absolute", "relative"])
def test_site_facts_python38_resolves_endpoint_home(tmp_path, absolute_home):
    python38 = find_python38()
    account = pwd.getpwuid(os.getuid())
    home = tmp_path / "environment-home"
    home.mkdir()
    expected_home = home if absolute_home else Path(account.pw_dir)
    modules = endpoint_modules(endpoint_package)
    session = Session.open(
        LocalProcessTransport(python38, home=home if absolute_home else home.name, cwd=tmp_path, env={"USER": "wrong"}),
        user=account.pw_name,
        hostnames=["*"],
        package=endpoint_package.__name__,
        modules=modules,
        ops=["ops"],
    )
    try:
        facts = session.request(
            "site_facts",
            {"parents": ["$HOME/work", "${HOME}/work", "~/work", "$HOME/$USER"], "synced_roots": []},
        )
    finally:
        session.close()

    assert facts["home"] == str(expected_home)
    assert facts["user"] == account.pw_name
    assert [parent["path"] for parent in facts["parents"]] == [str(expected_home / "work")] * 3 + [
        str(expected_home / account.pw_name)
    ]
