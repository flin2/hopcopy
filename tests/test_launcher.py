# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import subprocess
import sys
from pathlib import Path

import pytest

from hopcopy.common.config import load_config
from hopcopy.common.sites import load_site
from hopcopy.common.transport import (
    InProcessTransport,
    LocalProcessTransport,
    SSHTransport,
    clear_transport_override,
    transport_for_site,
)
from hopcopy.settings import CONFIG_KEYS, SITE_TABLES
from support.launcher import ROOT, _install_transports, run_tool
from support.sites import write_config, write_site


def test_launcher_lists_temporary_site(tool_env):
    write_site(tool_env, "cluster1")

    result = run_tool(["site", "ls", "--json"], env=tool_env)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["result"]["items"][0]["key"] == "cluster1"


def test_launcher_installs_checkpoint_switch_without_stopping_site_list(tool_env):
    write_site(tool_env, "cluster1")

    result = run_tool(["site", "ls", "--json"], env=tool_env, test="checkpoint=ctl.test")

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["result"]["items"][0]["key"] == "cluster1"


@pytest.mark.parametrize("kind", ["local-process", "ssh", "in-process"])
def test_launcher_transport_override_selects_configured_transport(kind, tmp_path, tool_env):
    write_site(
        tool_env,
        "cluster1",
        alias="site-gateway",
        fresh_login=True,
        login_shell=True,
        python=sys.executable,
    )
    write_config(tool_env, aliases={"cluster1": "config-gateway"})
    config = load_config(CONFIG_KEYS, env=tool_env, site_tables=SITE_TABLES)
    site = load_site("cluster1", SITE_TABLES, config=config)
    ssh_config = tmp_path / "client.conf"
    ssh_config.write_text("Host standin\n", encoding="utf-8")
    entries = {
        "local-process": {
            "kind": "local-process",
            "python": sys.executable,
            "home": str(tmp_path / "site-home"),
            "cwd": str(tmp_path),
        },
        "ssh": {"kind": "ssh", "ssh_config": str(ssh_config)},
        "in-process": {"kind": "in-process"},
    }
    transports_path = tmp_path / "transports.json"
    transports_path.write_text(json.dumps({"cluster1": entries[kind]}), encoding="utf-8")

    try:
        _install_transports({"HOPCOPY_TEST_TRANSPORTS": str(transports_path)})
        transport = transport_for_site(site, config)
    finally:
        clear_transport_override()

    if kind == "local-process":
        assert isinstance(transport, LocalProcessTransport)
        assert transport.python == sys.executable
        assert transport.home == str(tmp_path / "site-home")
        assert transport.cwd == str(tmp_path)
    elif kind == "ssh":
        assert isinstance(transport, SSHTransport)
        assert transport.alias == "config-gateway"
        assert transport.ssh_config == str(ssh_config)
        assert transport.fresh_login is True
        assert transport.login_shell is True
        assert transport.python == sys.executable
    else:
        assert isinstance(transport, InProcessTransport)


def test_production_entry_ignores_test_only_environment(tool_env):
    write_site(tool_env, "cluster1")
    command = [sys.executable, "-m", "hopcopy", "site", "ls", "--json"]
    baseline_env = dict(tool_env)
    baseline_env["PYTHONPATH"] = str(ROOT / "src")
    baseline_env.pop("HOPCOPY_TEST", None)
    baseline_env.pop("HOPCOPY_TEST_TRANSPORTS", None)
    baseline = subprocess.run(
        command,
        cwd=ROOT,
        env=baseline_env,
        capture_output=True,
        text=True,
        check=False,
    )

    test_env = dict(baseline_env)
    test_env["HOPCOPY_TEST"] = "checkpoint=ctl.test"
    test_env["HOPCOPY_TEST_TRANSPORTS"] = str(Path(test_env["HOME"]) / "missing-transports.json")
    tested = subprocess.run(
        command,
        cwd=ROOT,
        env=test_env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert (tested.returncode, tested.stdout, tested.stderr) == (baseline.returncode, baseline.stdout, baseline.stderr)


def test_production_source_does_not_install_or_read_test_hooks():
    offenders = []
    for path in (ROOT / "src").rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if "install_test_hook" in source and path.name != "checkpoints.py":
            offenders.append(f"{path.relative_to(ROOT)} mentions install_test_hook")
        if "HOPCOPY_TEST_TRANSPORTS" in source:
            offenders.append(f"{path.relative_to(ROOT)} mentions HOPCOPY_TEST_TRANSPORTS")

    assert offenders == []
