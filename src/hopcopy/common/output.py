# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import base64
import json
import re
import signal as _signal
from datetime import UTC, datetime
from typing import Any, TextIO

from .tool import COMMAND

CONVENTIONS_VERSION = 1
ENVELOPE_SCHEMA = 1

EXIT_CODES = {
    "done": 0,
    "failed": 1,
    "usage": 2,
    "refused": 3,
    "unreachable": 4,
    "unknown": 5,
    "incomplete": 6,
    "deadline": 7,
    "internal": 9,
    "interrupted": (130, 143),
}
EXIT_TABLE = (
    (0, "done"),
    (1, "failed"),
    (2, "usage"),
    (3, "refused"),
    (4, "unreachable"),
    (5, "unknown"),
    (6, "incomplete"),
    (7, "deadline"),
    (9, "internal"),
    (130, "interrupted"),
    (143, "interrupted"),
)
PRECEDENCE = ("unknown", "unreachable", "failed", "deadline", "incomplete")
SESSION_ERRORS = {
    "unreachable": "unreachable",
    "auth": "unreachable",
    "host_key": "unreachable",
    "stale_shared_connection": "unreachable",
    "interpreter_missing": "unreachable",
    "remote_timeout": "unreachable",
    "identity_mismatch": "refused",
}

_CODE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
_EVENT_RE = re.compile(r"^[a-z][a-z0-9_.]*$")


def exit_code(exit_class: str, signal: int | None = None) -> int:
    """Return the process code for a class, requiring a signal for interruption."""
    if not isinstance(exit_class, str):
        raise ValueError("exit class must be a string")
    if exit_class == "interrupted":
        if signal in (_signal.SIGINT, 130):
            return 130
        if signal in (_signal.SIGTERM, 143):
            return 143
        raise ValueError("interrupted requires SIGINT or SIGTERM")
    if signal is not None:
        raise ValueError("signal is only valid for interrupted")
    try:
        code = EXIT_CODES[exit_class]
    except KeyError as exc:
        raise ValueError(f"unknown exit class: {exit_class}") from exc
    if isinstance(code, tuple):
        raise ValueError(f"exit class requires a signal: {exit_class}")
    return code


def most_urgent(classes: Any) -> str:
    """Return the highest-priority combined outcome."""
    values = tuple(classes)
    allowed = set(PRECEDENCE) | {"done"}
    invalid = [value for value in values if not isinstance(value, str) or value not in allowed]
    if invalid:
        raise ValueError(f"cannot combine exit class: {invalid[0]}")
    for exit_class in PRECEDENCE:
        if exit_class in values:
            return exit_class
    return "done"


class ToolError(Exception):
    """An expected command failure with a stable code and caller guidance."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        exit_class: str,
        retry: bool = False,
        fix: str | None = None,
        result: Any = None,
    ) -> None:
        if not isinstance(code, str) or _CODE_RE.fullmatch(code) is None:
            raise ValueError("code must match ^[a-z][a-z0-9_]*$")
        if not isinstance(message, str):
            raise ValueError("message must be a string")
        if not isinstance(exit_class, str) or exit_class not in EXIT_CODES or exit_class in ("done", "interrupted"):
            raise ValueError("exit_class must be a nonzero class other than interrupted")
        if not isinstance(retry, bool):
            raise ValueError("retry must be a bool")
        if fix is not None and not isinstance(fix, str):
            raise ValueError("fix must be a string or None")
        super().__init__(message)
        self.code = code
        self.message = message
        self.exit_class = exit_class
        self.retry = retry
        self.fix = fix
        self.result = result


def error_object(exc: ToolError) -> dict[str, Any]:
    return {"code": exc.code, "message": exc.message, "retry": exc.retry, "fix": exc.fix}


def envelope(result: Any = None, error: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"schema": ENVELOPE_SCHEMA, "ok": error is None, "result": result, "error": error}


def dumps(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def write_line(stream: TextIO, obj: Any) -> None:
    stream.write(dumps(obj) + "\n")
    stream.flush()


def event(name: str, **fields: Any) -> dict[str, Any]:
    if not isinstance(name, str) or _EVENT_RE.fullmatch(name) is None:
        raise ValueError("event name must match ^[a-z][a-z0-9_.]*$")
    forbidden = {"schema", "event", "ok"}.intersection(fields)
    if forbidden:
        raise ValueError(f"reserved event field: {sorted(forbidden)[0]}")
    return {"schema": ENVELOPE_SCHEMA, "event": name, **fields}


def write_event(stream: TextIO, name: str, **fields: Any) -> None:
    write_line(stream, event(name, **fields))


def observed_at() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def stamp_observed(result: dict[str, Any]) -> dict[str, Any]:
    return {**result, "observed_at": observed_at()}


def list_result(items: list[Any], cursor: str | None) -> dict[str, Any]:
    if not isinstance(items, list):
        raise ValueError("items must be a list")
    if cursor is not None and not isinstance(cursor, str):
        raise ValueError("cursor must be a string or None")
    return {"items": items, "cursor": cursor}


def encode_cursor(state: dict[str, Any]) -> str:
    if not isinstance(state, dict):
        raise ValueError("cursor state must be an object")
    compact = json.dumps(state, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(compact).decode("ascii").rstrip("=")


def decode_cursor(text: str) -> dict[str, Any]:
    try:
        if not isinstance(text, str) or re.fullmatch(r"[A-Za-z0-9_-]+", text) is None:
            raise ValueError("cursor is not URL-safe base64")
        padding = "=" * (-len(text) % 4)
        raw = base64.b64decode(text + padding, altchars=b"-_", validate=True)
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("cursor JSON must be an object")
        return value
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ToolError("usage", "invalid cursor", exit_class="usage") from exc


def render_error(exc: ToolError) -> str:
    rendered = f"{COMMAND}: {exc.message}"
    if exc.fix is not None:
        rendered += f"\n  fix: {exc.fix}"
    return rendered


def render_result(result: Any) -> str:
    if result is None:
        return ""
    if isinstance(result, dict):
        lines = []
        for key, value in result.items():
            if isinstance(value, (dict, list)):
                rendered = dumps(value)
            else:
                rendered = "" if value is None else str(value)
            lines.append(f"{key}: {rendered}")
        return "\n".join(lines)
    if isinstance(result, list):
        return "\n".join(
            dumps(item) if isinstance(item, (dict, list)) else "" if item is None else str(item) for item in result
        )
    return str(result)
