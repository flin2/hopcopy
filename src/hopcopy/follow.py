# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Follow an attempt's persisted progress stream until it settles."""

from __future__ import annotations

import fcntl
import json
import os
import sys
import time
from pathlib import Path
from typing import NoReturn, TextIO

from .common.output import ToolError
from .contract import ERROR_CLASSES
from .plan import _load_config, replay_record
from .records import attempt_dir, is_attempt_id, load_record


def follow(attempt: str, *, json_output: bool = False, stdout: TextIO | None = None, stderr: TextIO | None = None):
    """Stream complete progress lines and return the copy-replay state."""
    out = sys.stdout if stdout is None else stdout
    err = sys.stderr if stderr is None else stderr
    config = _load_config()
    if not is_attempt_id(attempt):
        raise _not_found(attempt)
    directory = attempt_dir(attempt, config.state_dir)
    if not directory.is_dir() or not (directory / "record.json").is_file():
        raise _not_found(attempt)

    progress = directory / "progress.jsonl"
    offset = 0
    live = not json_output and bool(getattr(err, "isatty", lambda: False)())
    while True:
        offset = _emit_available(progress, offset, json_output, out, err, live)
        load_record(attempt, config.state_dir)
        if not attempt_is_busy(directory):
            break
        time.sleep(0.2)

    # The process that held the lock has stopped, so this read is the final tail.
    _emit_available(progress, offset, json_output, out, err, live)
    if live:
        err.write("\r\x1b[2K")
        err.flush()
    record = load_record(attempt, config.state_dir)
    return replay_record(record, request_id=record["request_id"])


def _emit_available(
    path: Path,
    offset: int,
    json_output: bool,
    out: TextIO,
    err: TextIO,
    live: bool,
) -> int:
    try:
        with path.open("rb") as stream:
            stream.seek(offset)
            chunk = stream.read()
    except FileNotFoundError:
        return offset
    complete = chunk.split(b"\n")
    # Reread an unterminated tail next time because the writer may discard it.
    offset += len(chunk) - len(complete.pop())
    for raw in complete:
        try:
            text = raw.decode("utf-8")
            event = json.loads(text, parse_constant=_reject_json_constant)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        if json_output:
            out.write(text + "\n")
            out.flush()
        elif live:
            _write_live(event, err)
    return offset


def _reject_json_constant(value: str) -> NoReturn:
    raise ValueError(f"invalid JSON constant {value}")


def _write_live(event: dict, stderr: TextIO) -> None:
    name = event.get("event")
    if not isinstance(name, str) or name == "phase" or "bytes_done" not in event:
        return
    total = "?" if event.get("bytes_total") is None else str(event["bytes_total"])
    stderr.write(f"\rHopCopy {name}: {event['bytes_done']}/{total} bytes")
    stderr.flush()


def attempt_is_busy(directory: Path) -> bool:
    """Probe an existing attempt lock without creating it or waiting."""
    lock_path = directory / "lock"
    try:
        descriptor = os.open(lock_path, os.O_RDWR | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        return False
    finally:
        os.close(descriptor)


def _not_found(attempt: str) -> ToolError:
    return ToolError(
        "attempt_not_found", f"attempt {attempt!r} was not found", exit_class=ERROR_CLASSES["attempt_not_found"]
    )
