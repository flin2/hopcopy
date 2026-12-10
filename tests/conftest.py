# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import os
import shutil

import pytest

from support.sites import tool_env as make_tool_env
from support.tools import find_sshd


def pytest_addoption(parser):
    parser.addoption("--run-site", action="store_true", default=False, help="run tests that require a real site")


@pytest.fixture
def tool_env(tmp_path, monkeypatch):
    env = make_tool_env(tmp_path)
    for key in tuple(os.environ):
        if key.startswith("RCLONE_") or key == "SSH_AUTH_SOCK":
            monkeypatch.delenv(key, raising=False)
    for key in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(key, env[key])
    return env


def pytest_collection_modifyitems(config, items):
    skip_site = pytest.mark.skip(reason="needs --run-site and a real site")
    skip_sshd = pytest.mark.skip(reason="requires ssh, ssh-keygen, and sshd")
    skip_rclone = pytest.mark.skip(reason="requires rclone")
    hidden = {name.strip() for name in os.environ.get("TEST_HIDE_TOOLS", "").split(",") if name.strip()}
    has_sshd = (
        not {"ssh", "sshd"}.intersection(hidden)
        and all(shutil.which(name) for name in ("ssh", "ssh-keygen"))
        and find_sshd() is not None
    )
    has_rclone = "rclone" not in hidden and shutil.which("rclone") is not None

    for item in items:
        if "site" in item.keywords and not config.getoption("--run-site"):
            item.add_marker(skip_site)
        if "sshd" in item.keywords and not has_sshd:
            item.add_marker(skip_sshd)
        if "rclone" in item.keywords and not has_rclone:
            item.add_marker(skip_rclone)


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session, exitstatus):
    from runpy import run_path

    path = os.path.join(os.path.dirname(__file__), "contract", "test_results_match_contract.py")
    check_recorded_envelopes = run_path(path)["check_recorded_envelopes"]
    errors, validated, ignored = check_recorded_envelopes(session.config)
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    if reporter is not None:
        reporter.write_line(f"caller contract envelopes: validated {validated}; ignored non-contract {ignored}")
    if errors:
        if reporter is not None:
            reporter.write_sep("=", "caller contract result validation failed")
            for error in errors:
                reporter.write_line(error)
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
