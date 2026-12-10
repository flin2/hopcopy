# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import pwd
import sys
from pathlib import Path

import pytest

from hopcopy.endpoint import workdir
from support.launcher import run_tool
from support.sites import stand_in_home, tool_env, write_site
from support.trees import make_tree


def _setup(tmp_path, *, symlink_work=False):
    env = tool_env(tmp_path)
    user = pwd.getpwuid(os.getuid()).pw_name
    local_home = Path(env["HOME"])
    remote_home = stand_in_home(tmp_path, "cluster1-home")
    if symlink_work:
        for home in (local_home, remote_home):
            (home / "storage").mkdir()
            (home / "linked").symlink_to(home / "storage", target_is_directory=True)
        work_setting = "~/linked/work"
    else:
        work_setting = "~/work"
    local_work = local_home / work_setting[2:]
    remote_work = remote_home / work_setting[2:]
    local_work.mkdir()
    remote_work.mkdir()
    (remote_home / "incoming").mkdir()
    write_site(
        env,
        "workstation",
        user=user,
        alias="local",
        tables={"work": {"parents": [work_setting]}, "route": {"direct": "small"}},
    )
    write_site(
        env,
        "cluster1",
        user=user,
        tables={"work": {"parents": [work_setting]}, "route": {"direct": "small"}},
    )
    config = Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "config.toml"
    config.write_text('[alias]\nworkstation = "local"\n', encoding="utf-8")
    source = make_tree(local_home / "source")
    state = Path(env["XDG_STATE_HOME"]) / "hopcopy"
    transports = {"cluster1": {"kind": "local-process", "python": sys.executable, "home": str(remote_home)}}
    return env, source, local_home, remote_home, local_work, remote_work, state, transports


def _result(process):
    assert process.stdout.strip(), process.stderr
    return json.loads(process.stdout.splitlines()[-1])["result"]


def _owns(env, transports, path, *, cwd=None):
    process = run_tool(["owns", path, "--json"], env=env, transports=transports, cwd=cwd)
    assert process.returncode == 0, process.stderr
    return _result(process)


def _attempt(state):
    return next((state / "attempts").iterdir()).name


def test_local_owns_during_pull_and_clears_after_resume(tmp_path):
    env, _local_source, local_home, remote_home, local_work, _remote_work, state, transports = _setup(tmp_path)
    remote_source = make_tree(remote_home / "incoming" / "source")
    destination = local_home / "pulled"
    stopped = run_tool(
        ["copy", f"cluster1:{remote_source}", str(destination), "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.transferred_saved",
    )
    assert stopped.returncode == 86, stopped.stderr
    attempt = _attempt(state)
    work = local_work / f"{attempt}.receiver"
    stage_file = work / "stage" / "private.txt"

    work_result = _owns(env, transports, str(work))
    file_result = _owns(env, transports, str(stage_file))
    user_result = _owns(env, transports, str(local_home / "source"))
    assert (work_result["owned"], work_result["attempt"], work_result["kind"], work_result["role"]) == (
        True,
        attempt,
        "work_dir",
        "receiver",
    )
    assert (file_result["owned"], file_result["attempt"], file_result["kind"]) == (True, attempt, "stage")
    assert not user_result["owned"]
    parent_result = _owns(env, transports, str(local_work))
    assert not parent_result["owned"]
    assert parent_result["contains"] == [
        {"attempt": attempt, "kind": "work_dir", "role": "receiver", "location": str(work), "evidence": "records"},
        {
            "attempt": attempt,
            "kind": "stage",
            "role": "receiver",
            "location": str(work / "stage"),
            "evidence": "records",
        },
    ]
    assert work_result["contains"] == parent_result["contains"][1:]

    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
    assert resumed.returncode == 0, resumed.stderr
    assert not _owns(env, transports, str(work))["owned"]
    assert not _owns(env, transports, str(stage_file))["owned"]
    assert _owns(env, transports, str(local_work))["contains"] == []


def test_site_observation_uses_markers_for_push_and_clears_after_resume(tmp_path):
    env, source, _local_home, remote_home, _local_work, remote_work, state, transports = _setup(tmp_path)
    destination = remote_home / "incoming" / "pushed"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.transferred_saved",
    )
    assert stopped.returncode == 86, stopped.stderr
    attempt = _attempt(state)
    work = remote_work / f"{attempt}.receiver"
    stage_file = work / "stage" / "private.txt"

    work_result = _owns(env, transports, f"cluster1:{work}")
    file_result = _owns(env, transports, f"cluster1:{stage_file}")
    user_result = _owns(env, transports, f"cluster1:{remote_home / 'incoming'}")
    assert (work_result["owned"], work_result["attempt"], work_result["kind"], work_result["role"]) == (
        True,
        attempt,
        "work_dir",
        "receiver",
    )
    assert (file_result["owned"], file_result["attempt"], file_result["kind"], file_result["evidence"]) == (
        True,
        attempt,
        "stage",
        "marker",
    )
    assert file_result["observed_at"]
    assert not user_result["owned"]
    parent_result = _owns(env, transports, "cluster1:~/work")
    assert not parent_result["owned"]
    assert parent_result["contains"] == [
        {"attempt": attempt, "kind": "work_dir", "role": "receiver", "location": str(work), "evidence": "records"},
        {
            "attempt": attempt,
            "kind": "stage",
            "role": "receiver",
            "location": str(work / "stage"),
            "evidence": "records",
        },
    ]
    assert file_result["contains"] == []
    assert user_result["contains"] == [
        {"attempt": attempt, "kind": "destination", "role": None, "location": str(destination), "evidence": "records"},
    ]

    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
    assert resumed.returncode == 0, resumed.stderr
    assert not _owns(env, transports, f"cluster1:{work}")["owned"]
    assert not _owns(env, transports, f"cluster1:{stage_file}")["owned"]
    assert _owns(env, transports, "cluster1:~/work")["contains"] == []
    assert _owns(env, transports, f"cluster1:{destination.parent}")["contains"] == []


@pytest.mark.parametrize("site", ["workstation", "cluster1"])
@pytest.mark.parametrize("relative", [False, True], ids=["target", "relative"])
def test_contains_resolves_symlinked_work_parents(tmp_path, site, relative):
    env, source, local_home, remote_home, local_work, remote_work, state, transports = _setup(
        tmp_path, symlink_work=True
    )
    if site == "workstation":
        source = make_tree(remote_home / "incoming" / "source")
        operands = [f"cluster1:{source}", str(local_home / "pulled")]
        parent = local_work
    else:
        operands = [str(source), f"cluster1:{remote_home / 'incoming' / 'pushed'}"]
        parent = remote_work
    stopped = run_tool(
        ["copy", *operands, "--json"], env=env, transports=transports, test="checkpoint=ctl.transferred_saved"
    )
    assert stopped.returncode == 86, stopped.stderr
    work = parent / f"{_attempt(state)}.receiver"
    assert work.is_dir()

    path = "." if relative else str(parent.parent.resolve())
    cwd = None
    if site == "cluster1":
        # The site's parent now uses the real spelling while the record still uses the link.
        write_site(env, site, tables={"work": {"parents": [str(parent.resolve())]}})
        transports[site]["cwd"] = str(parent.parent)
        path = f"{site}:{path}"
    else:
        cwd = parent.parent
    result = _owns(env, transports, path, cwd=cwd)
    assert result["path"] == str(parent.parent.resolve())
    assert not result["owned"]
    assert [item["location"] for item in result["contains"]] == [str(work), str(work / "stage")]


def test_site_contains_work_with_only_an_endpoint_marker(tmp_path):
    env, _source, _local_home, _remote_home, _local_work, remote_work, state, transports = _setup(
        tmp_path, symlink_work=True
    )
    attempt = "20261206T010203Z-0123abcd"
    work = workdir.work_create(str(remote_work), attempt, "receiver")
    forged = remote_work / "20261206T010204Z-0123abcd.receiver"
    forged.mkdir()
    (forged / ".hopcopy-owner").write_bytes((Path(work) / ".hopcopy-owner").read_bytes())
    workdir.work_create(str(forged), attempt, "sender")
    special = remote_work / "20261206T010205Z-0123abcd.receiver"
    special.mkdir()
    os.mkfifo(special / ".hopcopy-owner")
    assert not (state / "attempts").exists()

    for path in ("~/linked/work", str(remote_work.parent.resolve())):
        result = _owns(env, transports, f"cluster1:{path}")
        assert not result["owned"]
        assert result["contains"] == [
            {"attempt": attempt, "kind": "work_dir", "role": "receiver", "location": work, "evidence": "marker"},
        ]
    assert _owns(env, transports, f"cluster1:{work}")["contains"] == []


def test_reserved_destination_is_owned_until_the_attempt_settles(tmp_path):
    env, source, _local_home, remote_home, _local_work, _remote_work, state, transports = _setup(tmp_path)
    destination = remote_home / "incoming" / "reserved"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ep.reserved,publish_method=reserve",
    )
    assert stopped.returncode == 86, stopped.stderr
    attempt = _attempt(state)

    reserved = _owns(env, transports, f"cluster1:{destination}")
    assert (reserved["owned"], reserved["attempt"], reserved["kind"], reserved["evidence"]) == (
        True,
        attempt,
        "destination",
        "records",
    )
    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
    assert resumed.returncode == 0, resumed.stderr
    assert not _owns(env, transports, f"cluster1:{destination}")["owned"]


@pytest.mark.parametrize("recorded_through_link", [True, False], ids=["link-to-real", "real-to-link"])
@pytest.mark.parametrize("inside", [False, True], ids=["destination", "inside"])
def test_reserved_destination_is_owned_through_other_spelling(tmp_path, recorded_through_link, inside):
    env, source, _local_home, remote_home, _local_work, _remote_work, state, transports = _setup(tmp_path)
    real_parent = remote_home / "incoming"
    linked_parent = remote_home / "linked-incoming"
    linked_parent.symlink_to(real_parent, target_is_directory=True)
    recorded_parent, asked_parent = (
        (linked_parent, real_parent) if recorded_through_link else (real_parent, linked_parent)
    )
    destination = recorded_parent / "reserved"
    asked = asked_parent / "reserved"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ep.reserved,publish_method=reserve",
    )
    assert stopped.returncode == 86, stopped.stderr
    assert asked.is_dir()
    attempt = _attempt(state)
    if inside:
        asked /= "private.txt"
        assert not asked.exists()

    reserved = _owns(env, transports, f"cluster1:{asked}")
    assert reserved["contains"] == []
    assert reserved["unreadable"] == []
    assert (reserved["owned"], reserved["attempt"], reserved["kind"], reserved["evidence"]) == (
        True,
        attempt,
        "destination",
        "records",
    )
    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
    assert resumed.returncode == 0, resumed.stderr
    assert not _owns(env, transports, f"cluster1:{asked}")["owned"]


def test_endpoint_does_not_follow_symlinks_and_rejects_forged_work_dir(tmp_path):
    env, _source, _local_home, remote_home, _local_work, remote_work, _state, transports = _setup(tmp_path)
    attempt = "20261206T010203Z-0123abcd"
    work = Path(workdir.work_create(str(remote_work), attempt, "receiver"))
    outside = remote_home / "outside.txt"
    outside.write_text("outside", encoding="utf-8")
    (work / "link").symlink_to(outside)
    forged_attempt = "20261206T010204Z-0123abcd"
    forged = remote_work / f"{forged_attempt}.receiver"
    forged.mkdir()

    assert _owns(env, transports, f"cluster1:{work / 'link'}")["owned"]
    assert not _owns(env, transports, f"cluster1:{outside}")["owned"]
    assert not _owns(env, transports, f"cluster1:{forged}")["owned"]
