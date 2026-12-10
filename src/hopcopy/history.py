# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Plan and apply retention of settled attempts' verbose logs."""

from __future__ import annotations

import argparse
import stat
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .common.config import load_config
from .common.output import ToolError
from .common.sites import ABSENT
from .follow import attempt_is_busy
from .records import attempt_dir, attempt_lock, load_record, scan_attempts
from .settings import CONFIG_KEYS, SITE_TABLES

_LOG_NAMES = ("log.jsonl", "progress.jsonl", "detached.log")


def _log_days() -> int | None:
    value = load_config(CONFIG_KEYS, site_tables=SITE_TABLES).settings["history.log_days"].value
    return None if value is ABSENT else value


def _record_skip_reason(record: dict[str, Any], now: datetime, log_days: int) -> str | None:
    if record["status"] not in ("closed", "abandoned"):
        return "open"
    if record["cleanup"] == "pending":
        return "cleanup_pending"
    if record["publication"]["state"] == "uncertain":
        return "uncertain"
    updated = datetime.strptime(record["updated_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    if updated > now - timedelta(days=log_days):
        return "too_recent"
    return None


def _log_state(directory: Path) -> tuple[list[dict[str, Any]], bool, bool]:
    """Return regular logs, whether any target is unsafe, and whether any name exists."""
    files = []
    unsafe = False
    found = False
    for name in _LOG_NAMES:
        path = directory / name
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        except OSError:
            unsafe = True
            found = True
            continue
        found = True
        if stat.S_ISREG(info.st_mode):
            files.append({"name": name, "bytes": info.st_size})
        else:
            unsafe = True
    return files, unsafe, found


def _real_attempt_directory(directory: Path) -> bool:
    try:
        return stat.S_ISDIR(directory.lstat().st_mode)
    except OSError:
        return False


def _eligible_records(now: datetime, log_days: int | None) -> tuple[list[dict[str, Any]], list[str]]:
    records, unreadable = scan_attempts()
    if log_days is None:
        return [], unreadable
    eligible = []
    for record in records:
        if _record_skip_reason(record, now, log_days) is not None:
            continue
        directory = attempt_dir(record["attempt"])
        if not _real_attempt_directory(directory):
            unreadable.append(record["attempt"])
            continue
        files, _unsafe, found = _log_state(directory)
        if found:
            eligible.append({"record": record, "files": files})
    eligible.sort(key=lambda item: (item["record"]["updated_at"], item["record"]["attempt"]))
    return eligible, unreadable


def plan() -> dict[str, Any]:
    """Preview the sizes of eligible verbose logs, excluding busy attempts."""
    log_days = _log_days()
    now = datetime.now(UTC)
    eligible, unreadable = _eligible_records(now, log_days)
    items = []
    for item in eligible:
        files = item["files"]
        if not files:
            continue
        record = item["record"]
        identifier = record["attempt"]
        try:
            if attempt_is_busy(attempt_dir(identifier)):
                continue
        except OSError:
            unreadable.append(identifier)
            continue
        items.append(
            {
                "attempt": identifier,
                "settled_at": record["updated_at"],
                "files": files,
                "bytes": sum(file["bytes"] for file in files),
            }
        )
    result = {
        "log_days": log_days,
        "items": items,
        "total_bytes": sum(item["bytes"] for item in items),
        "unreadable": unreadable,
    }
    if log_days is None:
        result["reason"] = "history.log_days is not configured; no logs expire"
    return result


def apply() -> dict[str, Any]:
    """Remove eligible verbose logs after locking and rechecking each attempt."""
    log_days = _log_days()
    if log_days is None:
        _records, unreadable = scan_attempts()
        result = {"removed": [], "skipped": [], "unreadable": unreadable, "log_days": None}
        result["reason"] = "history.log_days is not configured; no logs expire"
        return result

    now = datetime.now(UTC)
    records, unreadable = scan_attempts()
    skipped = []
    eligible = []
    for record in records:
        reason = _record_skip_reason(record, now, log_days)
        if reason is not None:
            skipped.append({"attempt": record["attempt"], "reason": reason})
            continue
        directory = attempt_dir(record["attempt"])
        if not _real_attempt_directory(directory):
            unreadable.append(record["attempt"])
            continue
        _files, _unsafe, found = _log_state(directory)
        if found:
            eligible.append(record)
        else:
            skipped.append({"attempt": record["attempt"], "reason": "no_logs"})
    eligible.sort(key=lambda record: (record["updated_at"], record["attempt"]))
    removed = []
    for record in eligible:
        identifier = record["attempt"]
        directory = attempt_dir(identifier)
        try:
            if not _real_attempt_directory(directory):
                if identifier not in unreadable:
                    unreadable.append(identifier)
                continue
            with attempt_lock(directory):
                if not _real_attempt_directory(directory):
                    if identifier not in unreadable:
                        unreadable.append(identifier)
                    continue
                current = load_record(directory)
                reason = _record_skip_reason(current, datetime.now(UTC), log_days)
                if reason is not None:
                    skipped.append({"attempt": identifier, "reason": reason})
                    continue
                files, unsafe, found = _log_state(directory)
                if not found:
                    skipped.append({"attempt": identifier, "reason": "no_logs"})
                    continue
                removed_files = []
                removed_bytes = 0
                for file in files:
                    name = file["name"]
                    path = directory / name
                    try:
                        info = path.lstat()
                        if not stat.S_ISREG(info.st_mode):
                            unsafe = True
                            continue
                        path.unlink()
                    except FileNotFoundError:
                        continue
                    except OSError:
                        unsafe = True
                        continue
                    removed_files.append(name)
                    removed_bytes += info.st_size
                if removed_files:
                    removed.append({"attempt": identifier, "files": removed_files, "bytes": removed_bytes})
                if unsafe:
                    skipped.append({"attempt": identifier, "reason": "unsafe_file"})
                elif not removed_files:
                    skipped.append({"attempt": identifier, "reason": "no_logs"})
        except ToolError as exc:
            if exc.code == "busy":
                skipped.append({"attempt": identifier, "reason": "busy"})
            else:
                if identifier not in unreadable:
                    unreadable.append(identifier)
        except OSError:
            if identifier not in unreadable:
                unreadable.append(identifier)
    result = {"removed": removed, "skipped": skipped, "unreadable": sorted(unreadable), "log_days": log_days}
    return result


def render_result(result: dict[str, Any]) -> str:
    """Render a concise per-attempt summary for people."""
    lines = []
    if result.get("reason"):
        lines.append(result["reason"])
    if "items" in result:
        for item in result["items"]:
            files = ", ".join(f"{file['name']} ({file['bytes']} bytes)" for file in item["files"])
            lines.append(f"{item['attempt']}: {item['settled_at']}; {files}; {item['bytes']} bytes")
        for identifier in result["unreadable"]:
            lines.append(f"{identifier}: unreadable")
        lines.append(f"Total: {result['total_bytes']} bytes in {len(result['items'])} attempts")
    else:
        for item in result["removed"]:
            lines.append(f"{item['attempt']}: removed {', '.join(item['files'])} ({item['bytes']} bytes)")
        for item in result["skipped"]:
            lines.append(f"{item['attempt']}: skipped ({item['reason']})")
        for identifier in result["unreadable"]:
            lines.append(f"{identifier}: unreadable")
        total_bytes = sum(item["bytes"] for item in result["removed"])
        total_files = sum(len(item["files"]) for item in result["removed"])
        lines.append(
            f"Total: removed {total_files} files ({total_bytes} bytes); skipped {len(result['skipped'])} attempts"
        )
    return "\n".join(lines)


def add_commands(subparsers: Any) -> None:
    history = subparsers.add_parser("history", help="plan or apply verbose log retention")
    commands = history.add_subparsers(dest="history_command", required=True)
    for name, handler in (("plan", plan), ("apply", apply)):
        command = commands.add_parser(name, help=f"{'preview' if name == 'plan' else 'apply'} verbose log retention")
        command.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="write the result as JSON")
        command.set_defaults(handler=lambda _arguments, selected=handler: selected(), renderer=render_result)
