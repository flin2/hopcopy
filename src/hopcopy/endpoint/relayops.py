# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Endpoint operations that prepare and verify relay payloads."""

import os
import stat

from . import archive, manifest, workdir
from .server import OpError


def _progress(ctx, step, done, total):
    callback = getattr(ctx, "progress", None)
    if callback is not None:
        callback(step, done, total)


def _progress_sample(ctx, step, done, total):
    if total is not None and done == total:
        return
    _progress(ctx, step, done, total)


def _arguments(args, required, optional=()):
    if not isinstance(args, dict):
        raise OpError("bad_request", "operation arguments must be an object")
    missing = set(required) - set(args)
    extra = set(args) - set(required) - set(optional)
    if missing or extra:
        raise OpError("bad_request", "invalid relay payload operation arguments")
    return args


def _write_manifest(work_dir, document):
    path = os.path.join(work_dir, "manifest.json")
    temporary = path + ".partial"
    raw = manifest.canonical_json(document)
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    except FileExistsError:
        os.unlink(temporary)
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(descriptor, "wb") as output:
            output.write(raw)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _remove_payload(work_dir, name):
    path = os.path.join(work_dir, name)
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode):
        raise OpError("bad_request", f"relay {name} path is not a regular file")
    os.unlink(path)


def _validate_sender_work_dir(path):
    if not isinstance(path, str) or not os.path.isabs(path):
        raise OpError("bad_request", "sender work directory must be an absolute path")
    basename = os.path.basename(os.path.normpath(path))
    attempt, separator, role = basename.rpartition(".")
    if not separator or role != "sender":
        raise OpError("bad_request", "sender work directory must be owned by a HopCopy attempt")
    try:
        workdir._validate_attempt(attempt)
    except OpError as exc:
        raise OpError("bad_request", "sender work directory must be owned by a HopCopy attempt") from exc
    if not workdir._marker_matches(path, attempt, role):
        raise OpError("bad_request", "sender work directory must be owned by a HopCopy attempt")


def _validate_receiver_work_dir(path):
    if not isinstance(path, str) or not os.path.isabs(path):
        raise OpError("bad_request", "receiver work directory must be an absolute path")
    basename = os.path.basename(os.path.normpath(path))
    attempt, separator, role = basename.rpartition(".")
    if not separator or role != "receiver":
        raise OpError("bad_request", "receiver work directory must be owned by a HopCopy attempt")
    try:
        workdir._validate_attempt(attempt)
    except OpError as exc:
        raise OpError("bad_request", "receiver work directory must be owned by a HopCopy attempt") from exc
    if not workdir._marker_matches(path, attempt, role):
        raise OpError("bad_request", "receiver work directory must be owned by a HopCopy attempt")


def pack_payload(args, ctx):
    args = _arguments(args, ("path", "shape", "selection", "work_dir"), ("bytes_total",))
    args.setdefault("bytes_total", None)
    if args["shape"] not in ("file", "directory"):
        raise OpError("bad_request", "shape must be 'file' or 'directory'")
    if args["shape"] == "file" and args["selection"] is not None:
        raise OpError("bad_request", "a single file cannot have a selection")
    _validate_sender_work_dir(args["work_dir"])
    with workdir.operation_lock(args["work_dir"]):
        payload = os.path.join(args["work_dir"], "payload")
        _remove_payload(args["work_dir"], "payload")
        _progress_sample(ctx, "pack", 0, args["bytes_total"])
        if args["shape"] == "directory":
            result = archive.pack(
                args["path"],
                payload,
                args["selection"],
                checkpoint=ctx.checkpoint,
                progress=lambda done, total: _progress_sample(ctx, "pack", done, total),
                bytes_total=args["bytes_total"],
            )
        else:
            result = archive.send_file(
                args["path"],
                payload,
                checkpoint=ctx.checkpoint,
                progress=lambda done, total: _progress_sample(ctx, "pack", done, total),
                bytes_total=args["bytes_total"],
            )
        _progress(ctx, "pack", result["bytes"], result["bytes"])
        _write_manifest(args["work_dir"], result["manifest"])
        return result


def unpack_payload(args, ctx):
    args = _arguments(args, ("work_dir",), ("bytes_total",))
    args.setdefault("bytes_total", None)
    _validate_receiver_work_dir(args["work_dir"])
    with workdir.operation_lock(args["work_dir"]):
        workdir.remove_stage(args["work_dir"])
        result = archive.unpack(
            os.path.join(args["work_dir"], "payload"),
            os.path.join(args["work_dir"], "stage"),
            checkpoint=ctx.checkpoint,
            progress=lambda done, total: _progress_sample(ctx, "unpack", done, total),
            bytes_total=args["bytes_total"],
        )
        _progress(ctx, "unpack", result["bytes"], result["bytes"])
        _write_manifest(args["work_dir"], result["manifest"])
        return result


def read_payload_manifest(args, ctx):
    args = _arguments(args, ("work_dir",))
    _validate_sender_work_dir(args["work_dir"])
    with workdir.operation_lock(args["work_dir"]):
        try:
            with open(os.path.join(args["work_dir"], "manifest.json"), "rb") as source:
                raw = source.read(64 * 1024 * 1024 + 1)
            if len(raw) > 64 * 1024 * 1024:
                raise ValueError("manifest exceeds the size limit")
            document = manifest.parse_manifest(raw)
        except (OSError, ValueError, OpError) as exc:
            raise OpError("archive_invalid", f"sender payload manifest is unavailable: {exc}") from exc
        return {"manifest": document}


def verify_file_payload(args, ctx):
    args = _arguments(args, ("work_dir", "expected"))
    _validate_receiver_work_dir(args["work_dir"])
    expected = args["expected"]
    if not isinstance(expected, dict) or not isinstance(expected.get("manifest"), dict):
        raise OpError("bad_request", "expected file manifest is invalid")
    entries = expected["manifest"].get("entries")
    if not isinstance(entries, list) or len(entries) != 1 or entries[0].get("path") != ".":
        raise OpError("bad_request", "expected file manifest must describe one file")
    with workdir.operation_lock(args["work_dir"]):
        stage = os.path.join(args["work_dir"], "stage")
        try:
            info = os.lstat(stage)
        except OSError as exc:
            raise OpError("archive_invalid", "downloaded single-file payload is missing") from exc
        if not stat.S_ISREG(info.st_mode):
            raise OpError("archive_invalid", "downloaded single-file payload is not a regular file")
        os.chmod(stage, entries[0]["mode"])
        observed = archive.build_manifest(stage, None)
        _write_manifest(args["work_dir"], observed["manifest"])
        observed["archive_sha256"] = observed["manifest"]["entries"][0]["sha256"]
        return observed


OPS = {
    "pack_payload": pack_payload,
    "read_payload_manifest": read_payload_manifest,
    "unpack_payload": unpack_payload,
    "verify_file_payload": verify_file_payload,
}
