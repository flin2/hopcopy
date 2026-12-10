# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Direct-route streaming operations for endpoint sessions."""

import json
import os
import stat
import struct
import time

from . import archive, workdir
from .manifest import canonical_json, manifest_sha256
from .server import OpError


class _SocketWriter:
    def __init__(self, sock):
        self.sock = sock

    def write(self, data):
        self.sock.sendall(data)
        return len(data)

    def flush(self):
        return None


class _LimitedReader:
    def __init__(self, stream, remaining):
        self.stream = stream
        self.remaining = remaining

    def read(self, size=-1):
        if self.remaining <= 0:
            return b""
        amount = self.remaining if size is None or size < 0 else min(size, self.remaining)
        block = self.stream.read(amount)
        self.remaining -= len(block)
        return block


def _arguments(args, required, optional=()):
    if not isinstance(args, dict):
        raise OpError("bad_request", "operation arguments must be an object")
    missing = set(required) - set(args)
    extra = set(args) - set(required) - set(optional)
    if missing or extra:
        parts = []
        if missing:
            parts.append("missing arguments: " + ", ".join(sorted(missing)))
        if extra:
            parts.append("unexpected arguments: " + ", ".join(sorted(extra)))
        raise OpError("bad_request", "; ".join(parts))
    return args


def _progress(ctx, step, done, total):
    callback = getattr(ctx, "progress", None)
    if callback is not None:
        callback(step, done, total)


def _progress_sample(ctx, step, done, total):
    if total is not None and done == total:
        return
    _progress(ctx, step, done, total)


def send_stream(args, ctx):
    args = _arguments(args, ("path", "shape", "selection", "token"))
    if args["shape"] not in ("file", "directory"):
        raise OpError("bad_request", "shape must be 'file' or 'directory'")
    if args["shape"] == "file" and args["selection"] is not None:
        raise OpError("bad_request", "a single file cannot have a selection")
    channel = ctx.channel(args["token"])
    try:
        test = getattr(ctx, "hello", {}).get("test", {})
        if isinstance(test, dict) and test.get("sender_sleep"):
            try:
                delay = float(test["sender_sleep"])
            except (TypeError, ValueError) as exc:
                raise OpError("bad_request", "test switch sender_sleep must be seconds") from exc
            if delay < 0 or delay > 60:
                raise OpError("bad_request", "test switch sender_sleep must be between 0 and 60 seconds")
            marker = test.get("sender_sleep_marker")
            if marker:
                with open(marker, "w", encoding="utf-8") as output:
                    output.write("sleeping\n")
            time.sleep(delay)
        writer = _SocketWriter(channel)
        if args["shape"] == "directory":
            return archive.pack(args["path"], writer, args["selection"], checkpoint=ctx.checkpoint)
        try:
            before = os.lstat(args["path"])
        except OSError as exc:
            raise OpError("source_changed", f"source changed or vanished while packing: {args['path']}") from exc
        if not stat.S_ISREG(before.st_mode):
            raise OpError("source_changed", f"source changed or vanished while packing: {args['path']}")
        mode = stat.S_IMODE(before.st_mode) & archive.MODE_MASK
        header = json.dumps({"mode": mode}, sort_keys=True, separators=(",", ":")).encode("ascii")
        channel.sendall(struct.pack("!I", len(header)) + header)
        if isinstance(test, dict) and test.get("vanish_source_before_send"):
            os.unlink(args["path"])
        result = archive.send_file(args["path"], writer, checkpoint=ctx.checkpoint)
        if result["manifest"]["entries"][0]["mode"] != mode:
            raise OpError("source_changed", f"source changed or vanished while packing: {args['path']}")
        if isinstance(test, dict) and test.get("change_source_after_send"):
            with open(args["path"], "r+b") as source:
                first = source.read(1)
                source.seek(0)
                source.write(bytes([first[0] ^ 1]) if first else b"x")
                source.truncate()
        return result
    finally:
        channel.close()


def _remove_partial(work_dir):
    workdir.remove_stage(work_dir)
    manifest = os.path.join(work_dir, "manifest.json")
    try:
        os.unlink(manifest)
    except FileNotFoundError:
        pass


def _read_exact(stream, size):
    chunks = []
    remaining = size
    while remaining:
        block = stream.read(remaining)
        if not block:
            raise OpError("archive_invalid", "single-file stream ended before its metadata")
        chunks.append(block)
        remaining -= len(block)
    return b"".join(chunks)


def _corrupt_stage(stage, shape):
    target = stage
    if shape == "directory":
        target = None
        for directory, _dirs, files in os.walk(stage):
            for name in sorted(files):
                candidate = os.path.join(directory, name)
                if not os.path.islink(candidate):
                    target = candidate
                    break
            if target is not None:
                break
    if target is None:
        return
    os.chmod(target, 0o600)
    with open(target, "r+b") as output:
        first = output.read(1)
        output.seek(0)
        output.write(bytes([first[0] ^ 1]) if first else b"x")
        output.truncate()


def receive_stream(args, ctx):
    args = _arguments(args, ("work_dir", "attempt", "shape", "token"), ("bytes_total",))
    args.setdefault("bytes_total", None)
    if args["shape"] not in ("file", "directory"):
        raise OpError("bad_request", "shape must be 'file' or 'directory'")
    workdir._validate_attempt(args["attempt"])
    if os.path.basename(os.path.normpath(args["work_dir"])) != args["attempt"] + ".receiver":
        raise OpError("bad_request", "work directory does not belong to this attempt")
    channel = ctx.channel(args["token"])
    try:
        with workdir.operation_lock(args["work_dir"]):
            _remove_partial(args["work_dir"])
            stage = os.path.join(args["work_dir"], "stage")
            with channel.makefile("rb") as stream:
                _progress_sample(ctx, "transfer", 0, args["bytes_total"])
                if args["shape"] == "directory":
                    result = archive.unpack(
                        stream,
                        stage,
                        checkpoint=ctx.checkpoint,
                        progress=lambda done, total: _progress_sample(ctx, "transfer", done, total),
                        bytes_total=args["bytes_total"],
                    )
                else:
                    length = struct.unpack("!I", _read_exact(stream, 4))[0]
                    if length <= 0 or length > 128:
                        raise OpError("archive_invalid", "single-file stream metadata has an invalid size")
                    try:
                        metadata = json.loads(_read_exact(stream, length).decode("ascii"))
                    except (UnicodeError, ValueError) as exc:
                        raise OpError("archive_invalid", "single-file stream metadata is invalid") from exc
                    if not isinstance(metadata, dict) or set(metadata) != {"mode"}:
                        raise OpError("archive_invalid", "single-file stream metadata must contain only mode")
                    mode = metadata["mode"]
                    if isinstance(mode, bool) or not isinstance(mode, int) or mode < 0 or mode > archive.MODE_MASK:
                        raise OpError("archive_invalid", "single-file stream mode is invalid")
                    result = archive.receive_file(
                        stream,
                        stage,
                        checkpoint=ctx.checkpoint,
                        mode=mode,
                        progress=lambda done, total: _progress_sample(ctx, "transfer", done, total),
                        bytes_total=args["bytes_total"],
                    )
            _progress(ctx, "transfer", result["bytes"], result["bytes"])
            test = getattr(ctx, "hello", {}).get("test", {})
            if isinstance(test, dict) and test.get("corrupt_receiver"):
                _corrupt_stage(stage, args["shape"])
                observed = archive.build_manifest(stage, None)
                result["manifest"] = observed["manifest"]
                result["manifest_sha256"] = observed["manifest_sha256"]
                result["bytes"] = observed["bytes"]
                result["files"] = observed["files"]
            raw = canonical_json(result["manifest"])
            path = os.path.join(args["work_dir"], "manifest.json")
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            try:
                with os.fdopen(descriptor, "wb") as output:
                    descriptor = None
                    output.write(raw)
                    output.flush()
                    os.fsync(output.fileno())
            finally:
                if descriptor is not None:
                    os.close(descriptor)
            result["manifest_sha256"] = manifest_sha256(result["manifest"])
            return result
    finally:
        channel.close()


OPS = {"send_stream": send_stream, "receive_stream": receive_stream}
