# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Read attempts and observe published paths."""

from __future__ import annotations

import argparse
import json
import re
from datetime import UTC, date, datetime, time
from pathlib import Path
from typing import Any

from . import __version__
from .common.output import CONVENTIONS_VERSION, ToolError, decode_cursor, encode_cursor, observed_at
from .endpoint.manifest import canonical_path_key, manifest_sha256, parse_manifest
from .endpoint.server import OpError
from .plan import _load_config, _local_site, _operand_site
from .receipts import validate_compact_receipt
from .records import attempt_dir, is_attempt_id, load_record, scan_attempts
from .remote import open_endpoint_session


def version(_arguments: Any = None) -> dict[str, Any]:
    return {
        "package_version": __version__,
        "contract_version": 1,
        "conventions_version": CONVENTIONS_VERSION,
    }


def receipt(attempt: str, *, files: bool = False) -> dict[str, Any]:
    """Read the attempt's saved receipt and optional published manifest."""
    if not is_attempt_id(attempt):
        raise _attempt_not_found(attempt)
    directory = attempt_dir(attempt)
    if not directory.is_dir() or not (directory / "record.json").is_file():
        raise _attempt_not_found(attempt)
    receipt_path = directory / "receipt.json"
    if not receipt_path.is_file():
        next_command = f"hopcopy resume {attempt}"
        result = {"receipt": None, "next": next_command}
        if files:
            result["files"] = None
        raise ToolError(
            "attempt_open",
            f"attempt {attempt} does not have a saved receipt yet",
            exit_class="incomplete",
            fix=next_command,
            result=result,
        )
    try:
        saved = json.loads(receipt_path.read_text(encoding="utf-8"))
        compact = validate_compact_receipt(saved)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        raise ToolError("internal", f"saved receipt for {attempt} is unreadable: {exc}", exit_class="internal") from exc
    result = {"receipt": compact.get("receipt", compact)}
    if files:
        manifest_path = directory / "manifest.json"
        try:
            manifest = parse_manifest(manifest_path.read_bytes())
        except (OSError, ValueError, OpError) as exc:
            raise ToolError(
                "internal", f"saved manifest for {attempt} is unreadable: {exc}", exit_class="internal"
            ) from exc
        expected = result["receipt"]["manifest_sha256"]
        if manifest_sha256(manifest) != expected:
            raise ToolError(
                "internal", f"saved manifest for {attempt} does not match its receipt", exit_class="internal"
            )
        result["files"] = manifest["entries"]
    return result


def verify(path_text: str, *, receipt_file: str | None = None, manifest_file: str | None = None) -> dict[str, Any]:
    """Recompute a path's manifest at its endpoint and compare it to a saved reference."""
    reference = _read_reference(receipt_file, manifest_file)
    config = _load_config()
    local = _local_site(config)
    site, operand = _operand_site(path_text, config, local)
    session = open_endpoint_session(site, config)
    try:
        facts = session.request("operand_facts", {"role": "source", "path": operand, "selection": None})
        observed = session.request("build_manifest", {"source": facts["path"], "selection": None})["manifest"]
    finally:
        session.close()

    observed_digest = manifest_sha256(observed)
    match = observed_digest == reference["digest"]
    differences = (
        []
        if match or reference["entries"] is None
        else _manifest_differences(reference["entries"], observed["entries"])
    )
    result = {
        "path": {"site": site.key, "path": facts["path"]},
        "observed_at": observed_at(),
        "match": match,
        "differences": differences,
    }
    if not match:
        raise ToolError(
            "verification_mismatch",
            f"published path {site.key}:{facts['path']} does not match the saved manifest",
            exit_class="failed",
            fix="restore the published path or use a matching receipt",
            result=result,
        )
    return result


def show(attempt: str) -> dict[str, Any]:
    record = _load_attempt(attempt)
    sides = {}
    for side in ("source", "destination"):
        endpoint = record[side]
        identity = endpoint["identity"]
        sides[side] = {
            "site": endpoint["site"],
            "path": endpoint["path"],
            "account": identity["account"],
            "host": identity["host_seen"],
        }
    publication = record["publication"]
    next_command = _next_command(record)
    actions = []
    if record["status"] == "open":
        actions.append({"action": "resume", "command": f"hopcopy resume {attempt}"})
    if publication["state"] == "uncertain":
        actions.append({"action": "inspect", "command": f"hopcopy inspect {attempt}"})
    if record["cleanup"] == "pending":
        actions.append({"action": "cleanup", "command": f"hopcopy cleanup {attempt}"})
    return {
        "attempt": attempt,
        "phase": record["phase"],
        "status": record["status"],
        "ends": sides,
        "route": record["route"]["current"],
        "route_history": record["route"].get("history", []),
        "selection": record["selection"],
        "sizes": record["sizes"],
        "hashes": record["hashes"],
        "owned": record["owned"],
        "available_actions": actions,
        "next": next_command,
    }


_SIZE_RE = re.compile(r"^([0-9]+)([KMGT]?)$")
_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_DATETIME_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}"
    r"(?::[0-9]{2}(?:\.[0-9]+)?)?(?:Z|[+-][0-9]{2}:?[0-9]{2})?$"
)
_LIST_PAGE_SIZE = 100


def ls(
    *,
    project: str | None = None,
    site: str | None = None,
    needs_attention: bool = False,
    since: str | None = None,
    min_size: str | None = None,
    all_attempts: bool = False,
    cursor: str | None = None,
) -> dict[str, Any]:
    """List attempts with stable, filter-bound pagination."""
    since_time = _parse_since(since) if since is not None else None
    size_bytes = _parse_size(min_size) if min_size is not None else None
    filters = {
        "project": project,
        "site": site,
        "needs_attention": needs_attention,
        "since": since_time.isoformat() if since_time is not None else None,
        "min_size": size_bytes,
        "all": all_attempts,
    }

    after = None
    recent_cutoff = None
    if cursor is not None:
        payload = _decode_cursor(cursor)
        if payload.get("filters") != filters:
            raise _invalid_cursor("cursor was created with different filters")
        after = payload["after"]
        recent_cutoff = payload.get("recent_cutoff")

    records, unreadable = scan_attempts()
    filtered = [item for item in records if _matches_filters(item, filters, since_time, size_bytes)]
    filtered.sort(key=_list_key, reverse=True)

    if all_attempts:
        selected = [item for item in filtered if not needs_attention or _needs_attention(item)]
    elif needs_attention:
        selected = [item for item in filtered if _needs_attention(item)]
    elif cursor is not None:
        cutoff = tuple(recent_cutoff) if recent_cutoff is not None else None
        selected = [
            item for item in filtered if _needs_attention(item) or (cutoff is not None and _list_key(item) >= cutoff)
        ]
    else:
        recent = filtered[:20]
        selected = [item for item in filtered if _needs_attention(item) or item in recent]
        recent_cutoff = _list_key(recent[-1]) if recent else None

    if after is not None:
        after_key = tuple(after)
        selected = [item for item in selected if _list_key(item) < after_key]
    selected.sort(key=_list_key, reverse=True)
    page = selected[:_LIST_PAGE_SIZE]
    next_cursor = None
    if len(selected) > _LIST_PAGE_SIZE and page:
        next_cursor = encode_cursor(
            {
                "v": 1,
                "filters": filters,
                "after": list(_list_key(page[-1])),
                "recent_cutoff": list(recent_cutoff) if recent_cutoff is not None else None,
            }
        )
    return {
        "items": [_list_item(item) for item in page],
        "cursor": next_cursor,
        "unreadable": unreadable,
    }


def _list_key(record: dict[str, Any]) -> tuple[str, str]:
    return record["created_at"], record["attempt"]


def _matches_filters(
    record: dict[str, Any],
    filters: dict[str, Any],
    since_time: datetime | None,
    size_bytes: int | None,
) -> bool:
    if filters["project"] is not None and record["project"] != filters["project"]:
        return False
    if filters["site"] is not None and filters["site"] not in (
        record["source"]["site"],
        record["destination"]["site"],
    ):
        return False
    if since_time is not None and _record_time(record["created_at"]) < since_time:
        return False
    if size_bytes is not None and (record["sizes"]["bytes"] is None or record["sizes"]["bytes"] < size_bytes):
        return False
    return True


def _record_time(value: str) -> datetime:
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def _parse_since(value: str) -> datetime:
    try:
        if _DATE_RE.fullmatch(value):
            return datetime.combine(date.fromisoformat(value), time.min, tzinfo=UTC)
        if not _DATETIME_RE.fullmatch(value):
            raise ValueError("expected YYYY-MM-DD or an ISO 8601 date-time")
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except ValueError as exc:
        raise ToolError(
            "usage",
            f"invalid --since value {value!r}: expected an ISO 8601 date or date-time",
            exit_class="usage",
            fix="use --since YYYY-MM-DD or an ISO 8601 date-time",
        ) from exc


def _parse_size(value: str) -> int:
    match = _SIZE_RE.fullmatch(value)
    if match is None:
        raise ToolError(
            "usage",
            f"invalid --min-size value {value!r}: expected an integer with optional K, M, G, or T suffix",
            exit_class="usage",
            fix="use --min-size with an integer and optional K, M, G, or T suffix",
        )
    try:
        number = int(match.group(1))
    except ValueError as exc:
        raise ToolError("usage", f"invalid --min-size value {value!r}", exit_class="usage") from exc
    suffix = match.group(2)
    return number * (1024 ** ("KMGT".index(suffix) + 1)) if suffix else number


def _decode_cursor(token: str) -> dict[str, Any]:
    try:
        payload = decode_cursor(token)
        if (
            not isinstance(payload, dict)
            or type(payload.get("v")) is not int
            or payload.get("v") != 1
            or not isinstance(payload.get("filters"), dict)
            or not isinstance(payload.get("after"), list)
            or len(payload["after"]) != 2
            or not all(isinstance(value, str) for value in payload["after"])
            or not _valid_cursor_position(payload["after"])
            or not is_attempt_id(payload["after"][1])
            or (
                payload.get("recent_cutoff") is not None
                and (
                    not isinstance(payload["recent_cutoff"], list)
                    or len(payload["recent_cutoff"]) != 2
                    or not all(isinstance(value, str) for value in payload["recent_cutoff"])
                    or not _valid_cursor_position(payload["recent_cutoff"])
                    or not is_attempt_id(payload["recent_cutoff"][1])
                )
            )
        ):
            raise ValueError("invalid cursor fields")
        return payload
    except (ToolError, UnicodeError, json.JSONDecodeError, ValueError, TypeError) as exc:
        raise _invalid_cursor("cursor cannot be decoded") from exc


def _valid_cursor_position(position: list[str]) -> bool:
    try:
        _record_time(position[0])
    except ValueError:
        return False
    return True


def _invalid_cursor(message: str) -> ToolError:
    return ToolError(
        "usage",
        f"{message}; rerun hopcopy ls without --cursor",
        exit_class="usage",
        fix="rerun hopcopy ls without --cursor",
    )


def add_commands(subparsers: Any) -> None:
    version_parser = subparsers.add_parser("version", help="show package and contract versions")
    _add_json(version_parser)
    version_parser.set_defaults(handler=lambda _args: version())

    receipt_parser = subparsers.add_parser("receipt", help="read an attempt's saved receipt")
    receipt_parser.add_argument("attempt")
    receipt_parser.add_argument("--files", action="store_true")
    _add_json(receipt_parser)
    receipt_parser.set_defaults(handler=lambda args: receipt(args.attempt, files=args.files))

    verify_parser = subparsers.add_parser("verify", help="compare a path with a saved receipt or manifest")
    verify_parser.add_argument("path")
    reference = verify_parser.add_mutually_exclusive_group(required=True)
    reference.add_argument("--receipt")
    reference.add_argument("--manifest")
    _add_json(verify_parser)
    verify_parser.set_defaults(
        handler=lambda args: verify(args.path, receipt_file=args.receipt, manifest_file=args.manifest)
    )

    show_parser = subparsers.add_parser("show", help="show an attempt summary and actions")
    show_parser.add_argument("attempt")
    _add_json(show_parser)
    show_parser.set_defaults(handler=lambda args: show(args.attempt))

    ls_parser = subparsers.add_parser("ls", help="list attempts needing attention and recent attempts")
    ls_parser.add_argument("--project")
    ls_parser.add_argument("--site")
    ls_parser.add_argument("--needs-attention", action="store_true")
    ls_parser.add_argument("--since")
    ls_parser.add_argument("--min-size")
    ls_parser.add_argument("--all", action="store_true")
    ls_parser.add_argument("--cursor")
    _add_json(ls_parser)
    ls_parser.set_defaults(
        handler=lambda args: ls(
            project=args.project,
            site=args.site,
            needs_attention=args.needs_attention,
            since=args.since,
            min_size=args.min_size,
            all_attempts=args.all,
            cursor=args.cursor,
        )
    )


def _add_json(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="write the result as JSON")


def _attempt_not_found(attempt: str) -> ToolError:
    return ToolError("attempt_not_found", f"attempt {attempt!r} was not found", exit_class="usage")


def _load_attempt(attempt: str) -> dict[str, Any]:
    if not is_attempt_id(attempt) or not (attempt_dir(attempt) / "record.json").is_file():
        raise _attempt_not_found(attempt)
    return load_record(attempt)


def _read_reference(receipt_file: str | None, manifest_file: str | None) -> dict[str, Any]:
    filename = receipt_file if receipt_file is not None else manifest_file
    try:
        raw = Path(filename).read_bytes()
    except OSError as exc:
        raise ToolError("usage", f"cannot read verification input {filename!r}: {exc}", exit_class="usage") from exc
    if receipt_file is not None:
        try:
            envelope = json.loads(raw.decode("utf-8"))
            if (
                not isinstance(envelope, dict)
                or envelope.get("ok") is not True
                or not isinstance(envelope.get("result"), dict)
            ):
                raise ValueError("receipt input must be a successful hopcopy receipt --json envelope")
            result = envelope["result"]
            saved = validate_compact_receipt(
                {"receipt": result["receipt"], "files": result["files"]} if "files" in result else result["receipt"]
            )
            compact = saved.get("receipt", saved)
            entries = saved["files"] if "files" in saved else None
            return {"digest": compact["manifest_sha256"], "entries": entries}
        except (UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise ToolError("usage", f"invalid receipt input: {exc}", exit_class="usage") from exc
    try:
        document = parse_manifest(raw)
    except (ValueError, OpError) as exc:
        raise ToolError("usage", f"invalid manifest input: {exc}", exit_class="usage") from exc
    return {"digest": manifest_sha256(document), "entries": document["entries"]}


def _manifest_differences(expected: list[dict[str, Any]], observed: list[dict[str, Any]]) -> list[dict[str, str]]:
    left_by_path = {entry["path"]: entry for entry in expected}
    right_by_path = {entry["path"]: entry for entry in observed}
    differences = []
    for path in sorted(set(left_by_path) | set(right_by_path), key=canonical_path_key):
        left = left_by_path.get(path)
        right = right_by_path.get(path)
        if left is None:
            kind = "extra"
        elif right is None:
            kind = "missing"
        elif left["type"] != right["type"]:
            kind = "type"
        elif left["type"] in ("file", "directory") and left["mode"] != right["mode"]:
            kind = "mode"
        elif left["type"] == "file" and left["size"] != right["size"]:
            kind = "size"
        elif left["type"] == "file" and left["sha256"] != right["sha256"]:
            kind = "content"
        elif left["type"] == "symlink" and left["target"] != right["target"]:
            kind = "target"
        else:
            continue
        differences.append({"path": path, "kind": kind})
    return differences


def _needs_attention(record: dict[str, Any]) -> bool:
    return record["status"] == "open" or record["cleanup"] == "pending" or record["publication"]["state"] == "uncertain"


def _next_command(record: dict[str, Any]) -> str | None:
    attempt = record["attempt"]
    if record["publication"]["state"] == "uncertain":
        return f"hopcopy inspect {attempt}"
    if record["cleanup"] == "pending":
        return f"hopcopy cleanup {attempt}"
    if record["status"] == "open":
        return f"hopcopy resume {attempt}"
    return None


def _list_item(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "attempt": record["attempt"],
        "created": record["created_at"],
        "status": record["status"],
        "phase": record["phase"],
        "route": record["route"]["current"],
        "project": record["project"],
        "run": record["run"],
        "source": {"site": record["source"]["site"], "path": record["source"]["path"]},
        "destination": {"site": record["destination"]["site"], "path": record["destination"]["path"]},
        "bytes": record["sizes"]["bytes"],
        "needs_attention": _needs_attention(record),
    }
