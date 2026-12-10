# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import fcntl
import json
import os
import pwd
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from hopcopy import detach, remote
from hopcopy.cli import main
from hopcopy.common import transport
from hopcopy.endpoint import ops
from hopcopy.mcp import _call_tool
from support.launcher import run_tool
from support.relay import StandInRelay
from support.sites import stand_in_home, tool_env, write_site
from support.trees import make_tree, snapshot


def _setup(tmp_path):
    env = tool_env(tmp_path)
    user = pwd.getpwuid(os.getuid()).pw_name
    local_home = Path(env["HOME"])
    remote_home = stand_in_home(tmp_path, "cluster1-home")
    local_work = local_home / "work"
    remote_work = remote_home / "work"
    local_work.mkdir()
    remote_work.mkdir()
    (remote_home / "incoming").mkdir()
    write_site(
        env,
        "workstation",
        user=user,
        alias="local",
        tables={"work": {"parents": [str(local_work)]}, "route": {"direct": "small"}},
    )
    write_site(
        env,
        "cluster1",
        user=user,
        tables={"work": {"parents": [str(remote_work)]}, "route": {"direct": "small"}},
    )
    (Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "config.toml").write_text(
        '[alias]\nworkstation = "local"\n', encoding="utf-8"
    )
    source = make_tree(local_home / "source")
    state = Path(env["XDG_STATE_HOME"]) / "hopcopy"
    transports = {
        "cluster1": {"kind": "local-process", "python": sys.executable, "home": str(remote_home), "cwd": "/"},
        "workstation": {"kind": "local-process", "python": sys.executable, "home": str(local_home), "cwd": "/"},
    }
    return env, source, remote_home, remote_work, state, transports


def _setup_relay(tmp_path):
    if shutil.which("rclone") is None:
        pytest.skip("rclone is not installed")
    env = tool_env(tmp_path)
    user = pwd.getpwuid(os.getuid()).pw_name
    local_home = Path(env["HOME"])
    local_work = local_home / "work"
    local_work.mkdir()
    remote_home = stand_in_home(tmp_path, "cluster1-home")
    remote_work = remote_home / "work"
    remote_work.mkdir()
    (remote_home / "incoming").mkdir()
    relay = StandInRelay(tmp_path / "standin", "plain")
    relay.config.chmod(0o600)
    facts = {
        "rclone": relay.binary,
        "config": str(relay.config),
        "remote": "standin",
        "root": os.path.relpath(relay.backing, "/"),
        "require_encrypted_config": False,
        "args": [],
        "secrets": {},
    }
    route = {"direct": "never", "direct_max_bytes": 1, "fallback": "evidence"}
    write_site(
        env,
        "workstation",
        user=user,
        alias="local",
        tables={"work": {"parents": [str(local_work)]}, "route": route, "relay": facts},
    )
    write_site(
        env,
        "cluster1",
        user=user,
        tables={"work": {"parents": [str(remote_work)]}, "route": route, "relay": facts},
    )
    (Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "config.toml").write_text(
        '[alias]\nworkstation = "local"\n', encoding="utf-8"
    )
    source = make_tree(local_home / "source")
    state = Path(env["XDG_STATE_HOME"]) / "hopcopy"
    transports = {
        "cluster1": {"kind": "local-process", "python": sys.executable, "home": str(remote_home), "cwd": "/"},
        "workstation": {"kind": "local-process", "python": sys.executable, "home": str(local_home), "cwd": "/"},
    }
    return env, source, remote_home, local_work, remote_work, relay, state, transports


def _envelope(proc):
    assert proc.stdout.strip(), proc.stderr
    return json.loads(proc.stdout.splitlines()[-1])


@pytest.mark.parametrize(
    ("shape", "checkpoint", "finish"),
    [
        ("directory", None, "copy"),
        ("file", None, "copy"),
        ("file", "ep.parked", "resume"),
        ("file", "ep.published_unreceipted", "resume"),
        ("file", "ep.parked", "abandon"),
        ("file", "ep.parked", "abandon-with-conflict"),
    ],
)
def test_publication_on_filesystem_without_cross_directory_links(tmp_path, shape, checkpoint, finish):
    env, source, home, work, state, transports = _setup(tmp_path)
    destination = home / "incoming" / "copied"
    if shape == "file":
        source = source.parent / "payload"
        source.write_bytes(b"parked payload")
    fs_switch = "fs=no_cross_link"
    test = fs_switch if checkpoint is None else f"{fs_switch},checkpoint={checkpoint}"
    result = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"], env=env, transports=transports, test=test
    )
    assert result.returncode == (0 if checkpoint is None else 86), (result.stdout, result.stderr)
    (attempt_dir,) = (state / "attempts").iterdir()
    attempt = attempt_dir.name
    park = destination.with_name(f".hopcopy-{attempt}.park")

    if checkpoint is not None:
        assert park.read_bytes() == source.read_bytes()
        assert destination.exists() == (checkpoint == "ep.published_unreceipted")
        if destination.exists():
            assert destination.stat().st_ino == park.stat().st_ino
        observed = run_tool(["owns", f"cluster1:{park}", "--json"], env=env, transports=transports)
        assert observed.returncode == 0, observed.stderr
        owned = _envelope(observed)["result"]
        assert owned["owned"]
        assert (owned["attempt"], owned["kind"], owned["evidence"]) == (attempt, "park", "records")
        parent = run_tool(["owns", f"cluster1:{park.parent}", "--json"], env=env, transports=transports)
        assert parent.returncode == 0, parent.stderr
        assert any(item["location"] == str(park) for item in _envelope(parent)["result"]["contains"])

        if finish == "resume":
            args = ["resume", attempt, "--json"]
        else:
            if finish == "abandon-with-conflict":
                destination.write_bytes(b"unrelated")
            args = ["cleanup", attempt, "--abandon", "--reason", "test cleanup", "--json"]
        result = run_tool(args, env=env, transports=transports, test=fs_switch)
        assert result.returncode == 0, (result.stdout, result.stderr)

    assert not park.exists()
    assert not list(work.iterdir())
    record = json.loads((attempt_dir / "record.json").read_text(encoding="utf-8"))
    assert record["publication"]["method"] == ("park_link" if shape == "file" else "plain_rename")
    if finish.startswith("abandon"):
        assert record["status"] == "abandoned"
        if finish == "abandon-with-conflict":
            assert destination.read_bytes() == b"unrelated"
        else:
            assert not destination.exists()
        return

    assert record["phase"] == "cleaned"
    assert (attempt_dir / "receipt.json").is_file()
    assert list(destination.parent.iterdir()) == [destination]
    if shape == "file":
        assert destination.read_bytes() == source.read_bytes()
    else:
        assert snapshot(destination) == snapshot(source)


def test_plain_rename_abandon_leaves_foreign_directory(tmp_path):
    env, source, home, work, state, transports = _setup(tmp_path)
    destination = home / "incoming" / "copied"
    result = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="fs=no_cross_link,checkpoint=ep.intent_written",
    )
    assert result.returncode == 86, (result.stdout, result.stderr)
    (attempt_dir,) = (state / "attempts").iterdir()
    (receiver_work,) = work.iterdir()
    assert (receiver_work / "stage").is_dir()
    intent = json.loads((receiver_work / "intent.json").read_text(encoding="utf-8"))
    assert intent["method"] == "plain_rename"
    destination.mkdir()
    inode = destination.stat().st_ino

    abandoned = run_tool(
        ["cleanup", attempt_dir.name, "--abandon", "--reason", "test cleanup", "--json"],
        env=env,
        transports=transports,
    )

    assert abandoned.returncode == 0, (abandoned.stdout, abandoned.stderr)
    assert destination.is_dir() and destination.stat().st_ino == inode
    assert not list(destination.iterdir())
    assert not list(work.iterdir())


def test_site_check_reports_fallback_publication_methods(tmp_path):
    env, _source, _home, _work, _state, transports = _setup(tmp_path)
    checked = run_tool(
        ["site", "check", "workstation", "--json"], env=env, transports=transports, test="fs=no_cross_link"
    )
    assert checked.returncode == 0, (checked.stdout, checked.stderr)
    parent = next(item for item in _envelope(checked)["result"]["checks"] if item["name"] == "work.parents[0]")
    assert parent["ok"]
    assert "file publication=park_link" in parent["detail"]
    assert "directory publication=plain_rename" in parent["detail"]


@pytest.fixture
def endpoint_fault_cli(monkeypatch, capsys):
    """Send a fault-injected module to the normal local-process endpoint."""

    def configure(env, transports, module_name, fault):
        for name in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
            monkeypatch.setenv(name, env[name])
        endpoints = {
            key: transport.LocalProcessTransport(spec["python"], home=spec["home"], cwd=spec["cwd"])
            for key, spec in transports.items()
        }
        monkeypatch.setattr(transport, "_transport_override", lambda site, config: endpoints[site.key])
        endpoint_modules = remote.endpoint_modules

        def modules(package):
            sources = endpoint_modules(package)
            sources[module_name] += "\n" + fault
            return sources

        monkeypatch.setattr(remote, "endpoint_modules", modules)

        def invoke(*args):
            status = main([*map(str, args), "--json"])
            output = capsys.readouterr()
            return status, json.loads(output.out.splitlines()[-1])

        return invoke

    return configure


@pytest.mark.parametrize("route", ["direct", pytest.param("relay", marks=pytest.mark.rclone)])
def test_copy_retries_kept_work_directory(tmp_path, endpoint_fault_cli, route):
    if route == "direct":
        env, source, home, remote_work, state, transports = _setup(tmp_path)
        failed_work = remote_work
        role = "receiver"
    else:
        env, source, home, local_work, remote_work, relay, state, transports = _setup_relay(tmp_path)
        failed_work = local_work
        role = "sender"
    invoke = endpoint_fault_cli(
        env,
        transports,
        "workdir",
        f"""
original_remove = _remove_entry
def _remove_entry(parent_fd, name):
    if name == {("manifest.json" if route == "direct" else "payload")!r}:
        raise OSError(errno.EIO, "injected removal failure")
    return original_remove(parent_fd, name)
""",
    )
    destination = home / "incoming" / "copy"
    status, envelope = invoke("copy", source, f"cluster1:{destination}")

    assert status == 6, envelope
    assert envelope["error"]["code"] == "cleanup_pending"
    attempt = envelope["result"]["attempt"]
    assert envelope["error"]["fix"] == envelope["result"]["next"] == f"hopcopy cleanup {attempt}"
    assert envelope["result"]["cleanup"] == "pending"
    assert snapshot(destination) == snapshot(source)
    assert (failed_work / f"{attempt}.{role}.removing").is_dir()
    record = json.loads((state / "attempts" / attempt / "record.json").read_text(encoding="utf-8"))
    assert (
        next(item for item in record["owned"] if item["location"] == str(failed_work / f"{attempt}.{role}"))["state"]
        != "removed"
    )

    cleaned = run_tool(["cleanup", attempt, "--json"], env=env, transports=transports)

    assert cleaned.returncode == 0, cleaned.stdout
    assert _envelope(cleaned)["result"]["cleanup"] == "done"
    assert not list(remote_work.iterdir())
    assert not list((Path(env["HOME"]) / "work").iterdir())
    if route == "relay":
        assert not list(relay.backing.iterdir())
    assert len((state / "journal.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_no_space_during_large_direct_stream_is_refused_on_copy_and_resume(tmp_path, endpoint_fault_cli):
    env, source, home, _work, _state, transports = _setup(tmp_path)
    source = source / "large.bin"
    source.write_bytes(b"x" * (8 * 1024 * 1024))
    invoke = endpoint_fault_cli(
        env,
        transports,
        "archive",
        """
original_write = _write_stage_block
def _write_stage_block(output, block, stage):
    if output.tell() > 0:
        _stage_os_error(OSError(errno.ENOSPC, "injected full device"), stage)
    return original_write(output, block, stage)
""",
    )
    destination = home / "incoming" / "copy"
    status, envelope = invoke("copy", source, f"cluster1:{destination}")

    assert status == 3, envelope
    assert envelope["error"]["code"] == "no_space"
    attempt = envelope["result"]["attempt"]
    status, resumed = invoke("resume", attempt)
    assert status == 3, resumed
    assert resumed["error"]["code"] == "no_space"
    assert resumed["result"]["attempt"] == attempt
    assert not destination.exists()


def test_endpoint_internal_reply_uses_contract_code_and_keeps_message(tmp_path, endpoint_fault_cli):
    env, source, home, _work, _state, transports = _setup(tmp_path)
    invoke = endpoint_fault_cli(
        env,
        transports,
        "paths",
        """
def operand_facts(role, path, selection=None):
    raise RuntimeError("injected endpoint failure")
""",
    )

    status, envelope = invoke("copy", source, f"cluster1:{home}/incoming/copy", "--plan")

    assert status == 9, envelope
    assert envelope["error"]["code"] == "internal"
    assert envelope["error"]["message"] == "RuntimeError: injected endpoint failure"


@pytest.mark.parametrize("method", ["rename", "reserve", "link"])
def test_publish_refuses_parent_made_unwritable_after_planning_then_resumes(tmp_path, method):
    env, source, home, _work, state, transports = _setup(tmp_path)
    if method == "link":
        source = source / "private.txt"
    parent = home / "incoming"
    destination = parent / "copy"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test=f"checkpoint=ctl.verified_saved,publish_method={method}",
    )
    assert stopped.returncode == 86, stopped.stdout
    attempt_path = next((state / "attempts").iterdir())
    attempt = attempt_path.name

    parent.chmod(0o500)
    try:
        if os.access(parent, os.W_OK):
            pytest.skip("the current account can write a directory without write bits")
        refused = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
        assert refused.returncode == 3, refused.stdout
        assert _envelope(refused)["error"]["code"] == "destination_not_writable"
        record = json.loads((attempt_path / "record.json").read_text(encoding="utf-8"))
        assert record["publication"]["state"] == "not_published"
        assert not destination.exists()
    finally:
        parent.chmod(0o700)

    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
    assert resumed.returncode == 0, resumed.stdout
    assert _envelope(resumed)["result"]["outcome"] == "published"
    if method == "link":
        assert destination.read_bytes() == source.read_bytes()
    else:
        assert snapshot(destination) == snapshot(source)


def _start_published_without_receipt(tmp_path):
    env, source, home, work, state, transports = _setup(tmp_path)
    destination = home / "incoming" / "copy"
    proc = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ep.published_unreceipted",
    )
    assert proc.returncode == 86, proc.stderr
    attempt = next((state / "attempts").iterdir()).name
    return env, source, home, work, state, transports, destination, attempt


def test_lost_reply_after_publication_is_recognised(tmp_path):
    env, source, home, work, state, transports, destination, attempt = _start_published_without_receipt(tmp_path)
    inode = destination.stat().st_ino

    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)

    assert resumed.returncode == 0, resumed.stderr
    result = _envelope(resumed)["result"]
    assert result["outcome"] == "published"
    assert result["cleanup"] == "done"
    assert destination.stat().st_ino == inode
    assert snapshot(destination) == snapshot(source)
    assert not list(work.glob(attempt + ".*"))
    assert len((state / "journal.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_inspect_is_read_only_after_publication_without_receipt(tmp_path):
    env, _source, home, work, state, transports, destination, attempt = _start_published_without_receipt(tmp_path)
    destination_before = snapshot(destination)
    work_before = snapshot(work)
    state_before = snapshot(state)
    attempt_dir = state / "attempts" / attempt
    assert not (attempt_dir / "receipt.json").exists()

    inspected = run_tool(["inspect", attempt, "--json"], env=env, transports=transports)

    assert inspected.returncode == 0, inspected.stderr
    result = _envelope(inspected)["result"]
    assert result["publication"]["state"] == "published"
    assert result["next"] == f"hopcopy resume {attempt}"
    assert snapshot(destination) == destination_before
    assert snapshot(work) == work_before
    assert snapshot(state) == state_before
    assert not (attempt_dir / "receipt.json").exists()


def test_inspect_reports_reachable_destination_with_mismatched_identity(tmp_path):
    env, source, home, work, state, transports = _setup(tmp_path)
    destination = home / "incoming" / "copy"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.verified_saved",
    )
    assert stopped.returncode == 86, stopped.stdout
    attempt = next((state / "attempts").iterdir()).name
    write_site(env, "cluster1", user="somebody-else")
    before = snapshot(home), snapshot(state)

    inspected = run_tool(["inspect", attempt, "--json"], env=env, transports=transports)

    assert inspected.returncode == 0, inspected.stdout
    result = _envelope(inspected)["result"]
    observed = result["ends"]["destination"]
    assert observed["reachable"] is True
    assert observed["account"] == pwd.getpwuid(os.getuid()).pw_name
    assert observed["work"] == [{"path": str(work / f"{attempt}.receiver"), "present": None, "owned": None}]
    assert (snapshot(home), snapshot(state)) == before


@pytest.mark.rclone
def test_detached_sender_upload_blocks_abandonment(tmp_path, monkeypatch):
    env, source, home, local_work, remote_work, relay, state, transports = _setup_relay(tmp_path)
    monkeypatch.chdir("/")
    destination = home / "incoming" / "copy"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.upload_recorded",
    )
    assert stopped.returncode == 86, stopped.stdout
    attempt = next((state / "attempts").iterdir()).name
    sender = local_work / f"{attempt}.sender"
    relay_facts = {
        "rclone": relay.binary,
        "config": str(relay.config),
        "remote": "standin",
        "root": os.path.relpath(relay.backing, "/"),
        "require_encrypted_config": False,
    }
    ready, release = Event(), Event()
    upload = ops.relay.upload

    def hold_upload(*args, **kwargs):
        result = upload(*args, **kwargs)
        ready.set()
        assert release.wait(20), "test did not release the relay upload"
        return result

    monkeypatch.setattr(ops.relay, "upload", hold_upload)
    abandon = ["cleanup", attempt, "--abandon", "--reason", "cancel", "--json"]
    upload_args = {
        "relay": relay_facts,
        "work_dir": str(sender),
        "prefix": attempt,
        "name": "payload",
        "local": str(sender / "payload"),
    }
    context = SimpleNamespace(hello={}, checkpoint=lambda _: None)
    with ThreadPoolExecutor(max_workers=1) as executor:
        uploading = executor.submit(ops.relay_upload, upload_args, context)
        try:
            assert ready.wait(10), "sender did not reach its upload gate"
            assert (relay.backing / attempt / "payload").is_file()
            before = snapshot(local_work), snapshot(remote_work), snapshot(relay.backing), snapshot(state)

            busy = run_tool(abandon, env=env, transports=transports)

            assert busy.returncode == 3, busy.stdout
            assert _envelope(busy)["error"]["code"] == "busy"
            assert (snapshot(local_work), snapshot(remote_work), snapshot(relay.backing), snapshot(state)) == before
            assert not destination.exists()
        finally:
            release.set()
        assert uploading.result(timeout=10) == {"outcome": "uploaded"}

    abandoned = run_tool(abandon, env=env, transports=transports)
    assert abandoned.returncode == 0, abandoned.stdout
    assert _envelope(abandoned)["result"]["abandoned"] is True
    assert not list(local_work.iterdir())
    assert not list(remote_work.iterdir())
    assert not list(relay.backing.iterdir())


def test_relay_inspect_does_not_change_either_end_relay_or_state(tmp_path):
    env, source, home, local_work, remote_work, relay, state, transports = _setup_relay(tmp_path)
    destination = home / "incoming" / "copy"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ep.published_unreceipted",
    )
    assert stopped.returncode == 86
    attempt = next((state / "attempts").iterdir()).name
    before = (snapshot(local_work), snapshot(remote_work), snapshot(relay.backing), snapshot(state))

    inspected = run_tool(["inspect", attempt, "--json"], env=env, transports=transports)

    after = (snapshot(local_work), snapshot(remote_work), snapshot(relay.backing), snapshot(state))
    assert inspected.returncode == 0, inspected.stderr
    result = _envelope(inspected)["result"]
    assert result["publication"]["state"] == "published"
    assert len(result["relay_objects"]) == 2
    present_by_name = {item["object"].rsplit("/", 1)[-1]: item["present"] for item in result["relay_objects"]}
    assert present_by_name == {"nonce": False, "payload": True}
    assert result["next"] == f"hopcopy resume {attempt}"
    assert before == after


def test_cleanup_retries_published_relay_objects_and_keeps_unrelated_objects(tmp_path):
    env, source, home, local_work, remote_work, relay, state, transports = _setup_relay(tmp_path)
    marker = tmp_path / "delete-failed-once"
    wrapper = tmp_path / "rclone-fail-delete-once"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import os, subprocess, sys\n"
        "args = sys.argv[1:]\n"
        f"marker = {str(marker)!r}\n"
        "if 'deletefile' in args and args[-1].endswith('/payload') and not os.path.exists(marker):\n"
        "    open(marker, 'w').close()\n"
        "    raise SystemExit(1)\n"
        "result = subprocess.run([os.environ['HOPCOPY_REAL_RCLONE'], *args], check=False)\n"
        "raise SystemExit(result.returncode)\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    env["HOPCOPY_REAL_RCLONE"] = relay.binary
    local_site = Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "sites" / "workstation.toml"
    local_site.write_text(local_site.read_text(encoding="utf-8").replace(relay.binary, str(wrapper)), encoding="utf-8")
    destination = home / "incoming" / "copy"
    copied = run_tool(["copy", str(source), f"cluster1:{destination}", "--json"], env=env, transports=transports)
    assert copied.returncode == 6
    first_result = _envelope(copied)["result"]
    attempt = first_result["attempt"]
    unrelated = relay.backing / "other-attempt" / "payload"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_bytes(b"keep")

    refused_abandon = run_tool(
        ["cleanup", attempt, "--abandon", "--reason", "cancel", "--json"], env=env, transports=transports
    )
    assert refused_abandon.returncode == 3
    assert _envelope(refused_abandon)["error"]["code"] == "already_published"
    shutil.rmtree(destination)

    cleaned = run_tool(["cleanup", attempt, "--json"], env=env, transports=transports)

    assert cleaned.returncode == 0, cleaned.stderr
    result = _envelope(cleaned)["result"]
    assert result["cleanup"] == "done"
    record = json.loads((state / "attempts" / attempt / "record.json").read_text(encoding="utf-8"))
    assert record["publication"]["state"] == "published"
    assert record["phase"] == "cleaned"
    assert unrelated.read_bytes() == b"keep"
    assert not (relay.backing / attempt / "payload").exists()
    assert not list(local_work.glob(attempt + ".*"))
    assert not list(remote_work.glob(attempt + ".*"))


def test_abandon_refuses_publication_found_by_reconciliation(tmp_path):
    env, source, home, work, state, transports = _setup(tmp_path)
    destination = home / "incoming" / "copy"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ep.published_unreceipted",
    )
    assert stopped.returncode == 86
    attempt = next((state / "attempts").iterdir()).name
    destination_before = snapshot(destination)
    attempt_work = next(work.glob(attempt + ".receiver"))

    abandoned = run_tool(
        ["cleanup", attempt, "--abandon", "--reason", "cancel", "--json"], env=env, transports=transports
    )

    assert abandoned.returncode == 3
    envelope = _envelope(abandoned)
    assert envelope["error"]["code"] == "already_published"
    assert envelope["error"]["fix"] == f"hopcopy cleanup {attempt}"
    record = json.loads((state / "attempts" / attempt / "record.json").read_text(encoding="utf-8"))
    assert record["publication"]["state"] == "published"
    assert record["publication"]["receipt"] is not None
    assert snapshot(destination) == destination_before
    assert attempt_work.is_dir()


def test_abandon_uncertain_publication_deletes_nothing(tmp_path):
    env, source, home, local_work, remote_work, relay, state, transports = _setup_relay(tmp_path)
    destination = home / "incoming" / "copy"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ep.published_unreceipted",
    )
    assert stopped.returncode == 86
    attempt = next((state / "attempts").iterdir()).name
    destination.rename(home / "incoming" / "moved")
    destination.mkdir()
    (destination / "keep").write_text("keep", encoding="utf-8")
    before = (snapshot(local_work), snapshot(remote_work), snapshot(relay.backing))

    abandoned = run_tool(
        ["cleanup", attempt, "--abandon", "--reason", "cancel", "--json"], env=env, transports=transports
    )

    assert abandoned.returncode == 5
    assert _envelope(abandoned)["error"]["code"] == "publication_uncertain"
    assert before == (snapshot(local_work), snapshot(remote_work), snapshot(relay.backing))
    assert (destination / "keep").read_text(encoding="utf-8") == "keep"


def test_abandon_removes_nonce_after_upload_reply_is_lost(tmp_path):
    env, source, home, local_work, remote_work, relay, state, transports = _setup_relay(tmp_path)
    wrapper = tmp_path / "rclone-drop-nonce-reply"
    delete_marker = tmp_path / "delete-failed-once"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import os, subprocess, sys\n"
        "args = sys.argv[1:]\n"
        f"marker = {str(delete_marker)!r}\n"
        "if 'deletefile' in args and args[-1].endswith('/nonce') and not os.path.exists(marker):\n"
        "    open(marker, 'w').close()\n"
        "    raise SystemExit(1)\n"
        "result = subprocess.run([os.environ['HOPCOPY_REAL_RCLONE'], *args], check=False)\n"
        "if len(args) >= 3 and args[-3] == 'copyto' and args[-1].endswith('/nonce') and result.returncode == 0:\n"
        "    raise SystemExit(1)\n"
        "raise SystemExit(result.returncode)\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    env["HOPCOPY_REAL_RCLONE"] = relay.binary
    local_site = Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "sites" / "workstation.toml"
    local_site.write_text(local_site.read_text(encoding="utf-8").replace(relay.binary, str(wrapper)), encoding="utf-8")
    destination = home / "incoming" / "copy"
    copied = run_tool(["copy", str(source), f"cluster1:{destination}", "--json"], env=env, transports=transports)
    assert copied.returncode == 4, copied.stderr
    attempt = _envelope(copied)["result"]["attempt"]
    assert any(path.is_file() for path in relay.backing.rglob("nonce")), copied.stdout

    first_cleanup = run_tool(
        ["cleanup", attempt, "--abandon", "--reason", "lost reply", "--json"], env=env, transports=transports
    )
    assert first_cleanup.returncode == 6
    assert _envelope(first_cleanup)["error"]["code"] == "cleanup_pending"
    assert any(path.is_file() for path in relay.backing.rglob("nonce"))
    assert list(local_work.glob(attempt + ".*"))
    assert list(remote_work.glob(attempt + ".*"))

    abandoned = run_tool(
        ["cleanup", attempt, "--abandon", "--reason", "lost reply", "--json"], env=env, transports=transports
    )

    assert abandoned.returncode == 0, abandoned.stderr
    assert _envelope(abandoned)["result"]["abandoned"] is True
    assert not any(path.is_file() for path in relay.backing.rglob("nonce"))
    assert not list(local_work.glob(attempt + ".*"))
    assert not list(remote_work.glob(attempt + ".*"))


def test_resume_rechecks_current_site_identity(tmp_path):
    env, source, home, _work, state, transports = _setup(tmp_path)
    destination = home / "incoming" / "copy"
    interrupted = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.work_recorded",
    )
    assert interrupted.returncode == 86
    attempt = next((state / "attempts").iterdir()).name
    site = Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "sites" / "cluster1.toml"
    site.write_text(
        site.read_text(encoding="utf-8").replace(
            f'user = "{pwd.getpwuid(os.getuid()).pw_name}"', 'user = "somebody-else"'
        ),
        encoding="utf-8",
    )

    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)

    assert resumed.returncode == 3
    envelope = _envelope(resumed)
    assert envelope["error"]["code"] == "identity_mismatch"
    assert envelope["result"]["attempt"] == attempt


def test_resume_after_unreachable_site_reuses_saved_attempt(tmp_path):
    env, source, home, _work, state, transports = _setup(tmp_path)
    destination = home / "incoming" / "copy"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.work_recorded",
    )
    assert stopped.returncode == 86
    attempt = next((state / "attempts").iterdir()).name
    unavailable = {**transports, "cluster1": {**transports["cluster1"], "python": "/missing/interpreter"}}

    failed_resume = run_tool(["resume", attempt, "--json"], env=env, transports=unavailable)

    assert failed_resume.returncode == 4
    error = _envelope(failed_resume)
    assert error["error"]["code"] in ("unreachable", "interpreter_missing")
    assert error["result"]["attempt"] == attempt
    recovered = run_tool(["resume", attempt, "--json"], env=env, transports=transports)

    assert recovered.returncode == 0, recovered.stderr
    assert _envelope(recovered)["result"]["outcome"] == "published"
    assert snapshot(destination) == snapshot(source)


@pytest.mark.rclone
@pytest.mark.parametrize("route", ["relay", "direct"])
def test_resume_retries_failed_receiver_work_placement(tmp_path, route):
    env, source, home, _local_work, remote_work, _relay, state, transports = _setup_relay(tmp_path)
    destination = home / "incoming" / "copy"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.attempt_saved",
    )
    assert stopped.returncode == 86, (stopped.stdout, stopped.stderr)
    (attempt_dir,) = (state / "attempts").iterdir()
    resume_args = ["resume", attempt_dir.name, "--json"]
    site = Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "sites" / "cluster1.toml"
    original = site.read_text(encoding="utf-8")
    if route == "direct":
        site.write_text(original + '\n[relay.credential]\ncommand = ["false"]\ntimeout_seconds = 2\n', encoding="utf-8")
        unavailable = run_tool(resume_args, env=env, transports=transports)
        assert unavailable.returncode == 4
        assert _envelope(unavailable)["error"]["code"] == "credential_unavailable"
        resume_args.append("--direct")

    blocked = tmp_path / "not-a-directory"
    blocked.touch()
    site.write_text(
        original.replace(f"parents = {json.dumps([str(remote_work)])}", f"parents = {json.dumps([str(blocked)])}"),
        encoding="utf-8",
    )
    failed = run_tool(resume_args, env=env, transports=transports)
    assert failed.returncode == 3, (failed.stdout, failed.stderr)
    assert _envelope(failed)["error"]["code"] == "no_work_place"
    failed_record = json.loads((attempt_dir / "record.json").read_text(encoding="utf-8"))

    site.write_text(original, encoding="utf-8")
    recovered = run_tool(resume_args, env=env, transports=transports)

    assert recovered.returncode == 0, (recovered.stdout, recovered.stderr)
    result = _envelope(recovered)["result"]
    assert result["outcome"] == "published"
    assert result["route"] == route
    assert failed_record["owned"] == []
    assert failed_record["route"]["current"] == "relay"
    assert snapshot(destination) == snapshot(source)


@pytest.mark.parametrize("mode", ["cli", "mcp-started", "mcp-finished"])
def test_resume_retries_closed_unowned_credential_failure_from_route_start(tmp_path, monkeypatch, mode):
    env, source, home, _local_work, _remote_work, _relay, state, transports = _setup_relay(tmp_path)
    bad_credential = tmp_path / "bad-credential"
    bad_credential.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    bad_credential.chmod(0o700)
    site = Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "sites" / "cluster1.toml"
    site.write_text(
        site.read_text(encoding="utf-8")
        + f'\n[relay.credential]\ncommand = ["{bad_credential}"]\ntimeout_seconds = 2\n',
        encoding="utf-8",
    )
    destination = home / "incoming" / "copy"
    failed = run_tool(["copy", str(source), f"cluster1:{destination}", "--json"], env=env, transports=transports)
    assert failed.returncode == 4
    attempt = _envelope(failed)["result"]["attempt"]
    attempt_record = state / "attempts" / attempt / "record.json"
    failed_record = json.loads(attempt_record.read_text(encoding="utf-8"))
    assert failed_record["status"] == "closed"
    assert failed_record["owned"] == []

    if mode != "cli":
        for key in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
            monkeypatch.setenv(key, env[key])
        children = []

        def start_child(child_attempt, state_dir, result, *, direct):
            assert (child_attempt, state_dir, direct) == (attempt, state, True)
            child = run_tool(["resume", child_attempt, "--direct", "--json"], env=env, transports=transports)
            children.append(child)
            if mode == "mcp-finished":
                return _envelope(child)["result"]
            return None

        monkeypatch.setattr(detach, "_start_child", start_child)
        content = _call_tool({"name": "resume_transfer", "arguments": {"attempt": attempt, "direct": True}})
        response = content["structuredContent"]
        assert response["ok"] is True, response
        (resumed,) = children
        assert _envelope(resumed)["result"]["route"] == "direct"
        if mode == "mcp-finished":
            assert response["result"] == _envelope(resumed)["result"]
        else:
            assert response["result"]["detached"] is True
    else:
        site.write_text(site.read_text(encoding="utf-8").split("\n[relay.credential]")[0] + "\n", encoding="utf-8")
        resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)

    assert resumed.returncode == 0, resumed.stderr
    assert _envelope(resumed)["result"]["outcome"] == "published"
    assert snapshot(destination) == snapshot(source)


@pytest.mark.parametrize("mode", ["copy", "resume"])
def test_direct_fallback_after_lost_relay_download_reply_cleans_uploaded_object(tmp_path, mode):
    env, source, home, local_work, remote_work, relay, state, transports = _setup_relay(tmp_path)
    wrapper = tmp_path / "rclone-drop-download-reply"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import os, subprocess, sys\n"
        "args = sys.argv[1:]\n"
        "index = args.index('copyto') if 'copyto' in args else -1\n"
        "result = subprocess.run([os.environ['HOPCOPY_REAL_RCLONE'], *args], check=False)\n"
        "if index >= 0 and args[index + 1].startswith('standin:') and args[index + 1].endswith('/payload'):\n"
        "    raise SystemExit(1)\n"
        "raise SystemExit(result.returncode)\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    env["HOPCOPY_REAL_RCLONE"] = relay.binary
    remote_site = Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "sites" / "cluster1.toml"
    remote_site.write_text(
        remote_site.read_text(encoding="utf-8").replace(relay.binary, str(wrapper)), encoding="utf-8"
    )
    destination = home / "incoming" / "copy"
    copy_args = ["copy", str(source), f"cluster1:{destination}", "--json"]
    if mode == "resume":
        stopped = run_tool(
            [*copy_args, "--detach"], env=env, transports=transports, test="checkpoint=ctl.attempt_saved"
        )
        assert stopped.returncode == 86
        attempt = next((state / "attempts").iterdir()).name
        failed_run = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
    else:
        failed_run = run_tool(copy_args, env=env, transports=transports)
    assert failed_run.returncode == 4
    failed = _envelope(failed_run)
    attempt = failed["result"]["attempt"]
    record = json.loads((state / "attempts" / attempt / "record.json").read_text(encoding="utf-8"))
    assert [(error["code"], error["phase"], error["side"]) for error in record["errors"]] == [
        ("relay_unavailable", "packed", "cluster1")
    ]
    assert failed["result"]["next"] == f"hopcopy resume {attempt} --direct"
    assert any(path.is_file() for path in relay.backing.rglob("payload"))

    resumed = run_tool(["resume", attempt, "--direct", "--json"], env=env, transports=transports)

    assert resumed.returncode == 0, resumed.stderr
    result = _envelope(resumed)["result"]
    assert result["route"] == "direct"
    assert result["cleanup"] == "done"
    assert snapshot(destination) == snapshot(source)
    assert not any(relay.backing.rglob("payload"))
    assert not list(local_work.glob(attempt + ".*"))
    assert not list(remote_work.glob(attempt + ".*"))


def test_resume_accepts_another_host_matching_frozen_pattern(tmp_path):
    env, source, home, _work, state, transports = _setup(tmp_path)
    host_file = tmp_path / "reported-host"
    host_file.write_text("node-a.cluster1\n", encoding="utf-8")
    command_dir = tmp_path / "bin"
    command_dir.mkdir()
    hostname = command_dir / "hostname"
    hostname.write_text(f"#!/bin/sh\ncat {host_file}\n", encoding="utf-8")
    hostname.chmod(0o700)
    env["PATH"] = str(command_dir) + os.pathsep + env["PATH"]
    site = Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "sites" / "cluster1.toml"
    site.write_text(
        site.read_text(encoding="utf-8").replace('hostnames = ["*"]', 'hostnames = ["node-*.cluster1"]'),
        encoding="utf-8",
    )
    destination = home / "incoming" / "copy"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.work_recorded",
    )
    assert stopped.returncode == 86
    attempt = next((state / "attempts").iterdir()).name
    host_file.write_text("node-b.cluster1\n", encoding="utf-8")

    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)

    assert resumed.returncode == 0, resumed.stderr
    assert _envelope(resumed)["result"]["outcome"] == "published"


def test_cleanup_abandon_requires_reason_and_preserves_open_attempt(tmp_path):
    env, source, home, _work, state, transports = _setup(tmp_path)
    destination = home / "incoming" / "copy"
    interrupted = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.work_recorded",
    )
    assert interrupted.returncode == 86
    attempt = next((state / "attempts").iterdir()).name
    no_reason = run_tool(["cleanup", attempt, "--abandon", "--json"], env=env, transports=transports)
    assert no_reason.returncode == 2
    assert _envelope(no_reason)["error"]["code"] == "usage"

    abandoned = run_tool(
        ["cleanup", attempt, "--abandon", "--reason", "cancelled", "--json"],
        env=env,
        transports=transports,
    )

    assert abandoned.returncode == 0, abandoned.stderr
    result = _envelope(abandoned)["result"]
    assert result["abandoned"] is True
    assert result["cleanup"] == "done"
    assert (
        json.loads((state / "attempts" / attempt / "record.json").read_text(encoding="utf-8"))["status"] == "abandoned"
    )


def test_abandoned_attempt_refuses_stale_resume_and_request_replay(tmp_path):
    env, source, home, _work, state, transports = _setup(tmp_path)
    destination = home / "incoming" / "copy"
    copy_args = ["copy", str(source), f"cluster1:{destination}", "--request-id", "abandoned", "--json"]
    stopped = run_tool(copy_args, env=env, transports=transports, test="checkpoint=ctl.attempt_saved")
    assert stopped.returncode == 86
    attempt = next((state / "attempts").iterdir()).name
    abandoned = run_tool(
        ["cleanup", attempt, "--abandon", "--reason", "cancelled", "--json"], env=env, transports=transports
    )
    assert abandoned.returncode == 0, abandoned.stderr
    record_path = state / "attempts" / attempt / "record.json"
    before = record_path.read_bytes()

    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
    replay = run_tool(copy_args, env=env, transports=transports)
    assert resumed.returncode == replay.returncode == 3
    assert _envelope(resumed) == _envelope(replay)
    refusal = _envelope(resumed)
    assert refusal["error"]["code"] == "attempt_abandoned"
    assert refusal["error"]["fix"] == refusal["result"]["next"] == f"hopcopy show {attempt}"
    assert record_path.read_bytes() == before
    assert not destination.exists()


@pytest.mark.parametrize("route", ["direct", pytest.param("relay", marks=pytest.mark.rclone)])
def test_resume_replaces_a_stage_with_populated_read_only_directory(tmp_path, route):
    if route == "relay":
        env, source, home, _local_work, work, _relay, state, transports = _setup_relay(tmp_path)
    else:
        env, source, home, work, state, transports = _setup(tmp_path)
    nested = source / "nested"
    nested.chmod(0o555)
    destination = home / "incoming" / "copy"
    attempt = None
    try:
        stopped = run_tool(
            ["copy", str(source), f"cluster1:{destination}", "--json"],
            env=env,
            transports=transports,
            test="checkpoint=ctl.transferred_saved",
        )
        assert stopped.returncode == 86, stopped.stderr
        attempt = next((state / "attempts").iterdir()).name
        stage_nested = work / f"{attempt}.receiver" / "stage" / "nested"
        assert stage_nested.stat().st_mode & 0o777 == 0o555

        resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)

        assert resumed.returncode == 0, (resumed.stdout, resumed.stderr)
        assert _envelope(resumed)["result"]["route"] == route
        assert snapshot(destination) == snapshot(source)
    finally:
        for directory in (nested, destination / "nested", work / f"{attempt}.receiver" / "stage" / "nested"):
            if directory.is_dir():
                directory.chmod(0o755)


@pytest.mark.parametrize(
    ("checkpoint", "order"),
    [
        ("ctl.published_saved", ("cleanup", "resume")),
        ("ctl.cleaned_saved", ("cleanup", "resume")),
        ("ctl.cleaned_saved", ("resume", "cleanup")),
        ("ctl.cleaned_saved", ("mcp_resume", "cleanup")),
    ],
)
def test_terminal_cleanup_and_resume_backfill_one_journal_outcome(tmp_path, monkeypatch, checkpoint, order):
    env, source, home, _work, state, transports = _setup(tmp_path)
    destination = home / "incoming" / "copy"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test=f"checkpoint={checkpoint}",
    )
    assert stopped.returncode == 86
    attempt = next((state / "attempts").iterdir()).name
    journal = state / "journal.jsonl"
    assert not journal.exists()

    for command in order * 2:
        if command == "mcp_resume":
            for key in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
                monkeypatch.setenv(key, env[key])
            content = _call_tool({"name": "resume_transfer", "arguments": {"attempt": attempt}})
            response = content["structuredContent"]
            assert response["ok"] is True, response
            assert response["result"]["detached"] is False
            assert response["result"]["outcome"] == "published"
        else:
            result = run_tool([command, attempt, "--json"], env=env, transports=transports)
            assert result.returncode == 0, (result.stdout, result.stderr)
        entries = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        assert [(entry["attempt"], entry["outcome"]) for entry in entries] == [(attempt, "published")]
    assert snapshot(destination) == snapshot(source)


def test_resume_twice_returns_the_original_copy_result(tmp_path):
    env, source, home, _work, _state, transports = _setup(tmp_path)
    destination = home / "incoming" / "copy"
    copied = run_tool(["copy", str(source), f"cluster1:{destination}", "--json"], env=env, transports=transports)
    assert copied.returncode == 0
    original = _envelope(copied)["result"]

    first = run_tool(["resume", original["attempt"], "--json"], env=env, transports=transports)
    second = run_tool(["resume", original["attempt"], "--json"], env=env, transports=transports)

    assert first.returncode == second.returncode == 0
    assert _envelope(first)["result"] == _envelope(second)["result"] == original


@pytest.mark.parametrize(
    ("checkpoint", "single_file"),
    [
        ("ctl.attempt_saved", False),
        ("ctl.work_recorded", False),
        ("ctl.work_created", False),
        ("ep.pack_partial", False),
        ("ctl.transfer_done", False),
        ("ctl.transferred_saved", False),
        ("ep.unpack_partial", False),
        ("ep.file_partial", True),
        ("ctl.verified_done", False),
        ("ctl.verified_saved", False),
        ("ep.intent_written", False),
        ("ep.published_unreceipted", False),
        ("ep.receipt_written", False),
        ("ctl.published_done", False),
        ("ctl.published_saved", False),
        ("ctl.cleaned_done", False),
        ("ctl.cleaned_saved", False),
    ],
)
def test_direct_resume_settles_each_recovery_checkpoint(tmp_path, checkpoint, single_file):
    env, source, home, work, state, transports = _setup(tmp_path)
    if single_file:
        source = source / "private.txt"
    destination = home / "incoming" / "copy"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test=f"checkpoint={checkpoint}",
    )
    assert stopped.returncode == 86, (checkpoint, stopped.stderr)
    attempt = next((state / "attempts").iterdir()).name

    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)

    assert resumed.returncode == 0, (checkpoint, resumed.stdout, resumed.stderr)
    result = _envelope(resumed)["result"]
    assert result["outcome"] == "published"
    assert result["cleanup"] == "done"
    if single_file:
        assert destination.read_bytes() == source.read_bytes()
    else:
        assert snapshot(destination) == snapshot(source)
    assert not list(work.glob(attempt + ".*"))
    assert not list((Path(env["HOME"]) / "work").glob(attempt + ".*"))


@pytest.mark.parametrize(
    "checkpoint",
    [
        "ctl.attempt_saved",
        "ctl.credentials_saved",
        "ctl.work_recorded",
        "ctl.work_created",
        "ctl.packed_done",
        "ctl.packed_saved",
        "ctl.check_recorded",
        "ctl.check_done",
        "ctl.upload_recorded",
        "ctl.upload_done",
        "ctl.transfer_done",
        "ctl.transferred_saved",
        "ctl.verified_done",
        "ctl.verified_saved",
        "ep.intent_written",
        "ep.published_unreceipted",
        "ep.receipt_written",
        "ctl.published_done",
        "ctl.published_saved",
        "ctl.relay_deleted",
        "ctl.cleaned_done",
        "ctl.cleaned_saved",
    ],
)
def test_relay_resume_settles_each_recovery_checkpoint(tmp_path, checkpoint):
    env, source, home, local_work, remote_work, relay, state, transports = _setup_relay(tmp_path)
    destination = home / "incoming" / "copy"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test=f"checkpoint={checkpoint}",
        timeout=60,
    )
    assert stopped.returncode == 86, (checkpoint, stopped.stdout, stopped.stderr)
    attempt = next((state / "attempts").iterdir()).name

    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports, timeout=60)

    assert resumed.returncode == 0, (checkpoint, resumed.stdout, resumed.stderr)
    result = _envelope(resumed)["result"]
    assert result["outcome"] == "published"
    assert result["cleanup"] == "done"
    assert snapshot(destination) == snapshot(source)
    assert not list(local_work.glob(attempt + ".*"))
    assert not list(remote_work.glob(attempt + ".*"))
    assert not any(relay.backing.rglob("payload"))


@pytest.mark.parametrize(
    "checkpoint", ["ep.pack_partial", "ep.upload_partial", "ep.download_partial", "ep.unpack_partial"]
)
def test_relay_resume_settles_each_partial_transfer_checkpoint(tmp_path, checkpoint):
    env, source, home, local_work, remote_work, relay, state, transports = _setup_relay(tmp_path)
    (source / "large.bin").write_bytes(os.urandom(2 * 1024 * 1024))
    for site_key in ("workstation", "cluster1"):
        site = Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "sites" / f"{site_key}.toml"
        site.write_text(
            site.read_text(encoding="utf-8").replace("args = []", 'args = ["--bwlimit", "512k"]'), encoding="utf-8"
        )
    destination = home / "incoming" / "copy"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--yes-large", "--json"],
        env=env,
        transports=transports,
        test=f"checkpoint={checkpoint}",
        timeout=90,
    )
    assert stopped.returncode == 86, (checkpoint, stopped.stdout, stopped.stderr)
    attempt = next((state / "attempts").iterdir()).name

    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports, timeout=90)

    assert resumed.returncode == 0, (checkpoint, resumed.stdout, resumed.stderr)
    assert _envelope(resumed)["result"]["cleanup"] == "done"
    assert snapshot(destination) == snapshot(source)
    assert not list(local_work.glob(attempt + ".*"))
    assert not list(remote_work.glob(attempt + ".*"))
    assert not any(relay.backing.rglob("payload"))


def test_resume_refuses_uncertain_replaced_destination_without_deleting(tmp_path):
    env, _source, home, work, _state, transports, destination, attempt = _start_published_without_receipt(tmp_path)
    destination.rename(home / "incoming" / "moved")
    destination.mkdir()
    (destination / "keep").write_text("someone else's file", encoding="utf-8")
    endpoint_before = snapshot(home)
    work_before = snapshot(work)

    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)

    assert resumed.returncode == 5
    envelope = _envelope(resumed)
    assert envelope["error"]["code"] == "publication_uncertain"
    assert envelope["error"]["fix"] == f"hopcopy inspect {attempt}"
    assert envelope["result"]["attempt"] == attempt
    assert envelope["result"]["next"] == f"hopcopy inspect {attempt}"
    assert (destination / "keep").read_text(encoding="utf-8") == "someone else's file"
    assert snapshot(home) == endpoint_before
    assert snapshot(work) == work_before


def test_resume_reports_destination_conflict_before_publication(tmp_path):
    env, source, home, _work, state, transports = _setup(tmp_path)
    destination = home / "incoming" / "copy"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.verified_saved",
    )
    assert stopped.returncode == 86
    attempt = next((state / "attempts").iterdir()).name
    destination.mkdir()
    (destination / "keep").write_text("keep", encoding="utf-8")

    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)

    assert resumed.returncode == 3
    envelope = _envelope(resumed)
    assert envelope["error"]["code"] == "destination_exists"
    assert envelope["result"]["attempt"] == attempt
    assert (destination / "keep").read_text(encoding="utf-8") == "keep"


def test_attempt_lock_and_endpoint_work_lock_return_busy_exit_three(tmp_path):
    env, source, home, _work, state, transports = _setup(tmp_path)
    destination = home / "incoming" / "copy"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.transferred_saved",
    )
    assert stopped.returncode == 86
    attempt = next((state / "attempts").iterdir()).name
    work_dir = next((home / "work").glob(attempt + ".receiver"))
    attempt_lock = state / "attempts" / attempt / "lock"
    with attempt_lock.open("r+") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        busy = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
        assert busy.returncode == 3
        assert _envelope(busy)["error"]["code"] == "busy"
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)
    operation_lock = work_dir / ".op.lock"
    with operation_lock.open("r+") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        busy = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
        assert busy.returncode == 3
        assert _envelope(busy)["error"]["code"] == "busy"
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def test_attempt_lookup_and_record_schema_errors_use_contract_exits(tmp_path):
    env, source, home, _work, state, transports = _setup(tmp_path)
    missing = run_tool(["resume", "20261206T120000Z-00000000", "--json"], env=env, transports=transports)
    assert missing.returncode == 2
    assert _envelope(missing)["error"]["code"] == "attempt_not_found"

    stopped = run_tool(
        ["copy", str(source), f"cluster1:{home}/incoming/copy", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.work_recorded",
    )
    assert stopped.returncode == 86
    attempt = next((state / "attempts").iterdir()).name
    record_path = state / "attempts" / attempt / "record.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["schema"] = 2
    record_path.write_text(json.dumps(record), encoding="utf-8")

    unsupported = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
    assert unsupported.returncode == 3
    envelope = _envelope(unsupported)
    assert envelope["error"]["code"] == "record_unsupported"
    assert envelope["result"]["attempt"] == attempt

    cleanup_unsupported = run_tool(["cleanup", attempt, "--json"], env=env, transports=transports)
    assert cleanup_unsupported.returncode == 3
    cleanup_envelope = _envelope(cleanup_unsupported)
    assert cleanup_envelope["error"]["code"] == "record_unsupported"
    assert cleanup_envelope["result"]["attempt"] == attempt
    assert cleanup_envelope["result"]["abandoned"] is False


def test_resume_reloads_mutable_record_after_acquiring_lock(tmp_path, monkeypatch):
    env, source, home, _work, state, transports = _setup(tmp_path)
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{home}/incoming/copy", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.work_recorded",
    )
    assert stopped.returncode == 86
    attempt = next((state / "attempts").iterdir()).name
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(name, env[name])
    from hopcopy import recovery
    from hopcopy.common.output import ToolError
    from hopcopy.records import load_record, save_record

    original_lock = recovery.attempt_lock

    @contextmanager
    def change_record_after_lock(attempt_directory):
        with original_lock(attempt_directory):
            record = load_record(attempt, state)
            record["workstation"] = "another-workstation"
            save_record(record, state)
            yield

    monkeypatch.setattr(recovery, "attempt_lock", change_record_after_lock)
    with pytest.raises(ToolError) as raised:
        recovery.resume(attempt)

    assert raised.value.code == "not_owner"
    assert raised.value.result["attempt"] == attempt
