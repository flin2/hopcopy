# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import hashlib
import io
import socket
import stat
from types import SimpleNamespace

import pytest

from hopcopy.endpoint.archive import receive_file, send_file
from hopcopy.endpoint.server import OpError
from hopcopy.endpoint.stream import receive_stream
from hopcopy.endpoint.workdir import operation_lock, work_create


def test_receive_file_without_expected_computes_manifest_and_preserves_mode(tmp_path):
    source = tmp_path / "source"
    source.write_bytes(b"streamed bytes")
    source.chmod(0o640)
    target = tmp_path / "target"
    output = io.BytesIO()
    sent = send_file(source, output)

    received = receive_file(io.BytesIO(output.getvalue()), target, mode=stat.S_IMODE(source.stat().st_mode))

    assert received["manifest"] == sent["manifest"]
    assert received["manifest_sha256"] == sent["manifest_sha256"]
    assert received["archive_sha256"] == hashlib.sha256(b"streamed bytes").hexdigest()
    assert target.read_bytes() == b"streamed bytes"


def test_receive_stream_holds_receiver_work_directory_lock(tmp_path):
    attempt = "20261206T120000Z-0123abcd"
    work_dir = work_create(str(tmp_path), attempt, "receiver")
    endpoint, controller = socket.socketpair()
    context = SimpleNamespace(channel=lambda _token: endpoint, hello={"test": {}})
    try:
        with operation_lock(work_dir):
            with pytest.raises(OpError) as raised:
                receive_stream(
                    {"work_dir": work_dir, "attempt": attempt, "shape": "directory", "token": "unused"}, context
                )
        assert raised.value.code == "busy"
    finally:
        endpoint.close()
        controller.close()
