# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import errno
import fcntl
import json
import os
import pwd
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import hopcopy.endpoint as endpoint_package
from hopcopy.common.session import Session, endpoint_modules
from hopcopy.common.transport import InProcessTransport, LocalProcessTransport
from hopcopy.endpoint import ops, workdir
from hopcopy.endpoint.server import OpError
from support.py38 import find_python38

ATTEMPT = "20261205T120000Z-abcdef01"


def _create(parent, role="receiver", attempt=ATTEMPT):
    return Path(workdir.work_create(str(parent), attempt, role))


def _marker(path, attempt=ATTEMPT, role="receiver"):
    payload = json.dumps({"schema": 1, "attempt": attempt, "role": role}, separators=(",", ":"))
    (path / ".hopcopy-owner").write_text(payload + "\n", encoding="utf-8")


def _space_facts(device, free_bytes=10_000, free_inodes=10_000, known=True):
    return {"device": device, "free_bytes": free_bytes, "free_inodes": free_inodes, "known": known}


def test_workdir_layout_and_operation_lock(tmp_path):
    work = _create(tmp_path / "new-parent")
    assert work.name == f"{ATTEMPT}.receiver"
    assert work.stat().st_mode & 0o777 == 0o700
    assert (work / ".hopcopy-owner").read_text(encoding="utf-8") == (
        f'{{"schema":1,"attempt":"{ATTEMPT}","role":"receiver"}}\n'
    )
    assert json.loads((work / ".hopcopy-owner").read_text(encoding="utf-8")) == {
        "schema": 1,
        "attempt": ATTEMPT,
        "role": "receiver",
    }
    assert (work / ".op.lock").is_file()
    with workdir.operation_lock(str(work)):
        with pytest.raises(OpError) as raised:
            with workdir.operation_lock(str(work)):
                pass
    assert raised.value.code == "busy"


def test_scratch_removal_hides_directory_under_lock_then_deletes_after_release(tmp_path, monkeypatch):
    work = _create(tmp_path, role="sender")
    (work / "payload").write_bytes(b"payload")
    tombstone = Path(str(work) + ".removing")
    actual_rename = workdir.rename_noreplace
    actual_remove = workdir._remove_tombstone_contents
    events = []

    def rename_under_lock(source, target):
        with open(Path(source) / ".op.lock", "r+b") as contender:
            with pytest.raises(BlockingIOError):
                fcntl.flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        events.append("rename")
        actual_rename(source, target)

    def remove_after_release(path, attempt, role, checkpoint):
        assert not work.exists()
        assert Path(path) == tombstone
        with open(Path(path) / ".op.lock", "r+b") as contender:
            fcntl.flock(contender.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(contender.fileno(), fcntl.LOCK_UN)
        events.append("delete")
        actual_remove(path, attempt, role, checkpoint)

    monkeypatch.setattr(workdir, "rename_noreplace", rename_under_lock)
    monkeypatch.setattr(workdir, "_remove_tombstone_contents", remove_after_release)
    result = workdir.remove_work_dir(str(work), ATTEMPT, "sender")
    assert result == {"outcome": "removed"}
    assert events == ["rename", "delete"]
    assert not work.exists()
    assert not tombstone.exists()


def test_tree_removal_tolerates_a_concurrent_remover(tmp_path, monkeypatch):
    work = _create(tmp_path)
    nested = work / "sub"
    nested.mkdir()
    (nested / "payload").write_bytes(b"x")
    original = workdir._remove_entry
    raced = False

    def racing_remove(parent_fd, name):
        nonlocal raced
        if name == "sub" and not raced:
            raced = True
            original(parent_fd, name)
        original(parent_fd, name)

    monkeypatch.setattr(workdir, "_remove_entry", racing_remove)
    result = workdir.remove_work_dir(str(work), ATTEMPT, "receiver")
    assert result == {"outcome": "removed"}
    assert raced
    assert not work.exists()


def test_empty_leftover_of_another_name_is_not_removed(tmp_path):
    foreign = tmp_path / "someone-elses-dir"
    foreign.mkdir()
    result = workdir.remove_work_dir(str(foreign), ATTEMPT, "receiver")
    assert result["outcome"] == "kept"
    assert foreign.is_dir()


def test_scratch_removal_retries_an_owned_leftover_tombstone(tmp_path):
    original = tmp_path / f"{ATTEMPT}.receiver"
    tombstone = Path(str(original) + ".removing")
    tombstone.mkdir()
    _marker(tombstone)
    (tombstone / "payload").write_bytes(b"x")
    result = workdir.remove_work_dir(str(original), ATTEMPT, "receiver")
    assert result == {"outcome": "removed"}
    assert not tombstone.exists()

    foreign_tombstone = tmp_path / f"{ATTEMPT}.sender.removing"
    foreign_tombstone.mkdir()
    _marker(foreign_tombstone, attempt="20261205T120001Z-abcdef02", role="sender")
    result = workdir.remove_work_dir(str(tmp_path / f"{ATTEMPT}.sender"), ATTEMPT, "sender")
    assert result["outcome"] == "kept"
    assert foreign_tombstone.is_dir()


def test_scratch_removal_keeps_marker_until_last_and_refuses_markerless_directory(tmp_path, monkeypatch):
    work = _create(tmp_path)
    (work / "payload").write_bytes(b"x")
    original = workdir._remove_entry
    failed = False

    def fail_once(parent_fd, name):
        nonlocal failed
        if name == "payload" and not failed:
            failed = True
            raise OSError(errno.EIO, "injected failure")
        original(parent_fd, name)

    monkeypatch.setattr(workdir, "_remove_entry", fail_once)
    first = workdir.remove_work_dir(str(work), ATTEMPT, "receiver")
    assert first["outcome"] == "kept"
    tombstone = Path(str(work) + ".removing")
    assert json.loads((tombstone / ".hopcopy-owner").read_text(encoding="utf-8"))["attempt"] == ATTEMPT
    monkeypatch.setattr(workdir, "_remove_entry", original)
    second = workdir.remove_work_dir(str(work), ATTEMPT, "receiver")
    assert second == {"outcome": "removed"}
    assert not tombstone.exists()

    empty = tmp_path / f"{ATTEMPT}.sender"
    empty.mkdir()
    (empty / ".op.lock").write_bytes(b"")
    result = workdir.remove_work_dir(str(empty), ATTEMPT, "sender")
    assert result["outcome"] == "kept"
    assert empty.is_dir()


def test_directory_without_attempt_marker_is_never_removed(tmp_path):
    work = tmp_path / f"{ATTEMPT}.receiver"
    work.mkdir()
    (work / "valuable").write_text("keep", encoding="utf-8")
    result = workdir.remove_work_dir(str(work), ATTEMPT, "receiver")
    assert result["outcome"] == "kept"
    assert (work / "valuable").read_text(encoding="utf-8") == "keep"


def test_removal_unlinks_symlinks_without_following_them(tmp_path):
    work = _create(tmp_path / "work")
    outside = tmp_path / "outside"
    outside.mkdir()
    preserved = outside / "keep"
    preserved.write_text("outside", encoding="utf-8")
    (work / "linked-directory").symlink_to(outside, target_is_directory=True)
    result = workdir.remove_work_dir(str(work), ATTEMPT, "receiver")
    assert result == {"outcome": "removed"}
    assert preserved.read_text(encoding="utf-8") == "outside"


def test_fallback_rename_removes_the_owned_work_directory(tmp_path, monkeypatch):
    work = _create(tmp_path)

    def unsupported(source, destination):
        raise workdir.ExclusiveRenameUnsupported(errno.EOPNOTSUPP, "exclusive rename unavailable", destination)

    monkeypatch.setattr(workdir, "rename_noreplace", unsupported)
    result = workdir.remove_work_dir(str(work), ATTEMPT, "receiver")
    assert result == {"outcome": "removed"}
    assert not work.exists()
    assert not Path(str(work) + ".removing").exists()


@pytest.mark.parametrize("destination_kind", ["file", "directory", "dangling-symlink"])
def test_rename_noreplace_refuses_existing_destinations(tmp_path, destination_kind):
    source = tmp_path / "source"
    source.write_text("source", encoding="utf-8")
    destination = tmp_path / "destination"
    if destination_kind == "file":
        destination.write_text("destination", encoding="utf-8")
    elif destination_kind == "directory":
        destination.mkdir()
    else:
        destination.symlink_to(tmp_path / "missing-target")

    with pytest.raises(OSError):
        workdir.rename_noreplace(str(source), str(destination))
    assert source.read_text(encoding="utf-8") == "source"
    assert os.path.lexists(destination)


def test_read_only_tree_is_removed(tmp_path):
    work = _create(tmp_path)
    stage = work / "stage"
    nested = stage / "nested"
    nested.mkdir(parents=True)
    payload = nested / "payload"
    payload.write_bytes(b"read-only")
    payload.chmod(0o444)
    nested.chmod(0o555)
    stage.chmod(0o555)

    result = workdir.remove_work_dir(str(work), ATTEMPT, "receiver")
    assert result == {"outcome": "removed"}
    assert not work.exists()


@pytest.mark.parametrize("checkpoint_name", ["ep.tombstoned", "ep.marker_last"])
def test_removal_checkpoints_resume_from_the_tombstone(tmp_path, checkpoint_name):
    from endpoint.workdir_driver import start_workdir_process

    home = tmp_path / "endpoint-home"
    home.mkdir()
    work = _create(tmp_path / "work-parent")
    (work / "payload").write_bytes(b"payload")
    tombstone = Path(str(work) + ".removing")

    process = start_workdir_process(sys.executable, tmp_path, home, checkpoint=checkpoint_name)
    try:
        process.request("work_remove", {"path": str(work), "attempt": ATTEMPT, "role": "receiver"})
        assert process.read_frame() == ("checkpoint", {"name": checkpoint_name})
        assert process.wait() == 86
    finally:
        process.terminate()
    assert not work.exists()
    assert tombstone.is_dir()
    if checkpoint_name == "ep.marker_last":
        assert {item.name for item in tombstone.iterdir()} == {".hopcopy-owner"}

    resume = start_workdir_process(sys.executable, tmp_path, home)
    try:
        request_id = resume.request("work_remove", {"path": str(work), "attempt": ATTEMPT, "role": "receiver"})
        reply = resume.read_frame()
        assert reply[0] == "reply"
        assert reply[1]["id"] == request_id
        assert reply[1]["ok"] is True
        assert reply[1]["result"] == {"outcome": "removed"}
        assert resume.close() == 0
    finally:
        resume.terminate()
    assert not work.exists()
    assert not tombstone.exists()


class TestSpaceBudgetTests:
    def test_space_budget_sums_paths_on_each_device_once(self, tmp_path, monkeypatch):
        monkeypatch.setattr(workdir, "_space", lambda path, override: _space_facts(7, 100, 10))
        needs = [
            {"path": str(tmp_path / "sender"), "bytes": 40, "inodes": 4},
            {"path": str(tmp_path / "receiver"), "bytes": 60, "inodes": 6},
        ]
        report = workdir.space_check(needs)
        assert len(report["devices"]) == 1
        assert report["devices"][0]["device"] == 7
        assert report["devices"][0]["paths"] == [need["path"] for need in needs]
        assert report["devices"][0]["need_bytes"] == 100
        assert report["devices"][0]["need_inodes"] == 10

    def test_space_budget_reports_byte_and_inode_shortfalls(self, tmp_path, monkeypatch):
        monkeypatch.setattr(workdir, "_space", lambda path, override: _space_facts(7, 100, 10))
        with pytest.raises(OpError) as raised:
            workdir.space_check([{"path": str(tmp_path / "work"), "bytes": 130, "inodes": 14}])
        assert raised.value.code == "no_space"
        assert "device 7" in raised.value.message
        assert str(tmp_path / "work") in raised.value.message
        assert "30 bytes" in raised.value.message
        assert "4 inodes" in raised.value.message

    def test_space_budget_reports_unknown_without_refusing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(workdir, "_space", lambda path, override: _space_facts(7, None, None, known=False))
        report = workdir.space_check([{"path": str(tmp_path / "work"), "bytes": 1, "inodes": 1}])
        assert report["devices"][0]["known"] is False
        assert report["devices"][0]["free_bytes"] is None


class TestStageSelectionTests:
    @staticmethod
    def _spec(roots):
        return [str(root) for root in roots]

    def test_cross_device_candidate_is_skipped(self, tmp_path, monkeypatch):
        root = tmp_path / "sync-root"
        (root / "project").mkdir(parents=True)
        destination = root / "project" / "out"
        wrong = tmp_path / "wrong-device"
        valid = tmp_path / "valid-device"
        wrong.mkdir()
        valid.mkdir()
        actual_space = workdir._space
        destination_device = actual_space(str(destination), None)["device"]

        def simulated_space(path, override):
            result = actual_space(path, override)
            if os.path.normpath(path) == str(wrong):
                result["device"] = destination_device + 1000
            return result

        monkeypatch.setattr(workdir, "_space", simulated_space)
        chosen = workdir.receiver_place([str(wrong), str(valid)], str(destination), self._spec([root]), 0, 0)
        assert chosen["parent"] == str(valid)
        assert chosen["rejected"][0]["reason"] == "wrong device (not the destination's device)"

    def test_candidate_inside_a_sync_root_is_rejected(self, tmp_path):
        root = tmp_path / "sync-root"
        inside = root / "work"
        inside.mkdir(parents=True)
        destination = root / "project" / "out"
        with pytest.raises(OpError) as raised:
            workdir.receiver_place([str(inside)], str(destination), self._spec([root]), 0, 0)
        assert raised.value.code == "no_work_place"
        assert "inside a synchronized root" in raised.value.message

    def test_no_candidate_names_the_work_parents_setting(self, tmp_path):
        with pytest.raises(OpError) as raised:
            workdir.sender_place([], 0, 0)
        assert raised.value.code == "no_work_place"
        assert "[work] parents" in raised.value.message
        assert "no parent" in raised.value.message

    def test_destination_outside_sync_roots_still_uses_configured_parent(self, tmp_path):
        destination_parent = tmp_path / "destination"
        work_parent = tmp_path / "work-parent"
        destination_parent.mkdir()
        work_parent.mkdir()
        destination = destination_parent / "output"
        chosen = workdir.receiver_place([str(work_parent)], str(destination), [], 0, 0)
        assert chosen["parent"] == str(work_parent)
        assert chosen["parent"] != str(destination_parent)
        with pytest.raises(OpError) as raised:
            workdir.receiver_place([], str(destination), [], 0, 0)
        assert raised.value.code == "no_work_place"

    def test_pull_into_sync_root_uses_outside_work_parent(self, tmp_path):
        root = tmp_path / "sync-root"
        destination_parent = root / "project"
        destination_parent.mkdir(parents=True)
        work_parent = tmp_path / "work-parent"
        work_parent.mkdir()
        destination = destination_parent / "output"
        chosen = workdir.receiver_place([str(work_parent)], str(destination), [str(root)], 0, 0)
        created = Path(workdir.work_create(chosen["parent"], ATTEMPT, "receiver"))
        assert not workdir._contains(os.path.realpath(created), os.path.realpath(root))
        assert created.parent == work_parent


def test_two_devices_choose_the_right_parent_for_each_role(tmp_path):
    shm = Path("/dev/shm")
    if not shm.is_dir() or os.stat(shm).st_dev == os.stat(tmp_path).st_dev:
        pytest.skip("/dev/shm is unavailable or is on the same device as pytest's temporary directory")
    local_parent = tmp_path / "local-work"
    local_parent.mkdir()
    memory_parent = shm / f"hopcopy-workdir-{os.getpid()}"
    memory_parent.mkdir(mode=0o700)
    try:
        sender = workdir.sender_place([str(local_parent), str(memory_parent)], 0, 0)
        assert sender["parent"] == str(local_parent)
        destination = tmp_path / "destination" / "output"
        destination.parent.mkdir()
        receiver = workdir.receiver_place([str(memory_parent), str(local_parent)], str(destination), [], 0, 0)
        assert receiver["parent"] == str(local_parent)
        other_destination = memory_parent / "destination"
        receiver = workdir.receiver_place([str(local_parent), str(memory_parent)], str(other_destination), [], 0, 0)
        assert receiver["parent"] == str(memory_parent)
    finally:
        memory_parent.rmdir()


def test_workdir_ops_round_trip_through_in_process_session(tmp_path):
    user = pwd.getpwuid(os.getuid()).pw_name
    with Session.open(
        InProcessTransport(),
        user=user,
        hostnames=["*"],
        package=endpoint_package.__name__,
        modules=endpoint_modules(endpoint_package),
        ops=["ops"],
    ) as session:
        place = session.request(
            "work_place",
            {
                "role": "sender",
                "parents": [str(tmp_path)],
                "synced_roots": [],
                "need_bytes": 0,
                "need_inodes": 0,
            },
        )
        created = session.request("work_create", {"parent": place["parent"], "attempt": ATTEMPT, "role": "sender"})
        assert Path(created["path"]).is_dir()
        report = session.request("space_check", {"needs": [{"path": str(tmp_path), "bytes": 0, "inodes": 0}]})
        assert report["devices"]
        removed = session.request("work_remove", {"path": created["path"], "attempt": ATTEMPT, "role": "sender"})
        assert removed == {"outcome": "removed"}


@pytest.mark.parametrize(
    "interpreter",
    [pytest.param(find_python38(), id="python38"), pytest.param(sys.executable, id="controller-python")],
)
def test_workdir_ops_run_under_endpoint_interpreters(tmp_path, interpreter):
    remote_home = tmp_path / "endpoint-home"
    remote_home.mkdir()
    user = pwd.getpwuid(os.getuid()).pw_name
    with Session.open(
        LocalProcessTransport(interpreter, home=remote_home, cwd=tmp_path),
        user=user,
        hostnames=["*"],
        package=endpoint_package.__name__,
        modules=endpoint_modules(endpoint_package),
        ops=["ops"],
    ) as session:
        result = session.request("work_create", {"parent": str(tmp_path), "attempt": ATTEMPT, "role": "receiver"})
        removed = session.request("work_remove", {**result, "attempt": ATTEMPT, "role": "receiver"})
        assert removed == {"outcome": "removed"}


def test_ops_validate_arguments_and_read_free_bytes_switch_only_in_op_layer(tmp_path):
    reply_ctx = SimpleNamespace(hello={"test": {"free_bytes": "0"}})
    with pytest.raises(OpError) as raised:
        ops.work_place(
            {
                "role": "sender",
                "parents": [str(tmp_path)],
                "synced_roots": [],
                "need_bytes": 1,
                "need_inodes": 0,
            },
            reply_ctx,
        )
    assert raised.value.code == "no_work_place"
    with pytest.raises(OpError) as raised:
        ops.work_create({"parent": str(tmp_path), "attempt": "../bad", "role": "receiver"}, reply_ctx)
    assert raised.value.code == "bad_request"
    with pytest.raises(OpError) as raised:
        ops.space_check({"needs": [{"path": "relative", "bytes": 1, "inodes": 1}]}, reply_ctx)
    assert raised.value.code == "bad_request"
