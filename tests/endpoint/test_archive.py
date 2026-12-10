# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import errno
import hashlib
import io
import os
import stat
import subprocess
import tarfile
from pathlib import Path
from unittest import mock

import pytest

from hopcopy.endpoint import archive as archive_module
from hopcopy.endpoint.archive import build_manifest, pack, receive_file, send_file, unpack
from hopcopy.endpoint.manifest import canonical_json, normalise_selection
from hopcopy.endpoint.server import OpError
from support.py38 import find_python38
from support.trees import make_tree, snapshot


def _pack_bytes(source, selection=None):
    output = io.BytesIO()
    result = pack(source, output, selection=selection)
    return result, output.getvalue()


def _tar_info(name, kind, mode, size=0, linkname="", uid=0, gid=0, uname="", gname=""):
    info = tarfile.TarInfo(name)
    info.type = kind
    info.mode = mode
    info.size = size
    info.linkname = linkname
    info.uid = uid
    info.gid = gid
    info.uname = uname
    info.gname = gname
    info.mtime = 0
    return info


def _handmade_archive(members, document, root_mode=0o755):
    output = io.BytesIO()
    raw_manifest = canonical_json(document)
    with tarfile.open(fileobj=output, mode="w", format=tarfile.PAX_FORMAT) as archive:
        archive.addfile(_tar_info("payload", tarfile.DIRTYPE, root_mode))
        for name, kind, mode, content in members:
            if kind == tarfile.REGTYPE:
                payload = bytes(content)
                archive.addfile(_tar_info(name, kind, mode, len(payload)), io.BytesIO(payload))
            elif kind == tarfile.DIRTYPE:
                archive.addfile(_tar_info(name, kind, mode))
            elif kind in (tarfile.SYMTYPE, tarfile.LNKTYPE):
                archive.addfile(_tar_info(name, kind, mode, linkname=str(content)))
            else:
                archive.addfile(_tar_info(name, kind, mode))
        archive.addfile(
            _tar_info("hopcopy/manifest.json", tarfile.REGTYPE, 0o600, len(raw_manifest)), io.BytesIO(raw_manifest)
        )
    return output.getvalue()


def _file_entry(path, content, mode=0o600):
    return {
        "path": path,
        "type": "file",
        "mode": mode,
        "size": len(content),
        "sha256": hashlib.sha256(content).hexdigest(),
    }


def _dir_entry(path, mode=0o755):
    return {"path": path, "type": "directory", "mode": mode}


class _OnePassReader:
    """A stream that records its forward-only reads and cannot be rewound."""

    def __init__(self, content):
        self.stream = io.BytesIO(content)
        self.read_calls = 0
        self.bytes_read = 0

    def read(self, size=-1):
        self.read_calls += 1
        data = self.stream.read(size)
        self.bytes_read += len(data)
        return data

    def seek(self, *_args):
        raise AssertionError("archive reader must not seek")


def test_selection_packs_selected_paths_with_their_parents(tmp_path):
    source = tmp_path / "source"
    (source / "keep" / "inner").mkdir(parents=True)
    (source / "keep" / "inner" / "a.txt").write_text("a", encoding="utf-8")
    (source / "keep" / "skip.txt").write_text("skip", encoding="utf-8")
    (source / "top.txt").write_text("top", encoding="utf-8")
    (source / "other").mkdir()
    (source / "other" / "b.txt").write_text("b", encoding="utf-8")
    os.chmod(source / "keep", 0o750)

    result, archive_bytes = _pack_bytes(source, selection=["keep/inner", "./top.txt/"])
    assert normalise_selection(["keep/inner", "./top.txt/"]) == ["keep/inner", "top.txt"]
    assert [entry["path"] for entry in result["manifest"]["entries"]] == [
        ".",
        "keep",
        "keep/inner",
        "keep/inner/a.txt",
        "top.txt",
    ]
    stage = tmp_path / "out"
    unpack(io.BytesIO(archive_bytes), stage)
    found = sorted(str(path.relative_to(stage)) for path in stage.rglob("*"))
    assert found == ["keep", "keep/inner", "keep/inner/a.txt", "top.txt"]
    assert stat.S_IMODE((stage / "keep").stat().st_mode) == 0o750


def test_selection_errors_and_empty_selection_semantics(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "top.txt").write_text("top", encoding="utf-8")
    cases = [
        ("missing", ["nope"], "selection_missing"),
        ("traversal", ["../outside"], "selection_invalid"),
        ("root", ["."], "selection_invalid"),
        ("through-file", ["top.txt/x"], "selection_missing"),
    ]
    for label, selection, code in cases:
        with pytest.raises(OpError) as raised:
            pack(source, io.BytesIO(), selection=selection)
        assert raised.value.code == code, label

    empty, _archive = _pack_bytes(source, selection=[])
    assert [entry["path"] for entry in empty["manifest"]["entries"]] == ["."]
    assert empty["files"] == 0


def test_overlapping_selection_packs_each_path_once(tmp_path):
    source = tmp_path / "source"
    (source / "keep" / "inner").mkdir(parents=True)
    (source / "keep" / "inner" / "a.txt").write_text("a", encoding="utf-8")
    (source / "keep" / "skip.txt").write_text("skip", encoding="utf-8")
    (source / "empty").mkdir()
    result, _archive = _pack_bytes(source, selection=["keep", "keep/inner/a.txt", "empty"])
    paths = [entry["path"] for entry in result["manifest"]["entries"]]
    assert len(paths) == len(set(paths))
    assert paths == [".", "empty", "keep", "keep/inner", "keep/inner/a.txt", "keep/skip.txt"]
    assert result["files"] == 2
    assert result["bytes"] == len(b"a") + len(b"skip")


def test_one_file_selection_manifest_includes_its_ancestors_and_root(tmp_path):
    source = tmp_path / "source"
    target = source / "d" / "deep" / "file"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"payload")
    os.chmod(source / "d", 0o751)
    os.chmod(source / "d" / "deep", 0o711)

    result, _archive = _pack_bytes(source, selection=["d/deep/file"])
    assert result["manifest"]["entries"] == [
        _dir_entry(".", stat.S_IMODE(source.stat().st_mode)),
        _dir_entry("d", 0o751),
        _dir_entry("d/deep", 0o711),
        _file_entry("d/deep/file", b"payload", stat.S_IMODE(target.stat().st_mode)),
    ]


def test_pack_then_unpack_preserves_tree_and_reads_archive_once(tmp_path):
    source = make_tree(tmp_path / "source", marker="manifest test")
    os.chmod(source, 0o711)
    packed, archive_bytes = _pack_bytes(source)
    stage = tmp_path / "stage"
    counted = _OnePassReader(archive_bytes)

    received = unpack(counted, stage)

    assert received["manifest"] == packed["manifest"]
    assert received["manifest_sha256"] == packed["manifest_sha256"]
    assert received["archive_sha256"] == packed["archive_sha256"]
    assert received["bytes"] == packed["bytes"]
    assert received["files"] == packed["files"]
    assert snapshot(stage) == snapshot(source)
    assert counted.bytes_read == len(archive_bytes)
    assert counted.read_calls > 0
    assert counted.stream.tell() == len(archive_bytes)


def test_build_manifest_matches_pack_for_a_directory_and_reads_each_file_once(tmp_path, monkeypatch):
    source = make_tree(tmp_path / "source", marker="hash only")
    packed, _archive_bytes = _pack_bytes(source)
    read_counts = {"bytes": 0}
    original_read = archive_module._HashingReader.read

    def counted_read(reader, size=-1):
        result = original_read(reader, size)
        read_counts["bytes"] += len(result)
        return result

    monkeypatch.setattr(archive_module._HashingReader, "read", counted_read)
    result = build_manifest(source)

    expected_bytes = sum(entry["size"] for entry in packed["manifest"]["entries"] if entry["type"] == "file")
    assert result["manifest"] == packed["manifest"]
    assert result["manifest_sha256"] == packed["manifest_sha256"]
    assert result["bytes"] == expected_bytes
    assert result["files"] == packed["files"]
    assert read_counts["bytes"] == expected_bytes


def test_build_manifest_describes_a_single_file_at_the_root(tmp_path):
    source = tmp_path / "source.bin"
    source.write_bytes(b"single payload")
    os.chmod(source, 0o640)

    result = build_manifest(source)

    assert result["manifest"] == {
        "schema": 1,
        "entries": [_file_entry(".", b"single payload", 0o640)],
    }
    assert result["bytes"] == len(b"single payload")
    assert result["files"] == 1


def test_build_manifest_reads_a_single_file_once(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"single payload")
    read_counts = {"bytes": 0}
    original_fdopen = archive_module.os.fdopen

    class CountingReader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def read(self, size=-1):
            value = self.stream.read(size)
            read_counts["bytes"] += len(value)
            return value

        def close(self):
            self.stream.close()

    def wrapped_fdopen(*args, **kwargs):
        stream = original_fdopen(*args, **kwargs)
        mode = kwargs.get("mode", args[1] if len(args) > 1 else "")
        return CountingReader(stream) if mode == "rb" else stream

    monkeypatch.setattr(archive_module.os, "fdopen", wrapped_fdopen)

    result = build_manifest(source)

    assert result["bytes"] == len(b"single payload")
    assert read_counts["bytes"] == len(b"single payload")


def test_build_manifest_supports_an_empty_directory_root(tmp_path):
    source = tmp_path / "empty"
    source.mkdir(mode=0o751)
    os.chmod(source, 0o751)

    result = build_manifest(source)

    assert result["manifest"] == {"schema": 1, "entries": [_dir_entry(".", 0o751)]}
    assert result["files"] == 0
    assert result["bytes"] == 0


def test_empty_directory_manifest_round_trips_through_the_archive(tmp_path):
    source = tmp_path / "empty-source"
    source.mkdir()
    os.chmod(source, 0o751)
    packed, archive_bytes = _pack_bytes(source)
    stage = tmp_path / "stage"

    received = unpack(io.BytesIO(archive_bytes), stage)

    assert received["manifest"] == packed["manifest"]
    assert stat.S_IMODE(stage.stat().st_mode) == 0o751
    assert list(stage.iterdir()) == []


def test_build_manifest_detects_a_file_changed_during_its_hash_pass(tmp_path, monkeypatch):
    source = tmp_path / "source.bin"
    source.write_bytes(b"before")
    original_fdopen = archive_module.os.fdopen
    changed = {"done": False}

    class MutatingReader:
        def __init__(self, stream):
            self.stream = stream

        def __enter__(self):
            self.stream.__enter__()
            return self

        def __exit__(self, *args):
            return self.stream.__exit__(*args)

        def read(self, size=-1):
            value = self.stream.read(size)
            if value and not changed["done"]:
                changed["done"] = True
                source.write_bytes(b"changed")
            return value

        def close(self):
            self.stream.close()

    def wrapped_fdopen(*args, **kwargs):
        stream = original_fdopen(*args, **kwargs)
        return MutatingReader(stream) if kwargs.get("mode", args[1] if len(args) > 1 else "") == "rb" else stream

    monkeypatch.setattr(archive_module.os, "fdopen", wrapped_fdopen)
    with pytest.raises(OpError) as raised:
        build_manifest(source)
    assert raised.value.code == "source_changed"


def test_pack_checkpoint_stops_after_first_file_member(tmp_path):
    source = tmp_path / "source"
    (source / "a").mkdir(parents=True)
    (source / "a" / "file").write_bytes(b"payload")
    (source / "z").write_bytes(b"later")
    output = io.BytesIO()
    reached = []

    def stop(name):
        reached.append(name)
        raise RuntimeError("checkpoint stopped")

    with pytest.raises(RuntimeError, match="checkpoint stopped"):
        pack(source, output, checkpoint=stop)
    assert reached == ["ep.pack_partial"]
    with tarfile.open(fileobj=io.BytesIO(output.getvalue()), mode="r:") as archive:
        assert [member.name for member in archive.getmembers()] == ["payload", "payload/a", "payload/a/file"]


def test_pack_checkpoint_without_files_stops_after_first_child(tmp_path):
    source = tmp_path / "source"
    (source / "a").mkdir(parents=True)
    (source / "b").mkdir()
    output = io.BytesIO()
    with pytest.raises(RuntimeError, match="checkpoint stopped"):
        pack(source, output, checkpoint=lambda _name: (_ for _ in ()).throw(RuntimeError("checkpoint stopped")))
    with tarfile.open(fileobj=io.BytesIO(output.getvalue()), mode="r:") as archive:
        assert [member.name for member in archive.getmembers()] == ["payload", "payload/a"]


def test_unpack_checkpoint_leaves_private_partial_stage(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_bytes(b"payload")
    os.symlink("outside", source / "link")
    _result, archive_bytes = _pack_bytes(source)
    stage = tmp_path / "stage"
    reached = []

    def stop(name):
        reached.append(name)
        raise RuntimeError("checkpoint stopped")

    with pytest.raises(RuntimeError, match="checkpoint stopped"):
        unpack(io.BytesIO(archive_bytes), stage, checkpoint=stop)
    assert reached == ["ep.unpack_partial"]
    assert stat.S_IMODE(stage.stat().st_mode) == 0o700
    assert (stage / "file").read_bytes() == b"payload"
    assert stat.S_IMODE((stage / "file").stat().st_mode) == 0o600
    assert not (stage / "link").exists()
    assert not (tmp_path / "outside").exists()


def test_receive_file_checkpoint_leaves_flushed_partial_file(tmp_path):
    destination = tmp_path / "received"
    content = b"x" * (archive_module.CHUNK_SIZE + 10)
    expected = _file_entry(".", content, 0o644)
    reached = []

    def stop(name):
        reached.append(name)
        raise RuntimeError("checkpoint stopped")

    with pytest.raises(RuntimeError, match="checkpoint stopped"):
        receive_file(io.BytesIO(content), destination, expected, checkpoint=stop)
    assert reached == ["ep.file_partial"]
    assert destination.stat().st_size == archive_module.CHUNK_SIZE
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600


def test_stage_write_enospc_maps_to_no_space(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_bytes(b"payload")
    expected, archive_bytes = _pack_bytes(source)
    stage = tmp_path / "stage"
    one_file = expected["manifest"]["entries"][1]

    def full(_output, _block):
        raise OSError(errno.ENOSPC, "disk full")

    with mock.patch.object(archive_module, "_write_stage_bytes", side_effect=full):
        with pytest.raises(OpError) as raised:
            unpack(io.BytesIO(archive_bytes), stage)
    assert raised.value.code == "no_space"
    assert str(stage) in raised.value.message

    destination = tmp_path / "received"
    with mock.patch.object(archive_module, "_write_stage_bytes", side_effect=full):
        with pytest.raises(OpError) as raised:
            receive_file(io.BytesIO(b"payload"), destination, {**one_file, "path": "."})
    assert raised.value.code == "no_space"
    assert str(destination) in raised.value.message


def test_stage_write_non_space_oserror_is_not_archive_invalid(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_bytes(b"payload")
    expected, archive_bytes = _pack_bytes(source)
    entry = {**expected["manifest"]["entries"][1], "path": "."}

    def io_error(_output, _block):
        raise OSError(errno.EIO, "write failed")

    with mock.patch.object(archive_module, "_write_stage_bytes", side_effect=io_error):
        with pytest.raises(OSError) as raised:
            unpack(io.BytesIO(archive_bytes), tmp_path / "stage")
    assert raised.value.errno == errno.EIO

    with mock.patch.object(archive_module, "_write_stage_bytes", side_effect=io_error):
        with pytest.raises(OSError) as raised:
            receive_file(io.BytesIO(b"payload"), tmp_path / "received", entry)
    assert raised.value.errno == errno.EIO


def test_preexisting_unpack_stage_and_file_destination_are_bad_requests(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_bytes(b"payload")
    packed, archive_bytes = _pack_bytes(source)

    stage = tmp_path / "stage"
    stage.mkdir()
    with pytest.raises(OpError) as raised:
        unpack(io.BytesIO(archive_bytes), stage)
    assert raised.value.code == "bad_request"
    assert list(stage.iterdir()) == []

    destination = tmp_path / "received"
    destination.write_bytes(b"keep")
    with pytest.raises(OpError) as raised:
        receive_file(io.BytesIO(b"payload"), destination, {**packed["manifest"]["entries"][1], "path": "."})
    assert raised.value.code == "bad_request"
    assert destination.read_bytes() == b"keep"


def test_archive_layout_is_canonical_and_zeroes_owner_fields(tmp_path):
    source = make_tree(tmp_path / "source")
    result, archive_bytes = _pack_bytes(source)
    with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:") as archive:
        members = archive.getmembers()
    expected_names = ["payload"] + [
        "payload/" + entry["path"] for entry in result["manifest"]["entries"] if entry["path"] != "."
    ]
    expected_names.append("hopcopy/manifest.json")
    assert [member.name for member in members] == expected_names
    assert all((member.uid, member.gid, member.uname, member.gname) == (0, 0, "", "") for member in members)
    assert [member.mode for member in members[:-1]] == [
        entry["mode"] if entry["type"] != "symlink" else 0o777 for entry in result["manifest"]["entries"]
    ]
    assert members[-1].mode == 0o600


def test_send_and_receive_single_file_without_tar(tmp_path):
    source = tmp_path / "single file"
    source.write_bytes(b"one streamed file")
    os.chmod(source, 0o640)
    output = io.BytesIO()
    sent = send_file(source, output)
    assert output.getvalue() == source.read_bytes()
    assert sent["manifest"]["entries"] == [_file_entry(".", b"one streamed file", 0o640)]
    assert sent["archive_sha256"] == hashlib.sha256(output.getvalue()).hexdigest()

    destination = tmp_path / "received"
    received = receive_file(io.BytesIO(output.getvalue()), destination, sent["manifest"]["entries"][0])
    assert received["manifest"] == sent["manifest"]
    assert destination.read_bytes() == source.read_bytes()
    assert stat.S_IMODE(destination.stat().st_mode) == 0o640


def test_receive_file_hash_mismatch_keeps_private_exclusive_file(tmp_path):
    destination = tmp_path / "received"
    expected = _file_entry(".", b"expected", 0o644)
    with pytest.raises(OpError) as raised:
        receive_file(io.BytesIO(b"changed"), destination, expected)
    assert raised.value.code == "verification_mismatch"
    assert destination.read_bytes() == b"changed"
    assert stat.S_IMODE(destination.stat().st_mode) == 0o600


def test_archive_content_checksum_mismatch_is_rejected_in_private_stage(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_bytes(b"payload-value")
    packed, archive_bytes = _pack_bytes(source)
    offset = archive_bytes.rfind(b"payload-value")
    assert offset >= 0
    changed = archive_bytes[:offset] + b"qayload-value" + archive_bytes[offset + len(b"payload-value") :]
    assert hashlib.sha256(changed).hexdigest() != packed["archive_sha256"]
    stage = tmp_path / "stage"
    with pytest.raises(OpError) as raised:
        unpack(io.BytesIO(changed), stage)
    assert raised.value.code == "verification_mismatch"
    assert stage.is_dir()
    assert stat.S_IMODE(stage.stat().st_mode) == 0o700
    assert (stage / "file").read_bytes() == b"qayload-value"


def test_truncated_archive_is_rejected_and_stage_stays_private(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_bytes(b"x" * 10000)
    _result, archive_bytes = _pack_bytes(source)
    stage = tmp_path / "stage"
    with pytest.raises(OpError) as raised:
        unpack(io.BytesIO(archive_bytes[: len(archive_bytes) // 2]), stage)
    assert raised.value.code == "archive_invalid"
    assert stage.is_dir()
    assert stat.S_IMODE(stage.stat().st_mode) == 0o700


def test_archive_traversal_is_rejected(tmp_path):
    document = {"schema": 1, "entries": [_dir_entry(".")]}
    archive_bytes = _handmade_archive([("payload/../../escape", tarfile.REGTYPE, 0o600, b"bad")], document)
    stage = tmp_path / "stage"
    with pytest.raises(OpError) as raised:
        unpack(io.BytesIO(archive_bytes), stage)
    assert raised.value.code == "archive_invalid"
    assert not (tmp_path.parent / "escape").exists()
    assert stat.S_IMODE(stage.stat().st_mode) == 0o700


def test_symlink_cannot_be_used_as_an_extraction_parent(tmp_path):
    payload = b"bad"
    document = {
        "schema": 1,
        "entries": [
            _dir_entry("."),
            {"path": "parent", "type": "symlink", "target": "outside"},
            _file_entry("parent/child", payload),
        ],
    }
    archive_bytes = _handmade_archive(
        [
            ("payload/parent", tarfile.SYMTYPE, 0o777, "outside"),
            ("payload/parent/child", tarfile.REGTYPE, 0o600, payload),
        ],
        document,
    )
    with pytest.raises(OpError, match="non-directory parent") as raised:
        unpack(io.BytesIO(archive_bytes), tmp_path / "stage")
    assert raised.value.code == "archive_invalid"
    assert not (tmp_path / "outside").exists()


def test_hardlink_member_is_rejected(tmp_path):
    document = {"schema": 1, "entries": [_dir_entry("."), _file_entry("hard", b"x")]}
    archive_bytes = _handmade_archive([("payload/hard", tarfile.LNKTYPE, 0o600, "payload/other")], document)
    with pytest.raises(OpError) as raised:
        unpack(io.BytesIO(archive_bytes), tmp_path / "stage")
    assert raised.value.code == "archive_invalid"


def test_duplicate_archive_member_is_rejected(tmp_path):
    document = {"schema": 1, "entries": [_dir_entry("."), _file_entry("same", b"x")]}
    archive_bytes = _handmade_archive(
        [
            ("payload/same", tarfile.REGTYPE, 0o600, b"x"),
            ("payload/same", tarfile.REGTYPE, 0o600, b"x"),
        ],
        document,
    )
    with pytest.raises(OpError, match="duplicate archive member") as raised:
        unpack(io.BytesIO(archive_bytes), tmp_path / "stage")
    assert raised.value.code == "archive_invalid"


def test_interrupted_extraction_preserves_stage_and_retry_succeeds(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_text("payload", encoding="utf-8")
    _result, archive_bytes = _pack_bytes(source)
    stage = tmp_path / "stage"
    original = archive_module._write_file_member

    def interrupt(_archive, _member, _stage_fd, relative, _stage_path):
        (stage / relative).write_bytes(b"partial")
        raise OpError("archive_invalid", f"simulated interruption at {relative}")

    with mock.patch.object(archive_module, "_write_file_member", side_effect=interrupt):
        with pytest.raises(OpError, match="simulated interruption"):
            unpack(io.BytesIO(archive_bytes), stage)
    assert stage.is_dir()
    assert stat.S_IMODE(stage.stat().st_mode) == 0o700
    assert (stage / "file").read_bytes() == b"partial"

    retry_stage = tmp_path / "retry-stage"
    assert unpack(io.BytesIO(archive_bytes), retry_stage)["files"] == 1
    assert (retry_stage / "file").read_text(encoding="utf-8") == "payload"
    assert original is not None


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFO files are not available on this platform")
def test_pack_refuses_special_files(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    os.mkfifo(source / "pipe")
    with pytest.raises(OpError, match="unsupported special source entry") as raised:
        pack(source, io.BytesIO())
    assert raised.value.code == "unsupported_source"


def test_pack_detects_source_changes_during_archive_write(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    payload = source / "file"
    payload.write_text("before", encoding="utf-8")
    output = io.BytesIO()
    original = archive_module._HashingReader.read
    changed = False

    def mutate_once(reader, size=-1):
        nonlocal changed
        if not changed:
            changed = True
            payload.write_text("changed while packing", encoding="utf-8")
        return original(reader, size)

    with mock.patch.object(archive_module._HashingReader, "read", new=mutate_once):
        with pytest.raises(OpError, match="source changed") as raised:
            pack(source, output)
    assert raised.value.code == "source_changed"
    assert payload.read_text(encoding="utf-8") == "changed while packing"
    assert output.getvalue()


def test_posix_names_are_not_filtered_as_windows_names(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    names = ("CON", "a:b", "back\\slash", "trailing.")
    for name in names:
        (source / name).write_text(name, encoding="utf-8")
    _result, archive_bytes = _pack_bytes(source)
    stage = tmp_path / "stage"
    unpack(io.BytesIO(archive_bytes), stage)
    for name in names:
        assert (stage / name).read_text(encoding="utf-8") == name


def test_pack_rejects_unordered_members_and_nonzero_archive_trailer(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "a").write_bytes(b"a")
    result, archive_bytes = _pack_bytes(source)
    members = [
        ("payload/z", tarfile.REGTYPE, 0o600, b"z"),
        ("payload/a", tarfile.REGTYPE, 0o600, b"a"),
    ]
    document = {"schema": 1, "entries": [_dir_entry("."), _file_entry("a", b"a"), _file_entry("z", b"z")]}
    unordered = _handmade_archive(members, document)
    with pytest.raises(OpError) as raised:
        unpack(io.BytesIO(unordered), tmp_path / "unordered")
    assert raised.value.code == "archive_invalid"

    damaged_trailer = archive_bytes + b"not end blocks"
    with pytest.raises(OpError) as raised:
        unpack(io.BytesIO(damaged_trailer), tmp_path / "trailer")
    assert raised.value.code == "archive_invalid"
    assert result["archive_sha256"] != hashlib.sha256(damaged_trailer).hexdigest()


def test_endpoint_functions_run_through_dispatcher_on_python38(tmp_path):
    python38 = find_python38()
    source = tmp_path / "source"
    source.mkdir()
    (source / "file").write_text("python 3.8 endpoint", encoding="utf-8")
    stage = tmp_path / "stage"
    script = """
import io
import sys
from hopcopy.endpoint.archive import pack, unpack
from hopcopy.endpoint.server import Dispatcher

source, stage = sys.argv[1], sys.argv[2]
archive_bytes = []

def pack_op(args, ctx):
    output = io.BytesIO()
    result = pack(args["source"], output)
    archive_bytes.append(output.getvalue())
    return result

dispatcher = Dispatcher({"pack": pack_op}, {"protocol": 1})
packed = dispatcher.handle({"id": 1, "op": "pack", "args": {"source": source}})
assert packed["ok"]

def unpack_op(args, ctx):
    return unpack(io.BytesIO(archive_bytes[0]), args["stage"])

dispatcher = Dispatcher({"unpack": unpack_op}, {"protocol": 1})
received = dispatcher.handle({"id": 2, "op": "unpack", "args": {"stage": stage}})
assert received["ok"]
assert received["result"]["manifest_sha256"] == packed["result"]["manifest_sha256"]
"""
    environment = os.environ.copy()
    source_root = Path(__file__).resolve().parents[2] / "src"
    environment["PYTHONPATH"] = str(source_root) + os.pathsep + environment.get("PYTHONPATH", "")
    completed = subprocess.run(
        [python38, "-c", script, str(source), str(stage)],
        cwd=Path(__file__).resolve().parents[2],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    assert (stage / "file").read_text(encoding="utf-8") == "python 3.8 endpoint"
