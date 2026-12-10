# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Persistent attempt records and idempotency maps for HopCopy."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import secrets
import socket
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .common import config
from .common.output import ToolError

PHASES = ("created", "packed", "transferred", "verified", "published", "cleaned")
STATUSES = ("open", "closed", "abandoned")
ROUTES = ("direct", "relay")
PUBLICATION_STATES = ("pending", "published", "not_published", "conflict", "uncertain")
CLEANUP_STATES = ("none", "pending", "done")
OWNED_KINDS = ("work_dir", "relay_object", "stage", "destination")
OWNED_STATES = ("recorded", "present", "removed", "kept")
SIDES = ("source", "destination", "relay")
OUTCOMES = ("published", "already_present")
JOURNAL_OUTCOMES = (
    "published",
    "already_present",
    "nothing_selected",
    "refused",
    "failed",
    "abandoned",
    "cleaned",
    "checked",
)

_ATTEMPT_ID = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_RECORD_KEYS = (
    "schema",
    "attempt",
    "created_at",
    "updated_at",
    "workstation",
    "actor",
    "request_id",
    "project",
    "run",
    "status",
    "phase",
    "outcome",
    "source",
    "destination",
    "shape",
    "selection",
    "options",
    "policy",
    "route",
    "publication",
    "cleanup",
    "owned",
    "sizes",
    "hashes",
    "errors",
)
_ACTOR_KEYS = ("kind", "login", "host", "tool", "session", "model")


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_timestamp(value: Any, label: str) -> None:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a UTC timestamp")
    try:
        parsed = datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise ValueError(f"{label} must be a UTC timestamp") from exc
    if parsed.strftime("%Y-%m-%dT%H:%M:%SZ") != value:
        raise ValueError(f"{label} must be a UTC timestamp")


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be an object")
    return value


def _required(value: Mapping[str, Any], keys: tuple[str, ...], label: str) -> None:
    missing = [key for key in keys if key not in value]
    if missing:
        raise ValueError(f"{label} is missing required key {missing[0]!r}")


def _text(value: Any, label: str, *, nullable: bool = False) -> None:
    if nullable and value is None:
        return
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label} must be nonempty text" if not nullable else f"{label} must be text or null")


def _validate_endpoint(value: Any, label: str) -> None:
    endpoint = _mapping(value, label)
    _required(endpoint, ("site", "path", "identity"), label)
    _text(endpoint["site"], f"{label}.site")
    _text(endpoint["path"], f"{label}.path")
    identity = _mapping(endpoint["identity"], f"{label}.identity")
    _required(identity, ("account", "hostnames", "host_seen"), f"{label}.identity")
    _text(identity["account"], f"{label}.identity.account")
    hostnames = identity["hostnames"]
    if not isinstance(hostnames, list) or any(not isinstance(pattern, str) or not pattern for pattern in hostnames):
        raise ValueError(f"{label}.identity.hostnames must be a list of nonempty text")
    _text(identity["host_seen"], f"{label}.identity.host_seen")


def _validate_record(record: Any) -> dict[str, Any]:
    value = _mapping(record, "record")
    _required(value, _RECORD_KEYS, "record")
    if type(value["schema"]) is not int or value["schema"] != 1:
        raise ValueError("record schema must be 1")
    if not is_attempt_id(value["attempt"]):
        raise ValueError("record.attempt is not a valid attempt ID")
    _validate_timestamp(value["created_at"], "record.created_at")
    _validate_timestamp(value["updated_at"], "record.updated_at")
    _text(value["workstation"], "record.workstation")
    actor = _mapping(value["actor"], "record.actor")
    _required(actor, _ACTOR_KEYS, "record.actor")
    for key in _ACTOR_KEYS:
        _text(actor[key], f"record.actor.{key}", nullable=key in ("tool", "session", "model"))
    _text(value["request_id"], "record.request_id", nullable=True)
    for key in ("project", "run"):
        _text(value[key], f"record.{key}", nullable=True)
    if value["status"] not in STATUSES:
        raise ValueError(f"record.status must be one of {STATUSES!r}")
    if value["phase"] not in PHASES:
        raise ValueError(f"record.phase must be one of {PHASES!r}")
    if value["outcome"] is not None and value["outcome"] not in OUTCOMES:
        raise ValueError(f"record.outcome must be one of {OUTCOMES!r} or null")
    _validate_endpoint(value["source"], "record.source")
    _validate_endpoint(value["destination"], "record.destination")
    if value["shape"] not in ("file", "directory"):
        raise ValueError("record.shape must be 'file' or 'directory'")
    selection = value["selection"]
    if selection is not None and (
        not isinstance(selection, list) or any(not isinstance(item, str) for item in selection)
    ):
        raise ValueError("record.selection must be a list of text or null")

    options = _mapping(value["options"], "record.options")
    _required(options, ("if_exists", "read_only", "yes_large", "direct", "reason"), "record.options")
    if options["if_exists"] not in ("refuse", "same"):
        raise ValueError("record.options.if_exists must be 'refuse' or 'same'")
    for key in ("read_only", "yes_large", "direct"):
        if not isinstance(options[key], bool):
            raise ValueError(f"record.options.{key} must be a boolean")
    _text(options["reason"], "record.options.reason", nullable=True)

    policy = _mapping(value["policy"], "record.policy")
    _required(policy, ("source", "destination", "route", "confirm_above_bytes"), "record.policy")
    _mapping(policy["source"], "record.policy.source")
    _mapping(policy["destination"], "record.policy.destination")
    route_policy = _mapping(policy["route"], "record.policy.route")
    _required(route_policy, ("direct", "direct_max_bytes", "fallback"), "record.policy.route")
    if route_policy["direct"] not in ("never", "small", "allowed"):
        raise ValueError("record.policy.route.direct must be never, small, or allowed")
    if type(route_policy["direct_max_bytes"]) is not int or route_policy["direct_max_bytes"] < 0:
        raise ValueError("record.policy.route.direct_max_bytes must be a nonnegative integer")
    if route_policy["fallback"] not in ("never", "evidence"):
        raise ValueError("record.policy.route.fallback must be never or evidence")
    limit = policy["confirm_above_bytes"]
    if limit is not None and (type(limit) is not int or limit < 0):
        raise ValueError("record.policy.confirm_above_bytes must be a nonnegative integer or null")

    route = _mapping(value["route"], "record.route")
    _required(route, ("current", "reason", "history"), "record.route")
    if route["current"] not in ROUTES:
        raise ValueError(f"record.route.current must be one of {ROUTES!r}")
    _text(route["reason"], "record.route.reason")
    if not isinstance(route["history"], list):
        raise ValueError("record.route.history must be a list")
    for index, item in enumerate(route["history"]):
        entry = _mapping(item, f"record.route.history[{index}]")
        _required(entry, ("route", "reason", "at"), f"record.route.history[{index}]")
        if entry["route"] not in ROUTES:
            raise ValueError(f"record.route.history[{index}].route must be one of {ROUTES!r}")
        _text(entry["reason"], f"record.route.history[{index}].reason")
        _validate_timestamp(entry["at"], f"record.route.history[{index}].at")

    publication = _mapping(value["publication"], "record.publication")
    _required(publication, ("method", "state", "destination", "receipt"), "record.publication")
    if publication["method"] not in (None, "rename", "reserve", "link", "park_link", "plain_rename"):
        raise ValueError("record.publication.method must be rename, reserve, link, park_link, plain_rename, or null")
    if publication["state"] not in PUBLICATION_STATES:
        raise ValueError(f"record.publication.state must be one of {PUBLICATION_STATES!r}")
    _text(publication["destination"], "record.publication.destination", nullable=True)
    if publication["receipt"] is not None:
        _mapping(publication["receipt"], "record.publication.receipt")
    if value["cleanup"] not in CLEANUP_STATES:
        raise ValueError(f"record.cleanup must be one of {CLEANUP_STATES!r}")
    if not isinstance(value["owned"], list):
        raise ValueError("record.owned must be a list")
    for index, item in enumerate(value["owned"]):
        entry = _mapping(item, f"record.owned[{index}]")
        _required(entry, ("kind", "side", "location", "state"), f"record.owned[{index}]")
        if entry["kind"] not in OWNED_KINDS:
            raise ValueError(f"record.owned[{index}].kind must be one of {OWNED_KINDS!r}")
        if entry["side"] not in SIDES:
            raise ValueError(f"record.owned[{index}].side must be one of {SIDES!r}")
        _text(entry["location"], f"record.owned[{index}].location")
        if entry["state"] not in OWNED_STATES:
            raise ValueError(f"record.owned[{index}].state must be one of {OWNED_STATES!r}")

    sizes = _mapping(value["sizes"], "record.sizes")
    _required(sizes, ("bytes", "files"), "record.sizes")
    for key in ("bytes", "files"):
        if sizes[key] is not None and (type(sizes[key]) is not int or sizes[key] < 0):
            raise ValueError(f"record.sizes.{key} must be a nonnegative integer or null")
    hashes = _mapping(value["hashes"], "record.hashes")
    _required(hashes, ("manifest_sha256", "archive_sha256"), "record.hashes")
    for key in ("manifest_sha256", "archive_sha256"):
        digest = hashes[key]
        if digest is not None and (not isinstance(digest, str) or _SHA256.fullmatch(digest) is None):
            raise ValueError(f"record.hashes.{key} must be a lowercase SHA-256 digest or null")
    if not isinstance(value["errors"], list):
        raise ValueError("record.errors must be a list")
    for index, item in enumerate(value["errors"]):
        entry = _mapping(item, f"record.errors[{index}]")
        _required(entry, ("at", "phase", "code", "message"), f"record.errors[{index}]")
        _validate_timestamp(entry["at"], f"record.errors[{index}].at")
        if entry["phase"] not in PHASES:
            raise ValueError(f"record.errors[{index}].phase must be one of {PHASES!r}")
        _text(entry["code"], f"record.errors[{index}].code")
        _text(entry["message"], f"record.errors[{index}].message", nullable=True)
    return dict(value)


def is_attempt_id(text: Any) -> bool:
    """Return whether text is a canonical HopCopy attempt ID."""
    if not isinstance(text, str) or _ATTEMPT_ID.fullmatch(text) is None:
        return False
    try:
        parsed = datetime.strptime(text[:16], "%Y%m%dT%H%M%SZ")
    except ValueError:
        return False
    return parsed.strftime("%Y%m%dT%H%M%SZ") == text[:16]


def new_attempt_id() -> str:
    """Create an attempt ID from the current UTC time and four random bytes."""
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(4)


def build_record(
    *,
    source: Mapping[str, Any],
    destination: Mapping[str, Any],
    shape: str,
    options: Mapping[str, Any],
    policy: Mapping[str, Any],
    route: Mapping[str, Any],
    actor: Mapping[str, Any],
    request_id: str | None = None,
    attempt: str | None = None,
    workstation: str | None = None,
    created_at: str | None = None,
    project: str | None = None,
    run: str | None = None,
    status: str = "open",
    phase: str = "created",
    outcome: str | None = None,
    selection: list[str] | None = None,
    publication: Mapping[str, Any] | None = None,
    cleanup: str = "none",
    owned: list[Mapping[str, Any]] | None = None,
    sizes: Mapping[str, Any] | None = None,
    hashes: Mapping[str, Any] | None = None,
    errors: list[Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build and validate a new schema-1 attempt record."""
    created = _now() if created_at is None else created_at
    value = {
        "schema": 1,
        "attempt": new_attempt_id() if attempt is None else attempt,
        "created_at": created,
        "updated_at": created,
        "workstation": socket.gethostname() if workstation is None else workstation,
        "actor": dict(actor),
        "request_id": request_id,
        "project": project,
        "run": run,
        "status": status,
        "phase": phase,
        "outcome": outcome,
        "source": dict(source),
        "destination": dict(destination),
        "shape": shape,
        "selection": selection,
        "options": dict(options),
        "policy": dict(policy),
        "route": dict(route),
        "publication": dict(
            publication
            if publication is not None
            else {"method": None, "state": "pending", "destination": None, "receipt": None}
        ),
        "cleanup": cleanup,
        "owned": [dict(item) for item in (owned or [])],
        "sizes": dict(sizes if sizes is not None else {"bytes": None, "files": None}),
        "hashes": dict(hashes if hashes is not None else {"manifest_sha256": None, "archive_sha256": None}),
        "errors": [dict(item) for item in (errors or [])],
    }
    return _validate_record(value)


def _state_root(state_dir: str | os.PathLike[str] | None = None) -> Path:
    return Path(config.state_dir() if state_dir is None else state_dir)


def _mkdir_private(path: Path) -> None:
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    if current.exists() and not current.is_dir():
        raise NotADirectoryError(str(current))
    for directory in reversed(missing):
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            if not directory.is_dir():
                raise


def _attempt_id_or_raise(attempt: str) -> str:
    if not is_attempt_id(attempt):
        raise ValueError(f"invalid attempt ID: {attempt!r}")
    return attempt


def attempt_dir(attempt: str, state_dir: str | os.PathLike[str] | None = None) -> Path:
    """Return the state directory for an attempt ID."""
    return _state_root(state_dir) / "attempts" / _attempt_id_or_raise(attempt)


def record_path(attempt: str, state_dir: str | os.PathLike[str] | None = None) -> Path:
    return attempt_dir(attempt, state_dir) / "record.json"


def require_new_record(attempt: str, state_dir: str | os.PathLike[str] | None = None) -> None:
    """Refuse an attempt ID collision while holding its record lock."""
    if os.path.lexists(record_path(attempt, state_dir)):
        raise ToolError("internal", f"attempt {attempt} already has a record", exit_class="internal")


def _is_explicit_record_path(attempt: str | os.PathLike[str]) -> bool:
    if isinstance(attempt, os.PathLike):
        return True
    return os.sep in attempt or (os.altsep is not None and os.altsep in attempt)


def _record_file(attempt: str | os.PathLike[str], state_dir: str | os.PathLike[str] | None) -> tuple[Path, str]:
    if _is_explicit_record_path(attempt):
        path = Path(attempt)
        if path.name == "record.json":
            return path, path.parent.name
        if path.is_dir() or path.name != "":
            return path / "record.json", path.name
    attempt_id = _attempt_id_or_raise(str(attempt))
    return record_path(attempt_id, state_dir), attempt_id


def _json_bytes(value: Any) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _write_all(descriptor: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        count = os.write(descriptor, view)
        if count <= 0:
            raise OSError("short write")
        view = view[count:]


def _fsync_directory(directory: Path) -> None:
    descriptor = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _write_json_atomic(path: Path, value: Any) -> None:
    _write_bytes_atomic(path, _json_bytes(value))


def _write_bytes_atomic(path: Path, data: bytes) -> None:
    _mkdir_private(path.parent)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        _write_all(descriptor, data)
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        os.replace(temporary, path)
        _fsync_directory(path.parent)
    except BaseException:
        if descriptor >= 0:
            os.close(descriptor)
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass
        raise


def write_attempt_file(
    attempt: str,
    name: str,
    data: bytes | bytearray | memoryview,
    state_dir: str | os.PathLike[str] | None = None,
) -> Path:
    """Atomically write bytes into an attempt directory and flush the file and directory."""
    _attempt_id_or_raise(attempt)
    if (
        not isinstance(name, str)
        or not name
        or name in (".", "..", "record.json")
        or os.path.basename(name) != name
        or "\0" in name
    ):
        raise ValueError("attempt file name must be a safe basename other than record.json")
    if not isinstance(data, (bytes, bytearray, memoryview)):
        raise TypeError("attempt file contents must be bytes-like")
    path = attempt_dir(attempt, state_dir) / name
    _write_bytes_atomic(path, bytes(data))
    return path


def save_record(record: dict[str, Any], state_dir: str | os.PathLike[str] | None = None) -> Path:
    """Stamp and atomically save an attempt record."""
    record["updated_at"] = _now()
    checked = _validate_record(record)
    path = record_path(checked["attempt"], state_dir)
    _write_json_atomic(path, checked)
    return path


def _unreadable(attempt: str, detail: str) -> ToolError:
    return ToolError(
        "record_unreadable",
        f"attempt {attempt!r} has an unreadable record: {detail}",
        exit_class="unknown",
    )


def load_record(attempt: str | os.PathLike[str], state_dir: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Read and validate a schema-1 record by ID, record path, or attempt directory."""
    path, name = _record_file(attempt, state_dir)
    if not is_attempt_id(name):
        raise _unreadable(name, "attempt directory name is not a valid attempt ID")
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise _unreadable(name, str(exc)) from exc
    if not isinstance(value, dict):
        raise _unreadable(name, "top-level JSON value is not an object")
    if "schema" in value and (type(value["schema"]) is not int or value["schema"] != 1):
        raise ToolError(
            "record_unsupported",
            f"attempt {name!r} uses unsupported record schema {value['schema']!r}",
            exit_class="refused",
        )
    try:
        record = _validate_record(value)
    except (TypeError, ValueError) as exc:
        raise _unreadable(name, str(exc)) from exc
    if is_attempt_id(name) and record["attempt"] != name:
        raise _unreadable(name, f"record belongs to attempt {record['attempt']!r}")
    return record


@contextmanager
def attempt_lock(attempt_dir: str | os.PathLike[str]) -> Iterator[None]:
    """Take a nonblocking exclusive workstation lock for an attempt directory."""
    directory = Path(attempt_dir)
    _mkdir_private(directory)
    lock_path = directory / "lock"
    descriptor = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            name = directory.name
            raise ToolError(
                "busy",
                f"attempt {name!r} is locked by another HopCopy process",
                exit_class="refused",
                fix=f"hopcopy show {name}",
            ) from exc
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _append_json_line(path: Path, value: Mapping[str, Any]) -> None:
    _mkdir_private(path.parent)
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        data = (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        count = os.write(descriptor, data)
        if count != len(data):
            raise OSError(f"short append to {path}")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def append_log(
    attempt: str | os.PathLike[str], event: str, state_dir: str | os.PathLike[str] | None = None, **fields: Any
) -> None:
    """Append and flush one JSON event to an attempt's log."""
    _text(event, "event")
    directory = Path(attempt) if _is_explicit_record_path(attempt) else attempt_dir(str(attempt), state_dir)
    line = dict(fields)
    line["at"] = _now()
    line["event"] = event
    _append_json_line(directory / "log.jsonl", line)


def _validate_journal_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    required = (
        "schema",
        "at",
        "attempt",
        "request_id",
        "outcome",
        "exit",
        "error",
        "source",
        "destination",
        "route",
        "project",
        "run",
        "actor",
        "workstation",
    )
    _required(entry, required, "journal entry")
    if type(entry["schema"]) is not int or entry["schema"] != 1:
        raise ValueError("journal schema must be 1")
    _validate_timestamp(entry["at"], "journal.at")
    if entry["attempt"] is not None and not is_attempt_id(entry["attempt"]):
        raise ValueError("journal.attempt must be a valid attempt ID or null")
    _text(entry["request_id"], "journal.request_id", nullable=True)
    if entry["outcome"] not in JOURNAL_OUTCOMES:
        raise ValueError(f"journal.outcome must be one of {JOURNAL_OUTCOMES!r}")
    if type(entry["exit"]) is not int:
        raise ValueError("journal.exit must be an integer")
    error = entry["error"]
    if error is not None:
        error = _mapping(error, "journal.error")
        _required(error, ("code", "message"), "journal.error")
        _text(error["code"], "journal.error.code")
        _text(error["message"], "journal.error.message", nullable=True)
    for key in ("source", "destination"):
        endpoint = _mapping(entry[key], f"journal.{key}")
        _required(endpoint, ("site", "path"), f"journal.{key}")
        _text(endpoint["site"], f"journal.{key}.site", nullable=True)
        _text(endpoint["path"], f"journal.{key}.path", nullable=True)
    if entry["route"] is not None and entry["route"] not in ROUTES:
        raise ValueError(f"journal.route must be one of {ROUTES!r} or null")
    for key in ("project", "run"):
        _text(entry[key], f"journal.{key}", nullable=True)
    _mapping(entry["actor"], "journal.actor")
    _text(entry["workstation"], "journal.workstation")
    return dict(entry)


def append_journal(entry: Mapping[str, Any], state_dir: str | os.PathLike[str] | None = None) -> None:
    """Append one schema-1 outcome line to the state journal and fsync it."""
    _append_json_line(_state_root(state_dir) / "journal.jsonl", _validate_journal_entry(entry))


def ensure_journal_outcome(record: Mapping[str, Any], state_dir: str | os.PathLike[str] | None = None) -> None:
    """Record a settled attempt's outcome once, with the caller holding its attempt lock."""
    outcome = "abandoned" if record["status"] == "abandoned" else record["outcome"]
    if outcome is None or record["status"] == "open":
        return
    attempt = record["attempt"]
    path = _state_root(state_dir) / "journal.jsonl"
    try:
        with path.open("rb") as journal:
            for line in journal:
                try:
                    entry = json.loads(line)
                except (UnicodeError, json.JSONDecodeError):
                    continue
                if (
                    isinstance(entry, dict)
                    and entry.get("attempt") == attempt
                    and entry.get("outcome") in JOURNAL_OUTCOMES
                ):
                    return
    except FileNotFoundError:
        pass
    append_journal(
        {
            "schema": 1,
            "at": _now(),
            "attempt": attempt,
            "request_id": record["request_id"],
            "outcome": outcome,
            "exit": 0,
            "error": None,
            "source": {key: record["source"][key] for key in ("site", "path")},
            "destination": {key: record["destination"][key] for key in ("site", "path")},
            "route": record["route"]["current"],
            "project": record["project"],
            "run": record["run"],
            "actor": record["actor"],
            "workstation": record["workstation"],
        },
        state_dir,
    )


def _request_path(request_id: str, state_dir: str | os.PathLike[str] | None = None) -> Path:
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("request_id must be nonempty text")
    digest = hashlib.sha256(request_id.encode("utf-8")).hexdigest()
    return _state_root(state_dir) / "requests" / f"{digest}.json"


def _validate_request_entry(value: Any, request_id: str) -> dict[str, Any]:
    entry = _mapping(value, "request entry")
    _required(entry, ("schema", "request_id", "state", "attempt", "refusal", "saved_at"), "request entry")
    if type(entry["schema"]) is not int or entry["schema"] != 1:
        raise ValueError("request schema must be 1")
    if entry["request_id"] != request_id:
        raise ValueError("request ID does not match the mapped ID")
    if entry["state"] not in ("planning", "refused", "attempt"):
        raise ValueError("request state must be planning, refused, or attempt")
    if not is_attempt_id(entry["attempt"]):
        raise ValueError("request attempt is not a valid attempt ID")
    if entry["state"] == "planning" and entry["refusal"] is not None:
        raise ValueError("planning request must not have a refusal")
    if entry["state"] == "refused":
        refusal = _mapping(entry["refusal"], "request refusal")
        _required(refusal, ("envelope", "exit"), "request refusal")
        _mapping(refusal["envelope"], "request refusal envelope")
        if type(refusal["exit"]) is not int or refusal["exit"] not in (2, 3):
            raise ValueError("request refusal exit must be 2 or 3")
    elif entry["state"] == "attempt" and entry["refusal"] is not None:
        raise ValueError("attempt request must not have a refusal")
    _validate_timestamp(entry["saved_at"], "request.saved_at")
    return dict(entry)


def _load_request(path: Path, request_id: str) -> dict[str, Any]:
    try:
        descriptor = os.open(path, os.O_RDONLY)
    except OSError as exc:
        raise ToolError(
            "request_unreadable",
            f"request {request_id!r} has an unreadable mapping: {exc}",
            exit_class="unknown",
        ) from exc
    try:
        fcntl.flock(descriptor, fcntl.LOCK_SH)
        with os.fdopen(descriptor, "r", encoding="utf-8", closefd=False) as stream:
            value = json.load(stream)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ToolError(
            "request_unreadable",
            f"request {request_id!r} has an unreadable mapping: {exc}",
            exit_class="unknown",
        ) from exc
    finally:
        os.close(descriptor)
    try:
        return _validate_request_entry(value, request_id)
    except (TypeError, ValueError) as exc:
        raise ToolError(
            "request_unreadable",
            f"request {request_id!r} has an unreadable mapping: {exc}",
            exit_class="unknown",
        ) from exc


def load_request(request_id: str, state_dir: str | os.PathLike[str] | None = None) -> dict[str, Any] | None:
    """Read an existing request mapping without reserving an ID."""
    try:
        return _load_request(_request_path(request_id, state_dir), request_id)
    except ToolError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            return None
        raise


@contextmanager
def reserved_attempt_lock(request_id: str, state_dir: str | os.PathLike[str] | None = None) -> Iterator[None]:
    """Serialize final request decisions without creating an attempt directory for a refusal."""
    path = _request_path(request_id, state_dir).with_suffix(".lock")
    _mkdir_private(path.parent)
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def reserve_request(
    request_id: str,
    attempt_id: str,
    state_dir: str | os.PathLike[str] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Exclusively reserve a request ID before endpoint work begins."""
    if not is_attempt_id(attempt_id):
        raise ValueError(f"invalid attempt ID: {attempt_id!r}")
    entry = {
        "schema": 1,
        "request_id": request_id,
        "state": "planning",
        "attempt": attempt_id,
        "refusal": None,
        "saved_at": _now(),
    }
    with reserved_attempt_lock(request_id, state_dir):
        existing = load_request(request_id, state_dir)
        if existing is not None:
            return existing, False
        _write_json_atomic(_request_path(request_id, state_dir), entry)
    return entry, True


def _update_request(
    request_id: str,
    *,
    state: str,
    attempt_id: str,
    refusal: Mapping[str, Any] | None,
    state_dir: str | os.PathLike[str] | None,
) -> dict[str, Any]:
    path = _request_path(request_id, state_dir)
    entry = _load_request(path, request_id)
    if entry["attempt"] != attempt_id:
        raise ValueError("attempt ID does not match the reserved request ID")
    entry.update(state=state, refusal=None if refusal is None else dict(refusal), saved_at=_now())
    checked = _validate_request_entry(entry, request_id)
    _write_json_atomic(path, checked)
    return checked


def finish_request_refused(
    request_id: str,
    envelope: Mapping[str, Any],
    exit_code: int,
    state_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Store a planning refusal as the request's final outcome."""
    if type(exit_code) is not int or exit_code not in (2, 3):
        raise ValueError("exit_code must be 2 or 3")
    return _update_request(
        request_id,
        state="refused",
        attempt_id=_load_request(_request_path(request_id, state_dir), request_id)["attempt"],
        refusal={"envelope": dict(envelope), "exit": exit_code},
        state_dir=state_dir,
    )


def finish_request_attempt(
    request_id: str,
    attempt_id: str,
    state_dir: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Store the reserved attempt ID as the request's final outcome."""
    return _update_request(
        request_id,
        state="attempt",
        attempt_id=attempt_id,
        refusal=None,
        state_dir=state_dir,
    )


def scan_attempts(state_dir: str | os.PathLike[str] | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """Return valid records and the names of every unreadable attempt directory."""
    root = _state_root(state_dir) / "attempts"
    records: list[dict[str, Any]] = []
    unreadable: list[str] = []
    try:
        directories = sorted((path for path in root.iterdir() if path.is_dir()), key=lambda path: path.name)
    except FileNotFoundError:
        return records, unreadable
    except OSError:
        return records, [root.name]
    for directory in directories:
        try:
            records.append(load_record(directory))
        except (ToolError, OSError, ValueError):
            unreadable.append(directory.name)
    return records, unreadable


def is_open(record: Mapping[str, Any]) -> bool:
    """Return whether an attempt record is still open."""
    return record.get("status") == "open"
