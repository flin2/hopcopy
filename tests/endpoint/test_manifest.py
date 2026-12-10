# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import hashlib

import pytest

from hopcopy.endpoint.manifest import canonical_json, manifest_sha256, normalise_selection, parse_manifest
from hopcopy.endpoint.server import OpError


def test_canonical_json_and_digest_are_frozen():
    document = {
        "schema": 1,
        "entries": [
            {"path": ".", "type": "directory", "mode": 0o755},
            {
                "path": "a",
                "type": "file",
                "mode": 0o644,
                "size": 2,
                "sha256": "8f434346648f6b96df89dda901c5176b10a6d83961dd3c1ac88b59b2dc327aa4",
            },
        ],
    }

    expected = (
        b'{"entries":[{"mode":493,"path":".","type":"directory"},'
        b'{"mode":420,"path":"a","sha256":"8f434346648f6b96df89dda901c5176b10a6d83961dd3c1ac88b59b2dc327aa4",'
        b'"size":2,"type":"file"}],"schema":1}\n'
    )
    assert hashlib.sha256(b"hi").hexdigest() == document["entries"][1]["sha256"]
    assert canonical_json(document) == expected
    assert manifest_sha256(document) == "0009bcbb0329526a7127b083f2296a58a421e2a75be09c01f4aabb5be03d7266"
    assert parse_manifest(expected) == document


def test_manifest_paths_are_ordered_by_utf8_components():
    document = {
        "schema": 1,
        "entries": [
            {"path": ".", "type": "directory", "mode": 0o755},
            {"path": "a", "type": "directory", "mode": 0o755},
            {"path": "a/z", "type": "file", "mode": 0o644, "size": 0, "sha256": hashlib.sha256(b"").hexdigest()},
            {"path": "a0", "type": "directory", "mode": 0o755},
            {"path": "é", "type": "file", "mode": 0o600, "size": 0, "sha256": hashlib.sha256(b"").hexdigest()},
        ],
    }
    assert parse_manifest(canonical_json(document)) == document


def test_manifest_accepts_a_root_only_empty_directory():
    document = {"schema": 1, "entries": [{"path": ".", "type": "directory", "mode": 0o555}]}

    assert parse_manifest(canonical_json(document)) == document


@pytest.mark.parametrize(
    "raw",
    [
        b'{"schema":1,"schema":1,"entries":[]}',
        b'{"schema":1,"entries":[],"extra":true}',
        b'{"schema":true,"entries":[]}',
        b'{"schema":1,"entries":[{"path":".","type":"directory","mode":493,"extra":0}]}',
        b'{"schema":1,"entries":[{"path":".","type":"directory","mode":493},{"path":"a//b","type":"file","mode":420,"size":0,"sha256":"'
        + b"0" * 64
        + b'"}]}',
        b'{"schema":1,"entries":[{"path":".","type":"directory","mode":493},{"path":"b","type":"directory","mode":493},{"path":"a","type":"directory","mode":493}]}',
        b'{"schema":1,"entries":[{"path":".","type":"directory","mode":493},{"path":"a/b","type":"file","mode":420,"size":0,"sha256":"'
        + b"0" * 64
        + b'"}]}',
        b'{"schema":1,"entries":[{"path":".","type":"directory","mode":true}]}',
        b'{"schema":1,"entries":[{"path":".","type":"file","mode":420,"size":false,"sha256":"' + b"0" * 64 + b'"}]}',
        b'{"schema":1,"entries":[{"path":".","type":"file","mode":420,"size":0,"sha256":"' + b"A" * 64 + b'"}]}',
        b'{"schema":1,"entries":[{"path":".","type":"symlink","target":"link"}]}',
        b'{"schema":1,"entries":[{"path":".","type":"directory","mode":493},{"path":"a","type":"directory","mode":493},{"path":"a/b","type":"file","mode":420,"size":0,"sha256":"'
        + b"0" * 64
        + b'"},{"path":"a/b/c","type":"file","mode":420,"size":0,"sha256":"'
        + b"0" * 64
        + b'"}]}',
        b'{"schema":1,"entries":[{"path":".","type":"file","mode":420,"size":0,"sha256":"'
        + b"0" * 64
        + b'"},{"path":"a","type":"file","mode":420,"size":0,"sha256":"'
        + b"0" * 64
        + b'"}]}',
        b'{"schema":1,"entries":[{"path":".","type":"file","mode":420,"size":0,"sha256":"'
        + b"0" * 64
        + b'"},{"path":".","type":"file","mode":420,"size":0,"sha256":"'
        + b"0" * 64
        + b'"}]}',
        b'{"schema":1,"entries":[],"x":NaN}',
        b"\xff",
    ],
)
def test_parse_manifest_rejects_noncanonical_documents(raw):
    with pytest.raises(OpError) as raised:
        parse_manifest(raw)
    assert raised.value.code == "archive_invalid"


def test_parse_manifest_enforces_size_limit():
    with pytest.raises(OpError) as raised:
        parse_manifest(b" " * (64 * 1024 * 1024 + 1))
    assert raised.value.code == "archive_invalid"


def test_normalise_selection_deduplicates_reduces_and_sorts():
    assert normalise_selection(["d/file", "./d/", "d", "z", "d/file", "é", "a"]) == ["a", "d", "z", "é"]
    assert normalise_selection([]) == []


@pytest.mark.parametrize("path", ["", ".", "./", "/absolute", "../outside", "a/../b", "a//b", "a\x00b"])
def test_normalise_selection_rejects_invalid_entries(path):
    with pytest.raises(OpError) as raised:
        normalise_selection([path])
    assert raised.value.code == "selection_invalid"


def test_normalise_selection_requires_a_list_of_paths():
    with pytest.raises(OpError) as raised:
        normalise_selection("file")
    assert raised.value.code == "selection_invalid"


def test_normalise_selection_scales_to_large_flat_lists():
    paths = [f"file-{index:06d}" for index in range(100_000)]
    assert normalise_selection(paths) == paths
