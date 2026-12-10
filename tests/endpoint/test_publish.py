# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import errno
import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from hopcopy.endpoint import ops as ops_module
from hopcopy.endpoint import publish as publish_module
from hopcopy.endpoint import workdir
from hopcopy.endpoint.archive import build_manifest
from hopcopy.endpoint.manifest import canonical_json
from hopcopy.endpoint.server import OpError
from support.py38 import find_python38

ATTEMPT = "20261205T120000Z-0123abcd"


class _Context:
    def __init__(self):
        self.hello = {"test": {}}

    def checkpoint(self, _name):
        return None


@pytest.mark.parametrize(
    ("shape", "method"),
    [
        ("directory", "reserve"),
        ("directory", "rename"),
        ("directory", "plain_rename"),
        ("file", "link"),
        ("file", "rename"),
        ("file", "park_link"),
    ],
)
def test_plan_probe_honors_shape_compatible_publication_test_switch(tmp_path, monkeypatch, shape, method):
    monkeypatch.setattr(
        ops_module.publish,
        "probe",
        lambda _parent, **_kwargs: {
            "exclusive_rename": True,
            "hard_link": True,
            "same_dir_link": True,
            "dir_rename_replaces_empty": method != "plain_rename",
        },
    )
    context = _Context()
    context.hello["test"]["publish_method"] = method

    result = ops_module.plan_probe({"parent": str(tmp_path), "shape": shape, "create": False}, context)

    assert result["method"] == method


@pytest.mark.parametrize(
    ("shape", "method"),
    [
        ("directory", "link"),
        ("directory", "park_link"),
        ("file", "reserve"),
        ("file", "plain_rename"),
        ("file", "unknown"),
    ],
)
def test_plan_probe_rejects_invalid_publication_test_switch(tmp_path, shape, method):
    context = _Context()
    context.hello["test"]["publish_method"] = method

    with pytest.raises(OpError) as raised:
        ops_module.plan_probe({"parent": str(tmp_path), "shape": shape, "create": False}, context)

    assert raised.value.code == "bad_request"


def _directory_work(tmp_path, *, read_only_root=False):
    source = tmp_path / "source"
    (source / "nested").mkdir(parents=True)
    (source / "nested" / "file.txt").write_bytes(b"payload")
    os.symlink("../nested/file.txt", source / "link")
    os.chmod(source / "nested", 0o751)
    os.chmod(source, 0o555 if read_only_root else 0o751)
    manifest = build_manifest(source)["manifest"]
    work = Path(workdir.work_create(str(tmp_path), ATTEMPT, "receiver"))
    stage = work / "stage"
    shutil.copytree(source, stage, symlinks=True, copy_function=shutil.copy2)
    (work / "manifest.json").write_bytes(canonical_json(manifest))
    return work, source, stage, manifest


def _file_work(tmp_path, *, expected=b"payload"):
    source = tmp_path / "source.bin"
    source.write_bytes(b"payload")
    os.chmod(source, 0o640)
    manifest = build_manifest(source)["manifest"]
    if expected != b"payload":
        manifest["entries"][0]["sha256"] = hashlib.sha256(expected).hexdigest()
    work = Path(workdir.work_create(str(tmp_path), ATTEMPT, "receiver"))
    stage = work / "stage"
    stage.write_bytes(expected)
    os.chmod(stage, 0o640)
    (work / "manifest.json").write_bytes(canonical_json(manifest))
    return work, source, stage, manifest


def _publish(work, destination, shape, *, force_method=None, read_only=False, checkpoint=None):
    return publish_module.publish(
        str(work),
        ATTEMPT,
        str(destination),
        shape,
        read_only,
        force_method,
        checkpoint=checkpoint or (lambda _name: None),
    )


def test_probe_reports_supported_publication_methods(tmp_path):
    work = Path(workdir.work_create(str(tmp_path), ATTEMPT, "receiver"))

    result = publish_module.probe(str(work))

    assert result == {
        "exclusive_rename": True,
        "hard_link": True,
        "same_dir_link": True,
        "dir_rename_replaces_empty": True,
    }
    assert sorted(path.name for path in work.iterdir()) == [".hopcopy-owner", ".op.lock"]


def test_probe_reports_measured_filesystem_restrictions(tmp_path):
    assert publish_module.probe(tmp_path, simulate_fs=True) == {
        "exclusive_rename": False,
        "hard_link": False,
        "same_dir_link": True,
        "dir_rename_replaces_empty": False,
    }
    assert not list(tmp_path.iterdir())


def test_probe_checks_directory_replacement_across_directories(tmp_path, monkeypatch):
    rename = os.rename

    def rename_without_cross_directory_replacement(source, destination):
        if os.path.dirname(source) != os.path.dirname(destination) and os.path.isdir(destination):
            raise FileExistsError(errno.EEXIST, "cross-directory replacement refused", destination)
        rename(source, destination)

    monkeypatch.setattr(os, "rename", rename_without_cross_directory_replacement)

    assert not publish_module.probe(tmp_path)["dir_rename_replaces_empty"]
    assert not list(tmp_path.iterdir())


def test_park_link_refuses_an_occupied_park_path(tmp_path):
    work, _source, stage, _manifest = _file_work(tmp_path)
    destination = tmp_path / "destination"
    park = tmp_path / f".hopcopy-{ATTEMPT}.park"
    park.write_bytes(b"unrelated")

    with pytest.raises(OpError) as raised:
        _publish(work, destination, "file", force_method="park_link")

    assert raised.value.code == "publication_uncertain"
    assert not destination.exists()
    assert stage.read_bytes() == b"payload"
    assert publish_module.reconcile(work, destination, abandon=True)["state"] == "not_published"
    assert park.read_bytes() == b"unrelated"


def test_park_link_refuses_to_use_the_destination_as_the_park_name(tmp_path):
    work, _source, stage, _manifest = _file_work(tmp_path)
    destination = tmp_path / f".hopcopy-{ATTEMPT}.park"

    with pytest.raises(OpError, match="park name coincides with the destination"):
        _publish(work, destination, "file", force_method="park_link")

    assert not destination.exists()
    assert stage.read_bytes() == b"payload"


@pytest.mark.parametrize("checkpoint", ["ep.parked", "ep.published_unreceipted"])
def test_park_link_abandon_refuses_a_device_mismatch(tmp_path, monkeypatch, checkpoint):
    work, _source, stage, _manifest = _file_work(tmp_path)
    destination = tmp_path / "destination"
    park = tmp_path / f".hopcopy-{ATTEMPT}.park"

    def stop(name):
        if name == checkpoint:
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        _publish(work, destination, "file", force_method="park_link", checkpoint=stop)
    assert not stage.exists()

    with monkeypatch.context() as patched:
        patched.setattr(publish_module, "_identity", lambda info: (info.st_dev + 1, info.st_ino))
        result = publish_module.reconcile(work, destination, abandon=True)

    assert result["state"] == "uncertain"
    assert str(park) in result["detail"]
    assert park.read_bytes() == b"payload"
    if checkpoint == "ep.parked":
        assert publish_module.reconcile(work, destination, abandon=True)["state"] == "not_published"
        assert not park.exists()
        assert not destination.exists()
    else:
        assert destination.read_bytes() == b"payload"


@pytest.mark.parametrize("settle", ["publish", "reconcile"])
@pytest.mark.parametrize("owned_park", [True, False])
def test_receipted_park_link_removes_only_an_owned_park_name(tmp_path, settle, owned_park):
    work, _source, _stage, _manifest = _file_work(tmp_path)
    destination = tmp_path / "destination"
    result = _publish(work, destination, "file", force_method="park_link")
    park = tmp_path / f".hopcopy-{ATTEMPT}.park"
    if owned_park:
        os.link(destination, park)
    else:
        park.write_bytes(b"unrelated")

    read_only = publish_module.reconcile(work, destination, read_only=True)
    assert read_only["state"] == "published" and park.exists()
    if settle == "publish":
        settled = _publish(work, destination, "file")
    else:
        settled = publish_module.reconcile(work, destination)
    assert settled["receipt"] == result["receipt"]
    assert park.exists() != owned_park
    if not owned_park:
        assert park.read_bytes() == b"unrelated"


def test_plain_rename_leaves_a_directory_that_appears_after_intent(tmp_path):
    work, _source, stage, _manifest = _directory_work(tmp_path)
    destination = tmp_path / "destination"

    def create_conflict(name):
        if name == "ep.intent_written":
            destination.mkdir()

    with pytest.raises(OpError) as raised:
        publish_module.publish(work, ATTEMPT, destination, "directory", checkpoint=create_conflict, simulate_fs=True)

    assert raised.value.code == "destination_exists"
    assert list(destination.iterdir()) == []
    assert stage.is_dir()
    assert publish_module.reconcile(work, destination)["state"] == "conflict"


def test_file_publishes_by_hard_link_with_intent_and_receipt(tmp_path):
    work, _source, stage, manifest = _file_work(tmp_path)
    destination = tmp_path / "destination"

    result = _publish(work, destination, "file")

    intent = json.loads((work / "intent.json").read_text(encoding="utf-8"))
    receipt = json.loads((work / "receipt.json").read_text(encoding="utf-8"))
    assert result["state"] == "published"
    assert intent == {
        "schema": 1,
        "attempt": ATTEMPT,
        "shape": "file",
        "destination": str(destination),
        "method": "link",
        "stage": str(stage),
        "stage_device": stage.stat().st_dev,
        "stage_inode": stage.stat().st_ino,
        "reservation": None,
        "manifest_sha256": publish_module.manifest_sha256(manifest),
        "read_only": False,
        "written_at": intent["written_at"],
    }
    assert os.stat(destination).st_ino == stage.stat().st_ino
    assert receipt["attempt"] == ATTEMPT
    assert receipt["method"] == "link"
    assert receipt["device"] == os.stat(destination).st_dev
    assert receipt["inode"] == os.stat(destination).st_ino
    assert receipt["manifest_sha256"] == intent["manifest_sha256"]
    assert receipt["file_count"] == 1
    assert receipt["byte_count"] == len(b"payload")
    assert os.stat(work).st_dev == os.stat(destination.parent).st_dev
    assert set(receipt) == {
        "schema",
        "attempt",
        "destination",
        "device",
        "inode",
        "method",
        "published_at",
        "manifest_sha256",
        "file_count",
        "byte_count",
        "read_only",
    }


@pytest.mark.parametrize("mismatch", ["attempt", "destination"])
def test_publish_rejects_a_receipt_for_a_different_request(tmp_path, mismatch):
    work, _source, _stage, _manifest = _file_work(tmp_path)
    destination = tmp_path / "destination"
    _publish(work, destination, "file")
    attempt = "20261205T120001Z-ffffffff" if mismatch == "attempt" else ATTEMPT
    requested_destination = tmp_path / "other-destination" if mismatch == "destination" else destination

    with pytest.raises(OpError) as raised:
        publish_module.publish(
            str(work),
            attempt,
            str(requested_destination),
            "file",
            False,
            None,
        )

    assert raised.value.code == "publication_uncertain"
    assert destination.read_bytes() == b"payload"


@pytest.mark.parametrize("kind", ["file", "directory", "dangling_symlink"])
def test_file_publication_refuses_existing_names_and_preserves_them(tmp_path, kind):
    work, _source, _stage, _manifest = _file_work(tmp_path)
    destination = tmp_path / "destination"
    if kind == "file":
        destination.write_text("keep", encoding="utf-8")
    elif kind == "directory":
        destination.mkdir()
        (destination / "keep").write_text("keep", encoding="utf-8")
    else:
        destination.symlink_to(tmp_path / "missing")

    with pytest.raises(OpError) as raised:
        _publish(work, destination, "file")

    assert raised.value.code == "destination_exists"
    if kind == "file":
        assert destination.read_text(encoding="utf-8") == "keep"
    elif kind == "directory":
        assert (destination / "keep").read_text(encoding="utf-8") == "keep"
    else:
        assert destination.is_symlink()
        assert not (tmp_path / "missing").exists()


def test_file_link_race_keeps_the_other_file(tmp_path, monkeypatch):
    work, _source, _stage, _manifest = _file_work(tmp_path)
    destination = tmp_path / "destination"
    real_link = os.link

    def race_link(source, target, *args, **kwargs):
        if os.fspath(target) == str(destination):
            Path(target).write_text("other", encoding="utf-8")
        return real_link(source, target, *args, **kwargs)

    monkeypatch.setattr(publish_module.os, "link", race_link)
    with pytest.raises(OpError) as raised:
        _publish(work, destination, "file")

    assert raised.value.code == "destination_exists"
    assert destination.read_text(encoding="utf-8") == "other"


def test_file_hash_mismatch_publishes_nothing(tmp_path):
    work, _source, _stage, _manifest = _file_work(tmp_path, expected=b"different")
    destination = tmp_path / "destination"

    with pytest.raises(OpError) as raised:
        _publish(work, destination, "file")

    assert raised.value.code == "verification_mismatch"
    assert not os.path.lexists(destination)
    assert not (work / "intent.json").exists()


def test_file_with_no_owner_read_bit_is_hashed_before_final_mode_is_set(tmp_path):
    work, _source, stage, manifest = _file_work(tmp_path)
    manifest["entries"][0]["mode"] = 0
    (work / "manifest.json").write_bytes(canonical_json(manifest))
    os.chmod(stage, 0)
    destination = tmp_path / "destination"

    result = _publish(work, destination, "file")

    assert result["state"] == "published"
    assert stat.S_IMODE(destination.stat().st_mode) == 0
    assert destination.stat().st_size == len(b"payload")


def test_file_falls_back_to_exclusive_rename_without_hard_links(tmp_path, monkeypatch):
    work, _source, stage, _manifest = _file_work(tmp_path)
    destination = tmp_path / "destination"
    monkeypatch.setattr(
        publish_module, "probe", lambda _work, **_kwargs: {"exclusive_rename": True, "hard_link": False}
    )

    result = _publish(work, destination, "file")

    assert result["method"] == "rename"
    assert destination.read_bytes() == b"payload"
    assert not stage.exists()
    assert json.loads((work / "intent.json").read_text(encoding="utf-8"))["method"] == "rename"


@pytest.mark.parametrize("method", ["rename", "reserve"])
def test_directory_publication_records_intent_and_receipt_for_each_method(tmp_path, method):
    work, _source, stage, manifest = _directory_work(tmp_path)
    destination = tmp_path / "destination"

    result = _publish(work, destination, "directory", force_method=method)

    intent = json.loads((work / "intent.json").read_text(encoding="utf-8"))
    receipt = json.loads((work / "receipt.json").read_text(encoding="utf-8"))
    assert result["method"] == method
    assert intent["method"] == method
    assert (intent["stage_device"], intent["stage_inode"]) == (destination.stat().st_dev, destination.stat().st_ino)
    assert intent["manifest_sha256"] == publish_module.manifest_sha256(manifest)
    assert intent["reservation"] is None if method == "rename" else set(intent["reservation"]) == {"device", "inode"}
    assert receipt["manifest_sha256"] == intent["manifest_sha256"]
    assert receipt["device"] == destination.stat().st_dev
    assert receipt["inode"] == destination.stat().st_ino
    assert publish_module.reconcile(str(work), str(destination))["state"] == "published"


def test_reservation_rename_refuses_a_directory_that_gains_content(tmp_path):
    work, _source, _stage, _manifest = _directory_work(tmp_path)
    destination = tmp_path / "destination"

    def add_after_record(name):
        if name == "ep.reservation_recorded":
            (destination / "arrived.txt").write_text("other", encoding="utf-8")

    with pytest.raises(OpError) as raised:
        _publish(work, destination, "directory", force_method="reserve", checkpoint=add_after_record)

    assert raised.value.code == "destination_exists"
    assert (destination / "arrived.txt").read_text(encoding="utf-8") == "other"
    assert (work / "stage").is_dir()
    assert publish_module.reconcile(str(work), str(destination))["state"] == "conflict"


def test_file_publication_fails_closed_when_no_method_is_supported(tmp_path, monkeypatch):
    work, _source, _stage, _manifest = _file_work(tmp_path)
    destination = tmp_path / "destination"
    monkeypatch.setattr(
        publish_module,
        "probe",
        lambda _work, **_kwargs: {"exclusive_rename": False, "hard_link": False, "same_dir_link": False},
    )

    with pytest.raises(OpError) as raised:
        _publish(work, destination, "file")

    assert raised.value.code == "no_publication_method"
    assert not os.path.lexists(destination)


@pytest.mark.parametrize("kind", ["file", "directory", "dangling_symlink"])
def test_directory_publication_refuses_and_preserves_existing_destinations(tmp_path, kind):
    work, _source, _stage, _manifest = _directory_work(tmp_path)
    destination = tmp_path / "destination"
    if kind == "file":
        destination.write_text("keep", encoding="utf-8")
    elif kind == "directory":
        destination.mkdir()
        (destination / "keep").write_text("keep", encoding="utf-8")
    else:
        destination.symlink_to(tmp_path / "missing")

    with pytest.raises(OpError) as raised:
        _publish(work, destination, "directory", force_method="rename")

    assert raised.value.code == "destination_exists"
    if kind == "file":
        assert destination.read_text(encoding="utf-8") == "keep"
    elif kind == "directory":
        assert (destination / "keep").read_text(encoding="utf-8") == "keep"
    else:
        assert destination.is_symlink()
        assert not (tmp_path / "missing").exists()


def test_reconcile_restores_a_lost_receipt_and_confirms_missing_destination(tmp_path):
    work, _source, _stage, _manifest = _directory_work(tmp_path)
    destination = tmp_path / "destination"
    _publish(work, destination, "directory", force_method="rename")
    (work / "receipt.json").unlink()

    recovered = publish_module.reconcile(str(work), str(destination))
    assert recovered["state"] == "published"
    assert (work / "receipt.json").exists()
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    destination.rename(tmp_path / "published-away")
    replacement.rename(destination)
    uncertain = publish_module.reconcile(str(work), str(destination))
    assert uncertain["state"] == "uncertain"
    assert uncertain["destination_now"] == "other"


def test_read_only_reconcile_recognizes_publication_without_writing_receipt_or_mode(tmp_path):
    work, _source, _stage, _manifest = _directory_work(tmp_path)
    destination = tmp_path / "destination"
    _publish(work, destination, "directory", force_method="rename")
    (work / "receipt.json").unlink()
    os.chmod(destination, 0o500)
    before = (destination.stat().st_mode, destination.stat().st_ino, sorted(path.name for path in work.iterdir()))

    result = publish_module.reconcile(str(work), str(destination), read_only=True)

    after = (destination.stat().st_mode, destination.stat().st_ino, sorted(path.name for path in work.iterdir()))
    assert result["state"] == "published"
    assert before == after
    assert "receipt.json" not in after[2]


def test_reconcile_keeps_confirmed_publication_if_destination_disappears(tmp_path):
    work, _source, _stage, _manifest = _directory_work(tmp_path)
    destination = tmp_path / "destination"
    _publish(work, destination, "directory", force_method="rename")
    shutil.rmtree(destination)

    result = publish_module.reconcile(str(work), str(destination))

    assert result["state"] == "published"
    assert result["destination_now"] == "absent"


def test_reconcile_restores_a_confirmed_destination_root_mode(tmp_path):
    work, _source, _stage, manifest = _directory_work(tmp_path, read_only_root=True)
    destination = tmp_path / "destination"
    _publish(work, destination, "directory", read_only=True, force_method="rename")
    os.chmod(destination, 0o777)

    result = publish_module.reconcile(str(work), str(destination))

    assert result["state"] == "published"
    assert stat.S_IMODE(destination.stat().st_mode) == (manifest["entries"][0]["mode"] & ~0o222)


@pytest.mark.parametrize("operation", ["publish", "retry", "reconcile_unreceipted", "reconcile_receipted"])
def test_swapped_published_directory_is_uncertain_and_keeps_replacement_mode(tmp_path, monkeypatch, operation):
    work, _source, _stage, _manifest = _directory_work(tmp_path)
    destination = tmp_path / "destination"
    receipt_path = work / "receipt.json"
    if operation != "publish":
        _publish(work, destination, "directory", force_method="rename", read_only=True)
        if operation != "reconcile_receipted":
            receipt_path.unlink()
        destination.chmod(0o700)
    previous_receipt = receipt_path.read_bytes() if receipt_path.exists() else None
    moved = tmp_path / "published-away"
    read_manifest = publish_module._manifest_for_work_dir

    def swap_during_manifest_read(*args):
        manifest = read_manifest(*args)
        if destination.is_dir() and not moved.exists():
            destination.rename(moved)
            destination.mkdir(mode=0o700)
            (destination / "keep").write_bytes(b"replacement")
        return manifest

    monkeypatch.setattr(publish_module, "_manifest_for_work_dir", swap_during_manifest_read)
    if operation.startswith("reconcile"):
        result = publish_module.reconcile(str(work), str(destination))
        assert result["state"] == "uncertain"
    else:
        with pytest.raises(OpError) as error:
            _publish(work, destination, "directory", force_method="rename", read_only=True)
        assert error.value.code == "publication_uncertain"

    assert (destination / "keep").read_bytes() == b"replacement"
    assert stat.S_IMODE(destination.stat().st_mode) == 0o700
    assert (receipt_path.read_bytes() if receipt_path.exists() else None) == previous_receipt


def test_reconcile_before_intent_and_with_an_unowned_destination(tmp_path):
    work = Path(workdir.work_create(str(tmp_path), ATTEMPT, "receiver"))
    destination = tmp_path / "destination"
    assert publish_module.reconcile(str(work), str(destination))["state"] == "not_published"
    destination.mkdir()

    result = publish_module.reconcile(str(work), str(destination))

    assert result["state"] == "not_published"
    assert result["destination_now"] == "other"
    assert destination.is_dir()


def test_reconcile_recognizes_intent_without_reservation_record(tmp_path):
    work, _source, _stage, _manifest = _directory_work(tmp_path)
    destination = tmp_path / "destination"

    def stop_after_mkdir(name):
        if name == "ep.reserved":
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        _publish(work, destination, "directory", force_method="reserve", checkpoint=stop_after_mkdir)

    result = publish_module.reconcile(str(work), str(destination))
    assert result["state"] == "not_published"
    assert result["reservation_candidate"] is True
    assert destination.is_dir()
    abandoned = publish_module.reconcile(str(work), str(destination), abandon=True)
    assert abandoned["state"] == "not_published"
    assert abandoned["reservation_candidate"] is True
    assert destination.is_dir()

    resumed = _publish(work, destination, "directory", force_method="reserve")
    assert resumed["state"] == "published"
    assert (work / "receipt.json").exists()


@pytest.mark.parametrize("method", ["rename", "reserve"])
def test_resume_treats_an_empty_destination_as_reservation_for_either_method(tmp_path, method):
    work, _source, _stage, _manifest = _directory_work(tmp_path)
    destination = tmp_path / "destination"

    def stop_after_intent(name):
        if name == "ep.intent_written":
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        _publish(work, destination, "directory", force_method=method, checkpoint=stop_after_intent)
    destination.mkdir()

    result = _publish(work, destination, "directory", force_method=method)

    assert result["state"] == "published"
    assert json.loads((work / "intent.json").read_text(encoding="utf-8"))["method"] == "reserve"


def test_unrecorded_empty_directory_candidate_with_content_is_refused(tmp_path):
    work, _source, _stage, _manifest = _directory_work(tmp_path)
    destination = tmp_path / "destination"

    def stop_after_mkdir(name):
        if name == "ep.reserved":
            (destination / "keep.txt").write_text("keep", encoding="utf-8")
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        _publish(work, destination, "directory", force_method="reserve", checkpoint=stop_after_mkdir)
    with pytest.raises(OpError) as raised:
        _publish(work, destination, "directory", force_method="reserve")

    assert raised.value.code == "destination_exists"
    assert (destination / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert (work / "stage").is_dir()


def test_failed_reservation_publication_is_reconciled_before_retry(tmp_path, monkeypatch):
    work, _source, _stage, _manifest = _directory_work(tmp_path)
    destination = tmp_path / "destination"
    real_rename = publish_module.os.rename

    def fail_once(source, target):
        if os.fspath(target) == str(destination):
            raise OSError(errno.EIO, "simulated publish failure")
        return real_rename(source, target)

    monkeypatch.setattr(publish_module.os, "rename", fail_once)
    with pytest.raises(OpError) as raised:
        _publish(work, destination, "directory", force_method="reserve")
    assert raised.value.code == "publication_uncertain"
    assert destination.is_dir() and list(destination.iterdir()) == []

    monkeypatch.setattr(publish_module.os, "rename", real_rename)
    reconciled = publish_module.reconcile(str(work), str(destination), abandon=True)
    assert reconciled["state"] == "not_published"
    assert not destination.exists()
    assert _publish(work, destination, "directory", force_method="reserve")["state"] == "published"


def test_reconcile_removes_only_an_empty_recorded_reservation_when_abandoning(tmp_path):
    work, _source, _stage, _manifest = _directory_work(tmp_path)
    destination = tmp_path / "destination"

    def stop_after_record(name):
        if name == "ep.reservation_recorded":
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        _publish(work, destination, "directory", force_method="reserve", checkpoint=stop_after_record)
    pending = publish_module.reconcile(str(work), str(destination))
    assert pending["state"] == "not_published"
    assert pending["destination_now"] == "ours"
    removed = publish_module.reconcile(str(work), str(destination), abandon=True)
    assert removed["state"] == "not_published"
    assert removed["destination_now"] == "absent"
    assert not destination.exists()


def test_reconcile_leaves_a_modified_reservation_untouched_when_abandoning(tmp_path):
    work, _source, _stage, _manifest = _directory_work(tmp_path)
    destination = tmp_path / "destination"

    def modify_after_record(name):
        if name == "ep.reservation_recorded":
            (destination / "keep.txt").write_text("keep", encoding="utf-8")
            raise RuntimeError("stop")

    with pytest.raises(RuntimeError, match="stop"):
        _publish(work, destination, "directory", force_method="reserve", checkpoint=modify_after_record)
    result = publish_module.reconcile(str(work), str(destination), abandon=True)

    assert result["state"] == "conflict"
    assert result["destination_now"] == "ours"
    assert (destination / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_reconcile_reports_conflict_when_stage_is_still_present(tmp_path):
    work, _source, _stage, _manifest = _directory_work(tmp_path)
    destination = tmp_path / "destination"
    destination.write_text("other", encoding="utf-8")
    (work / "intent.json").write_bytes(
        canonical_json(
            {
                "schema": 1,
                "attempt": ATTEMPT,
                "shape": "directory",
                "destination": str(destination),
                "method": "rename",
                "stage": str(work / "stage"),
                "stage_device": (work / "stage").stat().st_dev,
                "stage_inode": (work / "stage").stat().st_ino,
                "reservation": None,
                "manifest_sha256": "a" * 64,
                "read_only": False,
                "written_at": "2026-12-05T00:00:00Z",
            }
        )
    )

    result = publish_module.reconcile(str(work), str(destination))

    assert result["state"] == "conflict"
    assert result["destination_now"] == "other"
    assert destination.read_text(encoding="utf-8") == "other"


def test_receipt_for_a_destination_that_no_longer_matches_is_uncertain(tmp_path):
    work, _source, _stage, _manifest = _directory_work(tmp_path)
    destination = tmp_path / "destination"
    _publish(work, destination, "directory", force_method="rename")
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    destination.rename(tmp_path / "published-away")
    replacement.rename(destination)

    result = publish_module.reconcile(str(work), str(destination))

    assert result["state"] == "uncertain"
    assert result["destination_now"] == "other"
    assert destination.is_dir()


@pytest.mark.parametrize("kind", ["file", "directory", "dangling_symlink"])
def test_rename_noreplace_refuses_existing_files_directories_and_dangling_symlinks(tmp_path, kind):
    source = tmp_path / "source"
    source.write_text("source", encoding="utf-8")
    destination = tmp_path / "destination"
    if kind == "file":
        destination.write_text("other", encoding="utf-8")
    elif kind == "directory":
        destination.mkdir()
    else:
        destination.symlink_to(tmp_path / "missing")

    with pytest.raises(OSError) as raised:
        workdir.rename_noreplace(source, destination)

    assert raised.value.errno in (errno.EEXIST, errno.ENOTEMPTY)
    assert source.read_text(encoding="utf-8") == "source"
    assert os.path.lexists(destination)


@pytest.mark.parametrize(
    "checkpoint_name",
    ["ep.intent_written", "ep.reserved", "ep.reservation_recorded", "ep.published_unreceipted", "ep.receipt_written"],
)
def test_session_checkpoints_stop_at_their_moment_and_publish_resumes(tmp_path, checkpoint_name):
    work, _source, _stage, _manifest = _directory_work(tmp_path)
    destination = tmp_path / "destination"
    script = """
import os
import pwd
from hopcopy.common.checkpoints import install_test_hook
from hopcopy.common.session import Session
from hopcopy.common.transport import InProcessTransport

install_test_hook()
user = pwd.getpwuid(os.getuid()).pw_name
session = Session.open(
    InProcessTransport(), user=user, hostnames=[\"*\"], package=\"hopcopy.endpoint\", modules={}, ops=[\"publish\"]
)
session.request(\"publish\", {
    \"work_dir\": os.environ[\"PUBLISH_WORK\"],
    \"attempt\": os.environ[\"PUBLISH_ATTEMPT\"],
    \"destination\": os.environ[\"PUBLISH_DESTINATION\"],
    \"shape\": \"directory\",
    \"read_only\": False,
    \"force_method\": \"reserve\",
})
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        (str(Path(__file__).resolve().parents[2] / "src"), str(Path(__file__).resolve().parents[1]))
    )
    env["HOPCOPY_TEST"] = f"checkpoint={checkpoint_name}"
    env["PUBLISH_WORK"] = str(work)
    env["PUBLISH_ATTEMPT"] = ATTEMPT
    env["PUBLISH_DESTINATION"] = str(destination)
    process = subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True, check=False)

    assert process.returncode == 86, process.stderr
    if checkpoint_name == "ep.intent_written":
        assert not os.path.lexists(destination)
    elif checkpoint_name == "ep.reserved":
        assert destination.is_dir() and list(destination.iterdir()) == []
        assert json.loads((work / "intent.json").read_text(encoding="utf-8"))["reservation"] is None
    elif checkpoint_name == "ep.reservation_recorded":
        assert destination.is_dir() and list(destination.iterdir()) == []
        assert json.loads((work / "intent.json").read_text(encoding="utf-8"))["reservation"] is not None
    else:
        assert destination.is_dir()
        if checkpoint_name == "ep.published_unreceipted":
            assert not (work / "receipt.json").exists()
        else:
            assert (work / "receipt.json").exists()

    resumed = _publish(work, destination, "directory", force_method="reserve")
    assert resumed["state"] == "published"
    assert publish_module.reconcile(str(work), str(destination))["state"] == "published"


def test_read_only_publication_masks_all_write_bits_and_handles_read_only_root(tmp_path):
    work, _source, _stage, manifest = _directory_work(tmp_path, read_only_root=True)
    destination = tmp_path / "destination"

    result = _publish(work, destination, "directory", read_only=True)

    published = publish_module.read_published_manifest(str(work))["manifest"]
    assert result["state"] == "published"
    assert all(entry.get("mode", 0) & 0o222 == 0 for entry in published["entries"])
    assert stat.S_IMODE(destination.stat().st_mode) == (manifest["entries"][0]["mode"] & ~0o222)
    assert stat.S_IMODE((destination / "nested").stat().st_mode) == 0o551


def test_publication_restores_a_read_only_source_root_without_read_only_flag(tmp_path):
    work, _source, _stage, manifest = _directory_work(tmp_path, read_only_root=True)
    destination = tmp_path / "destination"

    result = _publish(work, destination, "directory", read_only=False)

    assert result["state"] == "published"
    assert stat.S_IMODE(destination.stat().st_mode) == manifest["entries"][0]["mode"] == 0o555


def test_publication_can_open_root_before_applying_a_mode_without_owner_read(tmp_path):
    work, _source, stage, manifest = _directory_work(tmp_path)
    manifest["entries"][0]["mode"] = 0o055
    (work / "manifest.json").write_bytes(canonical_json(manifest))
    stage.chmod(0o055)
    destination = tmp_path / "destination"
    try:
        result = _publish(work, destination, "directory", force_method="rename")
        assert stat.S_IMODE(destination.stat().st_mode) == 0o055
        assert result["receipt"]["inode"] == destination.stat().st_ino
    finally:
        for root in (stage, destination):
            if root.exists():
                root.chmod(0o700)


def test_compare_existing_matches_empty_directories_and_published_read_only_modes(tmp_path):
    empty_source = tmp_path / "empty-source"
    empty_destination = tmp_path / "empty-destination"
    empty_source.mkdir()
    empty_destination.mkdir()
    os.chmod(empty_source, 0o751)
    os.chmod(empty_destination, 0o751)
    source_doc = build_manifest(empty_source)["manifest"]

    empty_result = publish_module.compare_existing(str(empty_destination), source_doc, False)
    assert empty_result == {
        "same": True,
        "differences": [],
        "manifest_sha256": publish_module.manifest_sha256(source_doc),
    }

    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    (tree / "sub" / "file").write_text("payload", encoding="utf-8")
    doc = build_manifest(tree)["manifest"]
    read_only_dest = tmp_path / "read-only-dest"
    shutil.copytree(tree, read_only_dest)
    for root, dirs, files in os.walk(read_only_dest):
        for filename in files:
            os.chmod(Path(root) / filename, stat.S_IMODE((Path(root) / filename).stat().st_mode) & ~0o222)
        for dirname in dirs:
            os.chmod(Path(root) / dirname, stat.S_IMODE((Path(root) / dirname).stat().st_mode) & ~0o222)
    os.chmod(read_only_dest, stat.S_IMODE(read_only_dest.stat().st_mode) & ~0o222)

    assert publish_module.compare_existing(str(read_only_dest), doc, True)["same"] is True
    assert publish_module.compare_existing(str(read_only_dest), doc, False)["same"] is False


def test_compare_existing_reports_path_difference_kinds(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "missing").write_text("missing", encoding="utf-8")
    (source / "type").write_text("file", encoding="utf-8")
    (source / "size").write_text("long", encoding="utf-8")
    (source / "content").write_text("same-size", encoding="utf-8")
    os.symlink("target-a", source / "target")
    manifest = build_manifest(source)["manifest"]
    destination = tmp_path / "destination"
    destination.mkdir()
    (destination / "type").mkdir()
    (destination / "extra").write_text("extra", encoding="utf-8")
    (destination / "size").write_text("x", encoding="utf-8")
    (destination / "content").write_text("different", encoding="utf-8")
    os.symlink("target-b", destination / "target")

    result = publish_module.compare_existing(str(destination), manifest)

    assert result["same"] is False
    assert {item["kind"] for item in result["differences"]} == {"missing", "extra", "type", "size", "content", "target"}


def test_endpoint_ops_hold_the_work_directory_lock(tmp_path):
    work = Path(workdir.work_create(str(tmp_path), ATTEMPT, "receiver"))
    context = _Context()

    with workdir.operation_lock(str(work)):
        with pytest.raises(OpError) as raised:
            publish_module.OPS["publish_probe"]({"work_dir": str(work)}, context)

    assert raised.value.code == "busy"


def test_publication_operations_run_through_dispatcher_on_python38(tmp_path):
    python38 = find_python38()
    source = tmp_path / "source.bin"
    source.write_bytes(b"python 3.8 publication")
    work = Path(workdir.work_create(str(tmp_path), ATTEMPT, "receiver"))
    shutil.copyfile(source, work / "stage")
    destination = tmp_path / "destination.bin"
    script = """
import os
import sys
from hopcopy.endpoint.archive import build_manifest
from hopcopy.endpoint.manifest import canonical_json
from hopcopy.endpoint.publish import OPS
from hopcopy.endpoint.server import Dispatcher

source, work, destination = sys.argv[1:]
manifest = build_manifest(source)[\"manifest\"]
with open(os.path.join(work, \"manifest.json\"), \"wb\") as stream:
    stream.write(canonical_json(manifest))
dispatcher = Dispatcher(OPS, {\"protocol\": 1})
reply = dispatcher.handle({\"id\": 1, \"op\": \"publish\", \"args\": {
    \"work_dir\": work,
    \"attempt\": \"20261205T120000Z-0123abcd\",
    \"destination\": destination,
    \"shape\": \"file\",
    \"read_only\": False,
    \"force_method\": None,
}})
assert reply[\"ok\"], reply
assert reply[\"result\"][\"state\"] == \"published\"
"""
    environment = os.environ.copy()
    source_root = Path(__file__).resolve().parents[2] / "src"
    environment["PYTHONPATH"] = str(source_root) + os.pathsep + environment.get("PYTHONPATH", "")
    completed = subprocess.run(
        [python38, "-c", script, str(source), str(work), str(destination)],
        cwd=Path(__file__).resolve().parents[2],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode == 0, completed.stderr
    assert destination.read_bytes() == source.read_bytes()
