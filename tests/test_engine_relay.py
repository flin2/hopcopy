# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import pwd
import shutil
import sys
from pathlib import Path

import pytest

from hopcopy import engine, plan, recovery, relayctl
from hopcopy.common.output import ToolError
from hopcopy.common.sites import load_site
from hopcopy.common.transport import LocalProcessTransport
from hopcopy.plan import _load_config
from hopcopy.records import attempt_dir, attempt_lock, load_record
from hopcopy.remote import open_endpoint_session
from hopcopy.settings import SITE_TABLES
from support.launcher import run_tool
from support.relay import StandInRelay
from support.sites import stand_in_home, tool_env, write_site
from support.trees import make_tree, snapshot


def _setup(
    tmp_path,
    *,
    bad_credential=False,
    slow_relay=False,
    workstation_fallback="evidence",
    fallback_overrides=None,
):
    if __import__("shutil").which("rclone") is None:
        pytest.skip("rclone is not installed")
    env = tool_env(tmp_path)
    user = pwd.getpwuid(os.getuid()).pw_name
    local_home = Path(env["HOME"])
    local_work = local_home / "work"
    local_work.mkdir()
    homes = {"cluster1": stand_in_home(tmp_path, "cluster1-home"), "cluster2": stand_in_home(tmp_path, "cluster2-home")}
    for home in homes.values():
        (home / "work").mkdir()
        (home / "incoming").mkdir()
    standin = StandInRelay(tmp_path / "standin", "plain")
    standin.config.chmod(0o600)
    relay_facts = {
        "rclone": standin.binary,
        "config": str(standin.config),
        "remote": "standin",
        "root": os.path.relpath(standin.backing, "/"),
        "require_encrypted_config": False,
        "args": [],
        "secrets": {},
    }
    if slow_relay:
        relay_facts["args"] = ["--bwlimit", "512k"]
    base_route = {"direct": "never", "direct_max_bytes": 1}
    local_route = {**base_route, "fallback": workstation_fallback}
    local_tables = {
        "work": {"parents": [str(local_work)], "synced_roots": [str(local_home / "source")]},
        "route": local_route,
        "relay": relay_facts,
    }
    write_site(env, "workstation", user=user, alias="local", tables=local_tables)
    for key, home in homes.items():
        facts = dict(relay_facts)
        site_route = {**base_route, "fallback": (fallback_overrides or {}).get(key, "evidence")}
        if bad_credential and key == "cluster1":
            password = tmp_path / "bad-credential"
            password.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            password.chmod(0o700)
            facts["credential"] = {"command": [str(password)], "timeout_seconds": 2}
        write_site(
            env,
            key,
            user=user,
            tables={
                "work": {"parents": [str(home / "work")], "synced_roots": [str(home / "incoming")]},
                "route": site_route,
                "relay": facts,
            },
        )
    (Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "config.toml").write_text(
        '[alias]\nworkstation = "local"\n', encoding="utf-8"
    )
    source = make_tree(local_home / "source")
    if slow_relay:
        (source / "large.bin").write_bytes(os.urandom(2 * 1024 * 1024))
    transports = {
        key: {"kind": "local-process", "python": sys.executable, "home": str(home), "cwd": "/"}
        for key, home in homes.items()
    }
    transports["workstation"] = {
        "kind": "local-process",
        "python": sys.executable,
        "home": str(local_home),
        "cwd": "/",
    }
    return env, source, homes, standin, transports


def _result(proc):
    assert proc.stdout.strip(), proc.stderr
    return json.loads(proc.stdout.splitlines()[-1])


def _copy(env, transports, source, destination, *, test=None):
    proc = run_tool(
        ["copy", str(source), destination, "--yes-large", "--json"],
        env=env,
        transports=transports,
        test=test,
    )
    return proc, _result(proc)


def _set_relay_binary(env, site_key, home, standin, binary, *, args=None):
    facts = {
        "rclone": str(binary),
        "config": str(standin.config),
        "remote": "standin",
        "root": os.path.relpath(standin.backing, "/"),
        "require_encrypted_config": False,
        "args": [] if args is None else args,
        "secrets": {},
    }
    tables = {
        "work": {
            "parents": [str(home / "work")],
            "synced_roots": [str(home / ("source" if site_key == "workstation" else "incoming"))],
        },
        "route": {"direct": "never", "direct_max_bytes": 1, "fallback": "evidence"},
        "relay": facts,
    }
    write_site(
        env,
        site_key,
        user=pwd.getpwuid(os.getuid()).pw_name,
        alias="local" if site_key == "workstation" else None,
        tables=tables,
    )


def _open_sessions(monkeypatch, env, homes):
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(name, env[name])
    monkeypatch.delenv("HOPCOPY_TEST", raising=False)
    config = _load_config()
    source_site = load_site("workstation", SITE_TABLES, config=config)
    destination_site = load_site("cluster1", SITE_TABLES, config=config)
    sessions = {
        "source": open_endpoint_session(
            source_site, config, transport=LocalProcessTransport(sys.executable, home=env["HOME"], cwd="/")
        ),
        "destination": open_endpoint_session(
            destination_site,
            config,
            transport=LocalProcessTransport(sys.executable, home=str(homes["cluster1"]), cwd="/"),
        ),
    }
    return config, source_site, destination_site, sessions


@pytest.mark.rclone
def test_relay_push_pull_site_copy_and_pair_visibility_record(tmp_path):
    env, source, homes, standin, transports = _setup(tmp_path)
    first_target = homes["cluster1"] / "incoming" / "push"
    first, result = _copy(env, transports, source, f"cluster1:{first_target}")
    assert first.returncode == 0, first.stderr
    attempt1 = result["result"]["attempt"]
    assert result["result"]["route"] == "relay"
    assert snapshot(first_target) == snapshot(source)
    pair_path = Path(env["XDG_STATE_HOME"]) / "hopcopy" / "relay_pairs.json"
    pair = json.loads(pair_path.read_text(encoding="utf-8"))["pairs"]["cluster1|workstation"]
    assert pair["attempt"] == attempt1

    second_target = homes["cluster1"] / "incoming" / "push-again"
    second, second_result = _copy(env, transports, source, f"cluster1:{second_target}")
    assert second.returncode == 0, second.stderr
    assert json.loads(pair_path.read_text(encoding="utf-8"))["pairs"]["cluster1|workstation"]["attempt"] == attempt1

    third_target = homes["cluster1"] / "incoming" / "push-check-again"
    third, third_result = _copy(env, transports, source, f"cluster1:{third_target}", test="nonce_min_bytes=0")
    assert third.returncode == 0, third.stderr
    assert (
        json.loads(pair_path.read_text(encoding="utf-8"))["pairs"]["cluster1|workstation"]["attempt"]
        == third_result["result"]["attempt"]
    )

    _set_relay_binary(env, "cluster1", homes["cluster1"], standin, standin.binary, args=["--transfers", "2"])
    changed_target = homes["cluster1"] / "incoming" / "profile-changed"
    changed, changed_result = _copy(env, transports, source, f"cluster1:{changed_target}")
    assert changed.returncode == 0, changed.stderr
    assert (
        json.loads(pair_path.read_text(encoding="utf-8"))["pairs"]["cluster1|workstation"]["attempt"]
        == changed_result["result"]["attempt"]
    )

    pulled = Path(env["HOME"]) / "pulled"
    pull, pull_result = _copy(env, transports, f"cluster1:{first_target}", str(pulled))
    assert pull.returncode == 0, pull.stderr
    assert pull_result["result"]["route"] == "relay"
    assert snapshot(pulled) == snapshot(source)

    remote_target = homes["cluster2"] / "incoming" / "site-copy"
    remote, remote_result = _copy(env, transports, f"cluster1:{first_target}", f"cluster2:{remote_target}")
    assert remote.returncode == 0, remote.stderr
    assert remote_result["result"]["route"] == "relay"
    assert snapshot(remote_target) == snapshot(source)
    assert not any(standin.backing.rglob("*"))


@pytest.mark.rclone
@pytest.mark.parametrize("pull", [False, True], ids=["push", "pull"])
def test_relay_visibility_needs_no_controller_access_to_remote_files(tmp_path, monkeypatch, pull):
    env, source, homes, standin, transports = _setup(tmp_path)
    remote_home = homes["cluster1"]
    if pull:
        source = make_tree(remote_home / "source")
        destination = Path(env["HOME"]) / "pulled"
        operands = (f"cluster1:{source}", str(destination))
    else:
        destination = remote_home / "incoming" / "pushed"
        operands = (str(source), f"cluster1:{destination}")
    stopped = run_tool(
        ["copy", *operands, "--json"], env=env, transports=transports, test="checkpoint=ctl.packed_saved"
    )
    assert stopped.returncode == 86, stopped.stderr
    config, source_site, destination_site, sessions = _open_sessions(monkeypatch, env, homes)
    if pull:
        source_site, destination_site = destination_site, source_site
        sessions["source"], sessions["destination"] = sessions["destination"], sessions["source"]
    directory = next((config.state_dir / "attempts").iterdir())
    record = load_record(directory)

    def guarded(operation):
        def check(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and Path(path).is_relative_to(remote_home):
                raise FileNotFoundError(f"controller cannot access endpoint path {path}")
            return operation(path, *args, **kwargs)

        return check

    class ControllerPaths:
        def __getattr__(self, name):
            operation = getattr(os.path, name)
            return (
                guarded(operation) if name in {"exists", "lexists", "isdir", "isfile", "islink", "stat"} else operation
            )

    class ControllerOS:
        path = ControllerPaths()

        def __getattr__(self, name):
            operation = getattr(os, name)
            return guarded(operation) if name in {"open", "stat", "lstat", "unlink", "listdir"} else operation

    try:
        with monkeypatch.context() as isolated, attempt_lock(attempt_dir(record["attempt"], config.state_dir)):
            for controller in (engine, plan, recovery, relayctl):
                isolated.setattr(controller, "open", guarded(open), raising=False)
                if hasattr(controller, "os"):
                    isolated.setattr(controller, "os", ControllerOS())
            result = engine.advance(record, sessions, source_site, destination_site, config)
    finally:
        for session in sessions.values():
            session.close()

    assert result["outcome"] == "published"
    assert snapshot(destination) == snapshot(source)
    assert relayctl.pair_proven(source_site, destination_site, config.state_dir)
    assert not any(standin.backing.rglob("*"))


@pytest.mark.rclone
def test_unreadable_pair_record_is_logged_and_treated_as_unproven(tmp_path):
    env, source, homes, _standin, transports = _setup(tmp_path)
    state_dir = Path(env["XDG_STATE_HOME"]) / "hopcopy"
    state_dir.mkdir(parents=True, exist_ok=True)
    pair_path = state_dir / "relay_pairs.json"
    pair_path.write_text("{", encoding="utf-8")
    target = homes["cluster1"] / "incoming" / "unreadable-pair-record"
    proc, envelope = _copy(env, transports, source, f"cluster1:{target}")

    assert proc.returncode == 0, proc.stderr
    attempt = envelope["result"]["attempt"]
    log_path = state_dir / "attempts" / attempt / "log.jsonl"
    events = [json.loads(line)["event"] for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert events.count("relay_pairs_unreadable") >= 1
    pair = json.loads(pair_path.read_text(encoding="utf-8"))["pairs"]["cluster1|workstation"]
    assert pair["attempt"] == attempt


@pytest.mark.rclone
def test_relay_uses_endpoint_rclone_and_stages_outside_synced_roots(tmp_path):
    env, source, homes, _standin, transports = _setup(tmp_path)
    isolated_bin = tmp_path / "controller-bin"
    isolated_bin.mkdir()
    for command in ("sh", "id", "hostname"):
        isolated_path = shutil.which(command)
        assert isolated_path
        (isolated_bin / command).symlink_to(isolated_path)
    env["PATH"] = str(isolated_bin)
    assert shutil.which("rclone", path=env["PATH"]) is None
    target = homes["cluster1"] / "incoming" / "endpoint-tools-only"
    proc, envelope = _copy(env, transports, source, f"cluster1:{target}")

    assert proc.returncode == 0, proc.stderr
    attempt = envelope["result"]["attempt"]
    state = Path(env["XDG_STATE_HOME"]) / "hopcopy" / "attempts" / attempt / "record.json"
    record = json.loads(state.read_text(encoding="utf-8"))
    work_dirs = [item for item in record["owned"] if item["kind"] == "work_dir"]
    assert {item["side"] for item in work_dirs} == {"source", "destination"}
    sync_roots = [Path(env["HOME"]) / "source", homes["cluster1"] / "incoming"]
    for item in work_dirs:
        path = Path(item["location"])
        assert all(os.path.commonpath((str(path), str(root))) != str(root) for root in sync_roots)


@pytest.mark.rclone
def test_failed_credentials_close_unowned_attempt_then_direct_fallback_completes(tmp_path, monkeypatch):
    env, source, homes, standin, transports = _setup(tmp_path, bad_credential=True, workstation_fallback="never")
    target = homes["cluster1"] / "incoming" / "fallback"
    proc, envelope = _copy(env, transports, source, f"cluster1:{target}")
    assert proc.returncode == 4, proc.stderr
    attempt = envelope["result"]["attempt"]
    assert envelope["error"]["code"] == "credential_unavailable"
    record_path = Path(env["XDG_STATE_HOME"]) / "hopcopy" / "attempts" / attempt / "record.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["status"] == "closed" and record["outcome"] is None and record["owned"] == []
    assert record["policy"]["route"]["fallback"] == "evidence"
    assert envelope["result"]["next"] == f"hopcopy resume {attempt} --direct"

    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(name, env[name])
    monkeypatch.delenv("HOPCOPY_TEST", raising=False)
    config = _load_config()
    source_site = load_site("workstation", SITE_TABLES, config=config)
    destination_site = load_site("cluster1", SITE_TABLES, config=config)
    sessions = {
        "source": open_endpoint_session(
            source_site, config, transport=LocalProcessTransport(sys.executable, home=env["HOME"], cwd="/")
        ),
        "destination": open_endpoint_session(
            destination_site,
            config,
            transport=LocalProcessTransport(sys.executable, home=str(homes["cluster1"]), cwd="/"),
        ),
    }
    try:
        result = engine.resume_direct(
            load_record(attempt, config.state_dir), sessions, source_site, destination_site, config
        )
    finally:
        for session in sessions.values():
            session.close()
    assert result["route"] == "direct"
    assert result["route_reason"] == "fallback: credential_unavailable on cluster1"
    assert snapshot(target) == snapshot(source)
    assert not any(standin.backing.rglob("*"))


@pytest.mark.rclone
@pytest.mark.parametrize("policy", ["evidence", "never"])
def test_closed_credential_failure_replays_original_exit_and_recovery_command(tmp_path, policy):
    env, source, homes, _standin, transports = _setup(
        tmp_path, bad_credential=True, fallback_overrides={"cluster1": policy}
    )
    target = homes["cluster1"] / "incoming" / "credential-failure"
    args = ["copy", str(source), f"cluster1:{target}", "--request-id", "credential-failure", "--json"]
    first = run_tool(args, env=env, transports=transports)
    replay = run_tool(args, env=env, transports=transports)

    assert first.returncode == replay.returncode == 4
    original = _result(first)
    assert original["error"]["code"] == "credential_unavailable"
    expected = f"hopcopy resume {original['result']['attempt']}"
    if policy == "evidence":
        expected += " --direct"
    assert original["error"]["fix"] == original["result"]["next"] == expected
    assert _result(replay) == original


@pytest.mark.rclone
@pytest.mark.parametrize("never_site", ["cluster1", "cluster2"])
def test_site_pair_with_either_fallback_never_refuses_direct_fallback(tmp_path, never_site):
    env, _source, homes, _standin, transports = _setup(
        tmp_path, bad_credential=True, fallback_overrides={never_site: "never"}
    )
    source = homes["cluster1"] / "incoming" / "source"
    source.mkdir()
    (source / "value.txt").write_text("payload", encoding="utf-8")
    target = homes["cluster2"] / "incoming" / "fallback-refused"
    proc, envelope = _copy(env, transports, f"cluster1:{source}", f"cluster2:{target}")

    assert proc.returncode == 4, proc.stderr
    attempt = envelope["result"]["attempt"]
    assert envelope["error"]["code"] == "credential_unavailable"
    assert envelope["result"]["next"] == f"hopcopy resume {attempt}"
    record_path = Path(env["XDG_STATE_HOME"]) / "hopcopy" / "attempts" / attempt / "record.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    assert record["policy"]["route"]["fallback"] == "never"
    assert record["status"] == "closed" and record["owned"] == []


@pytest.mark.rclone
def test_failing_credentials_checkpoint_observes_saved_closed_record(tmp_path):
    env, source, homes, _standin, transports = _setup(tmp_path, bad_credential=True)
    target = homes["cluster1"] / "incoming" / "credential-checkpoint"
    proc = run_tool(
        ["copy", str(source), f"cluster1:{target}", "--yes-large", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.credentials_saved",
    )

    assert proc.returncode == 86, (proc.stdout, proc.stderr)
    attempts = list((Path(env["XDG_STATE_HOME"]) / "hopcopy" / "attempts").iterdir())
    assert len(attempts) == 1
    record = json.loads((attempts[0] / "record.json").read_text(encoding="utf-8"))
    assert record["status"] == "closed" and record["outcome"] is None and record["owned"] == []
    assert record["errors"][-1]["code"] == "credential_unavailable"


@pytest.mark.rclone
def test_relay_download_failure_falls_back_and_cleans_uploaded_object(tmp_path, monkeypatch):
    env, source, homes, standin, transports = _setup(tmp_path)
    marker = tmp_path / "failed-download-once"
    wrapper = tmp_path / "receiver-rclone"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import os, subprocess, sys\n"
        f"real = {standin.binary!r}\n"
        f"marker = {str(marker)!r}\n"
        "args = sys.argv[1:]\n"
        "if 'copyto' in args and not os.path.exists(marker):\n"
        "    index = args.index('copyto')\n"
        "    source, destination = args[index + 1:index + 3]\n"
        "    if source.startswith('standin:') and source.endswith('/payload'):\n"
        "        open(marker, 'w').close()\n"
        "        sys.stderr.write('stand-in download failure\\n')\n"
        "        sys.exit(1)\n"
        "run = subprocess.run([real, *args], check=False)\n"
        "sys.exit(run.returncode)\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    _set_relay_binary(env, "cluster1", homes["cluster1"], standin, wrapper)
    target = homes["cluster1"] / "incoming" / "download-fallback"
    proc, envelope = _copy(env, transports, source, f"cluster1:{target}")
    assert proc.returncode == 4, proc.stderr
    attempt = envelope["result"]["attempt"]
    assert envelope["error"]["code"] == "relay_unavailable"

    config, source_site, destination_site, sessions = _open_sessions(monkeypatch, env, homes)
    try:
        record = load_record(attempt, config.state_dir)
        payload_object = next(
            item for item in record["owned"] if item["kind"] == "relay_object" and item["location"].endswith("/payload")
        )
        assert payload_object["state"] == "present"
        result = engine.resume_direct(record, sessions, source_site, destination_site, config)
    finally:
        for session in sessions.values():
            session.close()
    assert result["route_reason"] == "fallback: relay_unavailable on cluster1"
    assert snapshot(target) == snapshot(source)
    assert not any(standin.backing.rglob("*"))


@pytest.mark.rclone
def test_failed_upload_before_object_creation_falls_back_and_cleans_recorded_object(tmp_path, monkeypatch):
    env, source, homes, standin, transports = _setup(tmp_path)
    marker = tmp_path / "failed-upload-once"
    wrapper = tmp_path / "sender-rclone"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import os, subprocess, sys\n"
        f"real = {standin.binary!r}\n"
        f"marker = {str(marker)!r}\n"
        "args = sys.argv[1:]\n"
        "if 'copyto' in args and not os.path.exists(marker):\n"
        "    index = args.index('copyto')\n"
        "    source, destination = args[index + 1:index + 3]\n"
        "    if destination.startswith('standin:') and destination.endswith('/payload'):\n"
        "        open(marker, 'w').close()\n"
        "        sys.stderr.write('stand-in upload failure\\n')\n"
        "        sys.exit(1)\n"
        "run = subprocess.run([real, *args], check=False)\n"
        "sys.exit(run.returncode)\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    _set_relay_binary(env, "workstation", Path(env["HOME"]), standin, wrapper)
    target = homes["cluster1"] / "incoming" / "upload-fallback"
    proc, envelope = _copy(env, transports, source, f"cluster1:{target}")
    assert proc.returncode == 4, proc.stderr
    attempt = envelope["result"]["attempt"]

    config, source_site, destination_site, sessions = _open_sessions(monkeypatch, env, homes)
    try:
        record = load_record(attempt, config.state_dir)
        payload_object = next(
            item for item in record["owned"] if item["kind"] == "relay_object" and item["location"].endswith("/payload")
        )
        assert payload_object["state"] == "recorded"
        result = engine.resume_direct(record, sessions, source_site, destination_site, config)
    finally:
        for session in sessions.values():
            session.close()
    assert result["route_reason"] == "fallback: relay_unavailable on workstation"
    assert snapshot(target) == snapshot(source)
    assert not any(standin.backing.rglob("*"))


@pytest.mark.rclone
def test_direct_fallback_is_refused_without_a_recorded_relay_failure(tmp_path, monkeypatch):
    env, source, homes, _standin, transports = _setup(tmp_path)
    target = homes["cluster1"] / "incoming" / "no-fallback"
    proc, envelope = _copy(env, transports, source, f"cluster1:{target}")
    assert proc.returncode == 0, proc.stderr
    attempt = envelope["result"]["attempt"]
    config, source_site, destination_site, sessions = _open_sessions(monkeypatch, env, homes)
    try:
        with pytest.raises(ToolError) as raised:
            engine.resume_direct(
                load_record(attempt, config.state_dir), sessions, source_site, destination_site, config
            )
    finally:
        for session in sessions.values():
            session.close()
    assert getattr(raised.value, "code", None) == "route_not_allowed"


@pytest.mark.rclone
def test_relay_single_file_downloads_directly_to_stage(tmp_path):
    env, source, homes, standin, transports = _setup(tmp_path)
    source_file = source / "private.txt"
    target = homes["cluster1"] / "incoming" / "single-file"
    proc, envelope = _copy(env, transports, source_file, f"cluster1:{target}")

    assert proc.returncode == 0, proc.stderr
    assert envelope["result"]["route"] == "relay"
    assert target.read_bytes() == source_file.read_bytes()
    assert not any(standin.backing.rglob("*"))


@pytest.mark.rclone
def test_differing_profiles_resolve_their_own_endpoint_paths(tmp_path):
    env, source, homes, standin, transports = _setup(tmp_path)
    user = pwd.getpwuid(os.getuid()).pw_name
    local_home = Path(env["HOME"])
    route = {"direct": "never", "direct_max_bytes": 1, "fallback": "evidence"}
    endpoints = {
        "workstation": (local_home, "~/source.conf", "~/bin/rclone"),
        "cluster1": (homes["cluster1"], "$HOME/receiver.conf", "$HOME/bin/rclone"),
    }
    for key, (home, config_setting, rclone_setting) in endpoints.items():
        (home / "bin").mkdir(exist_ok=True)
        binary = home / "bin" / "rclone"
        if not binary.exists():
            binary.symlink_to(standin.binary)
        config_path = home / ("source.conf" if key == "workstation" else "receiver.conf")
        shutil.copyfile(standin.config, config_path)
        config_path.chmod(0o600)
        facts = {
            "rclone": rclone_setting,
            "config": config_setting,
            "remote": "standin",
            "root": os.path.relpath(standin.backing, "/"),
            "require_encrypted_config": False,
            "args": [],
            "secrets": {},
        }
        if key == "workstation":
            tables = {
                "work": {"parents": [str(home / "work")], "synced_roots": [str(home / "source")]},
                "route": route,
                "relay": facts,
            }
            write_site(env, key, user=user, alias="local", tables=tables)
        else:
            tables = {
                "work": {"parents": [str(home / "work")], "synced_roots": [str(home / "incoming")]},
                "route": route,
                "relay": facts,
            }
            write_site(env, key, user=user, tables=tables)
    target = homes["cluster1"] / "incoming" / "own-profile-paths"
    proc, envelope = _copy(env, transports, source, f"cluster1:{target}")

    assert proc.returncode == 0, proc.stderr
    assert envelope["result"]["route"] == "relay"
    assert snapshot(target) == snapshot(source)
    assert not any(standin.backing.rglob("*"))


@pytest.mark.rclone
def test_failed_verification_keeps_relay_payload_and_resume_downloads_again(tmp_path, monkeypatch):
    env, source, homes, standin, transports = _setup(tmp_path)
    marker = tmp_path / "corrupted-once"
    wrapper = tmp_path / "receiver-rclone"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import os, subprocess, sys\n"
        f"real = {standin.binary!r}\n"
        f"marker = {str(marker)!r}\n"
        "args = sys.argv[1:]\n"
        "run = subprocess.run([real, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=False)\n"
        "sys.stdout.buffer.write(run.stdout)\n"
        "sys.stderr.buffer.write(run.stderr)\n"
        "if run.returncode == 0 and 'copyto' in args and not os.path.exists(marker):\n"
        "    index = args.index('copyto')\n"
        "    source, destination = args[index + 1:index + 3]\n"
        "    if source.startswith('standin:') and destination.endswith('/payload'):\n"
        "        with open(destination, 'r+b') as output:\n"
        "            first = output.read(1)\n"
        "            output.seek(0)\n"
        "            output.write(bytes([first[0] ^ 1]) if first else b'x')\n"
        "        open(marker, 'w').close()\n"
        "sys.exit(run.returncode)\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    _set_relay_binary(env, "cluster1", homes["cluster1"], standin, wrapper)
    target = homes["cluster1"] / "incoming" / "retry-download"
    proc, envelope = _copy(env, transports, source, f"cluster1:{target}")
    assert proc.returncode == 1, proc.stderr
    attempt = envelope["result"]["attempt"]
    config, source_site, destination_site, sessions = _open_sessions(monkeypatch, env, homes)
    record = load_record(attempt, config.state_dir)
    payload_object = next(
        item for item in record["owned"] if item["kind"] == "relay_object" and item["location"].endswith("/payload")
    )
    assert payload_object["state"] == "present"
    assert (standin.backing / attempt / "payload").is_file()
    work_dirs = [item for item in record["owned"] if item["kind"] == "work_dir"]
    synced_roots = [Path(source), homes["cluster1"] / "incoming"]
    for item in work_dirs:
        work_path = Path(item["location"])
        assert all(os.path.commonpath((str(work_path), str(root))) != str(root) for root in synced_roots)

    try:
        result = engine.advance(load_record(attempt, config.state_dir), sessions, source_site, destination_site, config)
    finally:
        for session in sessions.values():
            session.close()
    assert result["outcome"] == "published"
    assert snapshot(target) == snapshot(source)
    assert not any(standin.backing.rglob("*"))


@pytest.mark.rclone
def test_cleanup_retry_removes_only_this_attempts_relay_objects(tmp_path, monkeypatch):
    env, source, homes, standin, transports = _setup(tmp_path)
    marker = tmp_path / "failed-delete-once"
    wrapper = tmp_path / "sender-rclone"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import os, subprocess, sys\n"
        f"real = {standin.binary!r}\n"
        f"marker = {str(marker)!r}\n"
        "args = sys.argv[1:]\n"
        "if 'deletefile' in args and args[-1].endswith('/payload') and not os.path.exists(marker):\n"
        "    open(marker, 'w').close()\n"
        "    sys.stderr.write('stand-in delete failure\\n')\n"
        "    sys.exit(1)\n"
        "run = subprocess.run([real, *args], check=False)\n"
        "sys.exit(run.returncode)\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    _set_relay_binary(env, "workstation", Path(env["HOME"]), standin, wrapper)
    target = homes["cluster1"] / "incoming" / "cleanup-retry"
    proc, envelope = _copy(env, transports, source, f"cluster1:{target}")
    assert proc.returncode == 6, proc.stderr
    attempt = envelope["result"]["attempt"]
    assert envelope["error"]["code"] == "cleanup_pending"
    state = Path(env["XDG_STATE_HOME"]) / "hopcopy" / "attempts" / attempt / "record.json"
    record = json.loads(state.read_text(encoding="utf-8"))
    owned_payload = next(
        item for item in record["owned"] if item["kind"] == "relay_object" and item["location"].endswith("/payload")
    )
    assert owned_payload["state"] == "present"

    other_attempt = "20261205T120001Z-abcdef02"
    unrelated = standin.backing / other_attempt / "payload"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_bytes(b"other attempt object")
    config, source_site, destination_site, sessions = _open_sessions(monkeypatch, env, homes)
    try:
        result = engine.advance(load_record(attempt, config.state_dir), sessions, source_site, destination_site, config)
    finally:
        for session in sessions.values():
            session.close()
    assert result["cleanup"] == "done"
    assert unrelated.read_bytes() == b"other attempt object"
    assert not (standin.backing / attempt / "payload").exists()


@pytest.mark.rclone
@pytest.mark.parametrize(
    "checkpoint",
    [
        "ctl.credentials_saved",
        "ctl.work_recorded",
        "ctl.work_created",
        "ep.pack_partial",
        "ctl.packed_done",
        "ctl.packed_saved",
        "ctl.check_recorded",
        "ctl.check_done",
        "ctl.upload_recorded",
        "ep.upload_partial",
        "ctl.upload_done",
        "ep.download_partial",
        "ep.unpack_partial",
        "ctl.transfer_done",
        "ctl.transferred_saved",
        "ctl.verified_done",
        "ctl.verified_saved",
        "ctl.published_done",
        "ctl.published_saved",
        "ctl.relay_deleted",
        "ctl.cleaned_done",
        "ctl.cleaned_saved",
    ],
)
def test_relay_checkpoint_stops_process_with_exit_86(tmp_path, checkpoint):
    env, source, homes, _standin, transports = _setup(tmp_path, slow_relay=True)
    proc = run_tool(
        ["copy", str(source), f"cluster1:{homes['cluster1'] / 'incoming' / 'checkpoint'}", "--yes-large", "--json"],
        env=env,
        transports=transports,
        test=f"checkpoint={checkpoint}",
        timeout=90,
    )
    assert proc.returncode == 86, (checkpoint, proc.stdout, proc.stderr)
