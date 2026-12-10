# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import getpass
import os
import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest

from hopcopy.endpoint import ops, relay, relayops, workdir
from support.relay import StandInRelay

ATTEMPT = "20261205T120000Z-abcdef01"


def _setup(tmp_path, monkeypatch):
    if shutil.which("rclone") is None:
        pytest.skip("rclone is not installed")
    standin = StandInRelay(tmp_path, "plain")
    monkeypatch.chdir("/")
    standin.config.chmod(0o600)
    facts = {
        "rclone": standin.binary,
        "config": str(standin.config),
        "remote": "standin",
        "root": os.path.relpath(standin.backing, "/"),
        "args": [],
        "secrets": {},
    }
    return standin, facts


@pytest.mark.rclone
def test_credential_check_uses_private_temporary_directory_before_work_exists(tmp_path, monkeypatch):
    standin, facts = _setup(tmp_path, monkeypatch)
    binary_dir = tmp_path / "bin"
    binary_dir.mkdir()
    binary = binary_dir / "rclone"
    binary.symlink_to(standin.binary)
    facts["rclone"] = "~/bin/rclone"
    facts["config"] = "$HOME/" + standin.config.relative_to(tmp_path).as_posix()
    monkeypatch.setattr(relay.tempfile, "tempdir", str(tmp_path))
    ctx = SimpleNamespace(hello={"home": str(tmp_path), "user": getpass.getuser()})

    result = ops.relay_check({"relay": facts}, ctx)

    assert result["ok"] is True
    assert not list(tmp_path.glob("hopcopy-check-*"))
    assert not list(tmp_path.glob("*.sender"))
    assert not list(tmp_path.glob("*.receiver"))


@pytest.mark.rclone
def test_payload_pack_and_single_file_metadata_are_written_once(tmp_path, monkeypatch):
    _standin, _facts = _setup(tmp_path, monkeypatch)
    attempt = workdir.work_create(str(tmp_path / "work"), ATTEMPT, "sender")
    source = tmp_path / "source.bin"
    source.write_bytes(b"file payload")
    checkpoints = []
    ctx = SimpleNamespace(checkpoint=checkpoints.append, hello={"test": {}})

    result = relayops.pack_payload({"path": str(source), "shape": "file", "selection": None, "work_dir": attempt}, ctx)

    assert (Path(attempt) / "payload").read_bytes() == b"file payload"
    assert result["bytes"] == len(b"file payload")
    assert result["manifest"]["entries"][0]["mode"] == source.stat().st_mode & 0o777
    assert (Path(attempt) / "manifest.json").is_file()


@pytest.mark.rclone
def test_upload_reports_partial_progress_from_rclone_stats(tmp_path, monkeypatch):
    standin, facts = _setup(tmp_path, monkeypatch)
    facts["args"] = ["--bwlimit", "512k"]
    work = workdir.work_create(str(tmp_path / "work"), ATTEMPT, "sender")
    payload = Path(work) / "payload"
    payload.write_bytes(os.urandom(2 * 1024 * 1024))
    seen = []
    ctx = SimpleNamespace(
        hello={"home": str(Path.home()), "user": getpass.getuser()},
        checkpoint=lambda name: seen.append(name),
    )

    ops.relay_upload(
        {"relay": facts, "work_dir": work, "prefix": ATTEMPT, "name": "payload", "local": str(payload)}, ctx
    )

    assert "ep.upload_partial" in seen
    assert standin.backing.joinpath(ATTEMPT, "payload").is_file()
