# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import copy
import io

import pytest

from hopcopy.common.actor import current_actor
from hopcopy.endpoint.archive import build_manifest
from hopcopy.endpoint.manifest import manifest_sha256
from hopcopy.receipts import build_compact_receipt, validate_compact_receipt


def _receipt(tmp_path, *, include_files=False, read_only=False):
    source = tmp_path / "source"
    (source / "sub").mkdir(parents=True, exist_ok=True)
    (source / "sub" / "a.txt").write_bytes(b"alpha")
    (source / "empty").mkdir(exist_ok=True)
    manifest = build_manifest(source)["manifest"]
    return build_compact_receipt(
        attempt="20261205T120000Z-0123abcd",
        origin={
            "workstation": "workstation1",
            "actor": {
                "kind": "agent",
                "login": "alice",
                "host": "workstation1",
                "tool": "hopcopy",
                "session": "s1",
                "model": "codex",
            },
        },
        source={"site": "local", "path": str(source), "account": "alice", "host": "host1"},
        destination={"site": "cluster1", "path": "/data/output", "account": "alice", "host": "cluster1.example.edu"},
        manifest=manifest,
        verified_at="2026-12-05T12:00:00Z",
        read_only=read_only,
        include_files=include_files,
    )


def test_build_compact_receipt_has_the_frozen_fields_and_published_manifest_digest(tmp_path):
    receipt = _receipt(tmp_path)

    assert set(receipt) == {
        "schema",
        "attempt",
        "origin",
        "source",
        "destination",
        "manifest_sha256",
        "file_count",
        "byte_count",
        "verified_at",
        "read_only",
    }
    assert receipt["schema"] == 1
    assert receipt["file_count"] == 1
    assert receipt["byte_count"] == len(b"alpha")
    assert validate_compact_receipt(receipt) == receipt


def test_compact_receipt_files_are_published_manifest_entries(tmp_path):
    result = _receipt(tmp_path, include_files=True, read_only=True)
    receipt = result["receipt"]
    files = result["files"]

    assert set(receipt) == {
        "schema",
        "attempt",
        "origin",
        "source",
        "destination",
        "manifest_sha256",
        "file_count",
        "byte_count",
        "verified_at",
        "read_only",
    }
    assert files[0]["path"] == "."
    assert all(entry.get("mode", 0) & 0o222 == 0 for entry in files)
    assert receipt["manifest_sha256"] == manifest_sha256({"schema": 1, "entries": files})
    assert validate_compact_receipt(result) == result


def test_compact_receipt_accepts_actor_record_from_common_actor(tmp_path):
    receipt = _receipt(tmp_path)
    actor = current_actor(env={"HOPCOPY_ACTOR": "tool=codex,session=session1,model=gpt-6"}, stdin=io.StringIO())
    receipt["origin"]["actor"] = actor

    assert validate_compact_receipt(receipt)["origin"]["actor"] == actor


def test_compact_receipt_refuses_a_plain_string_actor(tmp_path):
    receipt = _receipt(tmp_path)
    receipt["origin"]["actor"] = "tool=hopcopy,session=s1,model=codex"

    with pytest.raises(ValueError, match="origin.actor must be a caller record"):
        validate_compact_receipt(receipt)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda doc: doc.update(schema=2), "schema"),
        (lambda doc: doc.update(manifest_sha256="x"), "manifest_sha256"),
        (lambda doc: doc.update(file_count=True), "file_count"),
        (lambda doc: doc.update(read_only=1), "read_only"),
        (lambda doc: doc.update(unexpected=True), "unexpected or missing"),
    ],
)
def test_validate_compact_receipt_rejects_invalid_core_fields(tmp_path, change, message):
    receipt = copy.deepcopy(_receipt(tmp_path))
    change(receipt)

    with pytest.raises(ValueError, match=message):
        validate_compact_receipt(receipt)


def test_validate_compact_receipt_checks_file_counts_and_manifest_digest(tmp_path):
    result = copy.deepcopy(_receipt(tmp_path, include_files=True))
    result["receipt"]["file_count"] += 1
    with pytest.raises(ValueError, match="file count"):
        validate_compact_receipt(result)

    result = copy.deepcopy(_receipt(tmp_path, include_files=True))
    result["receipt"]["manifest_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="manifest_sha256"):
        validate_compact_receipt(result)


def test_build_compact_receipt_requires_a_boolean_read_only_setting(tmp_path):
    source = tmp_path / "source"
    source.write_bytes(b"x")
    manifest = build_manifest(source)["manifest"]

    with pytest.raises(ValueError, match="read_only"):
        build_compact_receipt(
            attempt="attempt",
            origin={
                "workstation": "w",
                "actor": {
                    "kind": "script",
                    "login": "alice",
                    "host": "workstation1",
                    "tool": None,
                    "session": None,
                    "model": None,
                },
            },
            source={"site": "local", "path": "/source", "account": "alice", "host": "host"},
            destination={"site": "cluster1", "path": "/dest", "account": "alice", "host": "host"},
            manifest=manifest,
            verified_at="2026-12-05T12:00:00Z",
            read_only="yes",
        )
