# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Attempt progress events and their command-line presentation."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any

from .common.output import observed_at
from .records import attempt_dir

_sink: ProgressSink | None = None
_json_output = False
_stderr: Any = None


class ProgressSink:
    def __init__(self, attempt: str, state_dir: str | Path, json_output: bool, stderr: Any, phase: str) -> None:
        self.attempt = attempt
        self.path = attempt_dir(attempt, state_dir) / "progress.jsonl"
        self.json_output = json_output
        self.stderr = stderr
        self.file_enabled = True
        self.stdout_enabled = True
        self.stderr_enabled = True
        try:
            self.live = not json_output and bool(getattr(stderr, "isatty", lambda: False)())
        except Exception:
            self.live = False
            self.stderr_enabled = False
        self.lock = threading.RLock()
        self.last_time: dict[str, float] = {}
        self.final_samples: dict[str, tuple[int, int | None]] = {}
        self.current_phase = phase

    def emit(self, event: str, phase: str, bytes_done: int | None, bytes_total: int | None) -> None:
        value = {
            "schema": 1,
            "event": event,
            "attempt": self.attempt,
            "phase": phase,
            "bytes_done": bytes_done,
            "bytes_total": bytes_total,
            "time": observed_at(),
        }
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        with self.lock:
            if self.file_enabled:
                try:
                    self._append_file_line(raw)
                except Exception:
                    self.file_enabled = False
            if self.json_output and self.stdout_enabled:
                try:
                    sys.stdout.write(raw + "\n")
                    sys.stdout.flush()
                except Exception:
                    self.stdout_enabled = False
            elif self.live and self.stderr_enabled and event != "phase":
                total = "?" if bytes_total is None else str(bytes_total)
                try:
                    self.stderr.write(f"\rHopCopy {event}: {bytes_done}/{total} bytes")
                    self.stderr.flush()
                except Exception:
                    self.stderr_enabled = False

    def _append_file_line(self, raw: str) -> None:
        with self.path.open("a+b") as output:
            output.seek(0, os.SEEK_END)
            end = output.tell()
            if end:
                output.seek(end - 1)
                if output.read(1) != b"\n":
                    position = end
                    while position:
                        start = max(0, position - 8192)
                        output.seek(start)
                        chunk = output.read(position - start)
                        newline = chunk.rfind(b"\n")
                        if newline >= 0:
                            output.truncate(start + newline + 1)
                            break
                        position = start
                    else:
                        output.truncate(0)
            output.seek(0, os.SEEK_END)
            remaining = memoryview((raw + "\n").encode("utf-8"))
            while remaining:
                written = output.write(remaining)
                if written is None or written <= 0:
                    raise OSError("short write to progress file")
                remaining = remaining[written:]
            output.flush()

    def report(self, step: str, phase: str, bytes_done: int, bytes_total: int | None) -> None:
        if bytes_total is not None and bytes_done > bytes_total:
            bytes_total = None
        sample = (bytes_done, bytes_total)
        final = bytes_total is not None and bytes_done >= bytes_total
        if final and self.final_samples.get(step) == sample:
            return
        now = time.monotonic()
        last = self.last_time.get(step)
        if last is not None and not final and now - last < 1.0:
            return
        self.last_time[step] = now
        if final:
            self.final_samples[step] = sample
        self.emit(step, phase, bytes_done, bytes_total)

    def phase_saved(self, phase: str) -> None:
        self.current_phase = phase
        self.emit("phase", phase, None, None)

    def callback(self, step: str, phase: str | None = None):
        return lambda _step, done, total: self.report(step, self.current_phase if phase is None else phase, done, total)

    def finish(self) -> None:
        if self.live and self.stderr_enabled:
            try:
                self.stderr.write("\r\x1b[2K")
                self.stderr.flush()
            except Exception:
                self.stderr_enabled = False


def configure(json_output: bool, stderr: Any = None) -> None:
    global _json_output, _stderr
    _json_output = json_output
    _stderr = sys.stderr if stderr is None else stderr


def begin(
    attempt: str, state_dir: str | Path, phase: str = "created", *, json_output: bool | None = None
) -> ProgressSink:
    global _sink
    _sink = ProgressSink(
        attempt, state_dir, _json_output if json_output is None else json_output, _stderr or sys.stderr, phase
    )
    return _sink


def current() -> ProgressSink | None:
    return _sink


def phase_saved(record: dict[str, Any] | str) -> None:
    if _sink is not None:
        _sink.phase_saved(record["phase"] if isinstance(record, dict) else record)


def callback(step: str, phase: str | None = None):
    if _sink is None:
        return None
    return _sink.callback(step, phase)


def report(step: str, phase: str, done: int, total: int) -> None:
    if _sink is not None:
        _sink.report(step, phase, done, total)


def finish() -> None:
    global _sink
    if _sink is not None:
        _sink.finish()
    _sink = None
