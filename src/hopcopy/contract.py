# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Machine-readable declaration of the caller-facing contract."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from .common.output import SESSION_ERRORS

CONTRACT_VERSION = 1


def _object(fields: dict[str, Any], *, nullable: bool = False) -> dict[str, Any]:
    return {"type": "object", "nullable": nullable, "fields": fields}


def _array(items: Any, *, nullable: bool = False) -> dict[str, Any]:
    return {"type": "array", "nullable": nullable, "items": items}


def _tagged_union(tag: str, variants: dict[str, Any]) -> dict[str, Any]:
    return {"type": "tagged_union", "tag": tag, "variants": variants}


_ENDPOINT = _object({"site": "string", "path": "string"})
_RECEIPT_ENDPOINT = _object({"site": "string", "path": "string", "account": "string", "host": "string"})
_ACTOR = _object(
    {
        "kind": "string",
        "login": "string",
        "host": "string",
        "tool": "string|null",
        "session": "string|null",
        "model": "string|null",
    }
)
_RECEIPT = _object(
    {
        "schema": "integer",
        "attempt": "string",
        "origin": _object({"workstation": "string", "actor": _ACTOR}),
        "source": _RECEIPT_ENDPOINT,
        "destination": _RECEIPT_ENDPOINT,
        "manifest_sha256": "string",
        "file_count": "integer",
        "byte_count": "integer",
        "verified_at": "string",
        "read_only": "boolean",
    },
    nullable=True,
)
_FILES_ENTRY = _tagged_union(
    "type",
    {
        "file": _object({"path": "string", "type": "string", "mode": "integer", "size": "integer", "sha256": "string"}),
        "symlink": _object({"path": "string", "type": "string", "target": "string"}),
        "directory": _object({"path": "string", "type": "string", "mode": "integer"}),
    },
)
_SPACE_FACTS = _object(
    {"device": "integer|null", "free_bytes": "integer|null", "free_inodes": "integer|null", "known": "boolean"}
)
_SPACE_REPORT = _object(
    {
        "device": "integer|null",
        "paths": _array("string"),
        "need_bytes": "integer",
        "need_inodes": "integer",
        "free_bytes": "integer|null",
        "free_inodes": "integer|null",
        "known": "boolean",
    }
)
_WORK_PLACEMENT = _object({"parent": "string", "space": _SPACE_FACTS}, nullable=True)
_PLAN = _object(
    {
        "bytes": "integer",
        "files": "integer",
        "shape": "string",
        "ends": _object(
            {
                "source": _object({"site": "string", "account": "string", "host": "string"}),
                "destination": _object({"site": "string", "account": "string", "host": "string"}),
            }
        ),
        "work": _object({"source": _WORK_PLACEMENT, "destination": _WORK_PLACEMENT}),
        "publication_method": "string|null",
        "space": _array(_SPACE_REPORT),
        "direct_max_bytes": "integer",
        "route_reason_detail": "string|null",
    }
)
_COPY_FLAGS = [
    "--actor",
    "--direct",
    "--detach",
    "--files-from",
    "--if-exists",
    "--json",
    "--only",
    "--plan",
    "--project",
    "--read-only",
    "--reason",
    "--request-id",
    "--run",
    "--yes-large",
]
_COPY_RESULT = {
    "attempt": "string|null",
    "request_id": "string|null",
    "outcome": "string|null",
    "route": "string|null",
    "route_reason": "string|null",
    "source": _ENDPOINT,
    "destination": _ENDPOINT,
    "phase": "string|null",
    "cleanup": "string",
    "receipt": _RECEIPT,
    "detached": "boolean",
    "next": "string|null",
}
_SUMMARY_ENDPOINT = _object({"site": "string", "path": "string", "account": "string", "host": "string"})
_OWNED = _object({"kind": "string", "side": "string", "location": "string", "state": "string"})
_ACTION = _object({"action": "string", "command": "string"})
_FILE_DIFFERENCE = _object({"path": "string", "kind": "string"})
_ITEM = _object(
    {
        "attempt": "string",
        "created": "string",
        "status": "string",
        "phase": "string",
        "route": "string",
        "project": "string|null",
        "run": "string|null",
        "source": _ENDPOINT,
        "destination": _ENDPOINT,
        "bytes": "integer|null",
        "needs_attention": "boolean",
    }
)
_CHECK = _object({"name": "string", "ok": "boolean", "detail": "string", "fix": "string|null"})
_PROGRESS_EVENT = _object(
    {
        "schema": "integer",
        "event": "string",
        "attempt": "string",
        "phase": "string",
        "bytes_done": "integer|null",
        "bytes_total": "integer|null",
        "time": "string",
    }
)


def _mcp_tool(
    title: str,
    description: str,
    properties: dict[str, Any],
    *,
    required: list[str] | None = None,
    read_only: bool = False,
    open_world: bool = False,
    destructive: bool = False,
) -> dict[str, Any]:
    return {
        "title": title,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": required or [],
            "additionalProperties": False,
        },
        "annotations": {
            "readOnlyHint": read_only,
            "openWorldHint": open_world,
            "destructiveHint": destructive,
        },
    }


_COPY_TOOL_PROPERTIES = {
    "source": {"type": "string"},
    "destination": {"type": "string"},
    "only": {"type": "array", "items": {"type": "string"}},
    "files_from": {"type": "string"},
    "if_exists": {"type": "string", "enum": ["refuse", "same"]},
    "read_only": {"type": "boolean"},
    "project": {"type": "string"},
    "run": {"type": "string"},
    "yes_large": {"type": "boolean"},
    "actor": {"type": "string"},
}
_LS_TOOL_PROPERTIES = {
    "project": {"type": "string"},
    "site": {"type": "string"},
    "needs_attention": {"type": "boolean"},
    "since": {"type": "string"},
    "min_size": {"type": "string"},
    "all": {"type": "boolean"},
    "cursor": {"type": "string"},
}
MCP_TOOLS = {
    "list_transfers": _mcp_tool(
        "List transfers",
        "List HopCopy attempts with the same filters as hopcopy ls.",
        _LS_TOOL_PROPERTIES,
        read_only=True,
    ),
    "get_transfer": _mcp_tool(
        "Get transfer",
        "Show one HopCopy attempt and its available recovery actions.",
        {"attempt": {"type": "string"}},
        required=["attempt"],
        read_only=True,
    ),
    "plan_transfer": _mcp_tool(
        "Plan transfer",
        "Open sessions to both sites to plan a transfer; this changes nothing.",
        _COPY_TOOL_PROPERTIES,
        required=["source", "destination"],
        read_only=True,
        open_world=True,
    ),
    "start_transfer": _mcp_tool(
        "Start transfer",
        "Plan and start a detached transfer.",
        {**_COPY_TOOL_PROPERTIES, "request_id": {"type": "string"}},
        required=["source", "destination", "request_id"],
        open_world=True,
    ),
    "resume_transfer": _mcp_tool(
        "Resume transfer",
        "Resume an interrupted transfer in a detached process.",
        {"attempt": {"type": "string"}, "direct": {"type": "boolean"}},
        required=["attempt"],
        open_world=True,
    ),
    "cleanup_transfer": _mcp_tool(
        "Clean up transfer",
        "Clean up work owned by a transfer, or abandon it with a reason.",
        {"attempt": {"type": "string"}, "abandon": {"type": "boolean"}, "reason": {"type": "string"}},
        required=["attempt"],
        open_world=True,
        destructive=True,
    ),
}

_DECLARATION = {
    "contract_version": CONTRACT_VERSION,
    "events": {
        "progress": {"schema": _PROGRESS_EVENT, "values": ["pack", "transfer", "upload", "download", "unpack", "phase"]}
    },
    "commands": {
        "mcp": {"flags": [], "result": {}},
        "version": {
            "flags": ["--json"],
            "result": {
                "package_version": "string",
                "contract_version": "integer",
                "conventions_version": "integer",
            },
        },
        "copy": {"flags": _COPY_FLAGS, "result": _COPY_RESULT},
        "copy --plan": {"flags": _COPY_FLAGS, "result": {**_COPY_RESULT, "plan": _PLAN}},
        "resume": {"flags": ["--direct", "--json"], "result": _COPY_RESULT},
        "follow": {"flags": ["--json"], "result": _COPY_RESULT},
        "inspect": {
            "flags": ["--json"],
            "result": {
                "attempt": "string",
                "observed_at": "string",
                "phase": "string",
                "ends": _object(
                    {
                        side: _object(
                            {
                                "site": "string",
                                "reachable": "boolean",
                                "account": "string|null",
                                "host": "string|null",
                                "work": _array(
                                    _object(
                                        {
                                            "path": "string",
                                            "present": "boolean|null",
                                            "owned": "boolean|null",
                                        }
                                    )
                                ),
                            }
                        )
                        for side in ("source", "destination")
                    }
                ),
                "publication": _object({"state": "string", "destination": "string|null"}),
                "relay_objects": _array(_object({"object": "string", "present": "boolean|null"})),
                "next": "string|null",
            },
        },
        "receipt": {"flags": ["--files", "--json"], "result": {"receipt": _RECEIPT}},
        "receipt --files": {
            "flags": ["--files", "--json"],
            "result": {"receipt": _RECEIPT, "files": _array(_FILES_ENTRY, nullable=True)},
        },
        "cleanup": {
            "flags": ["--abandon", "--json", "--reason"],
            "result": {
                "attempt": "string",
                "cleanup": "string",
                "abandoned": "boolean",
                "owned": _array(_OWNED),
            },
        },
        "verify": {
            "flags": ["--json", "--manifest", "--receipt"],
            "result": {
                "path": _ENDPOINT,
                "observed_at": "string",
                "match": "boolean",
                "differences": _array(_FILE_DIFFERENCE),
            },
        },
        "show": {
            "flags": ["--json"],
            "result": {
                "attempt": "string",
                "phase": "string",
                "status": "string",
                "ends": _object({"source": _SUMMARY_ENDPOINT, "destination": _SUMMARY_ENDPOINT}),
                "route": "string",
                "route_history": _array(_object({"route": "string", "reason": "string", "at": "string"})),
                "selection": _array("string", nullable=True),
                "sizes": _object({"bytes": "integer|null", "files": "integer|null"}),
                "hashes": _object({"manifest_sha256": "string|null", "archive_sha256": "string|null"}),
                "owned": _array(_OWNED),
                "available_actions": _array(_ACTION),
                "next": "string|null",
            },
        },
        "ls": {
            "flags": [
                "--all",
                "--cursor",
                "--json",
                "--min-size",
                "--needs-attention",
                "--project",
                "--since",
                "--site",
            ],
            "result": {"items": _array(_ITEM), "cursor": "string|null", "unreadable": _array("string")},
        },
        "owns": {
            "flags": ["--json"],
            "result": {
                "path": "string",
                "site": "string",
                "owned": "boolean",
                "attempt": "string|null",
                "kind": "string|null",
                "role": "string|null",
                "evidence": "string|null",
                "matches": _array(_object({"attempt": "string", "kind": "string", "role": "string|null"})),
                "contains": _array(
                    _object(
                        {
                            "attempt": "string",
                            "kind": "string",
                            "role": "string|null",
                            "location": "string",
                            "evidence": "string",
                        }
                    )
                ),
                "unreadable": _array("string"),
                "observed_at": "string|null",
            },
        },
        "guard": {
            "flags": ["--command", "--json"],
            "result": {
                "verdict": "string",
                "reason": "string",
                "fix": "string|null",
                "site": "string|null",
                "tool": "string|null",
            },
        },
        "site check": {
            "flags": ["--json", "--roundtrip", "--with"],
            "result": {"site": "string", "observed_at": "string", "checks": _array(_CHECK)},
        },
    },
    "mcp_tools": MCP_TOOLS,
    "errors": {
        **SESSION_ERRORS,
        "credential_timeout": "unreachable",
        "credential_unavailable": "unreachable",
        "remote_missing": "unreachable",
        "rclone_missing": "unreachable",
        "destination_exists": "refused",
        "no_space": "refused",
        "no_work_place": "refused",
        "destination_parent_missing": "refused",
        "destination_not_writable": "refused",
        "unsupported_source": "refused",
        "selection_missing": "refused",
        "selection_invalid": "usage",
        "archive_invalid": "failed",
        "busy": "refused",
        "confirmation_needed": "refused",
        "route_not_allowed": "refused",
        "already_published": "refused",
        "attempt_abandoned": "refused",
        "record_unsupported": "refused",
        "no_publication_method": "refused",
        "not_owner": "refused",
        "verification_mismatch": "failed",
        "source_changed": "failed",
        "check_failed": "failed",
        "usage": "usage",
        "config_invalid": "usage",
        "site_unknown": "usage",
        "attempt_not_found": "usage",
        "no_remote_operand": "usage",
        "guard_denied": "refused",
        "relay_unavailable": "unreachable",
        "publication_uncertain": "unknown",
        "cleanup_pending": "incomplete",
        "attempt_open": "incomplete",
        "internal": "internal",
        "record_unreadable": "unknown",
        "request_unreadable": "unknown",
        "bad_request": "internal",
        "unknown_op": "internal",
        "channel_refused": "internal",
        "channel_timeout": "internal",
        "channel_unavailable": "internal",
        "interrupted": "interrupted",
    },
}


ERROR_CLASSES = _DECLARATION["errors"]


def declaration() -> dict[str, Any]:
    """Return a fresh copy so callers cannot mutate the canonical declaration."""
    return deepcopy(_DECLARATION)


def _validate_value(value: Any, schema: Any, path: str) -> None:
    if isinstance(schema, str):
        nullable = schema.endswith("|null")
        expected = schema.removesuffix("|null")
        if value is None and nullable:
            return
        valid = {
            "string": lambda item: isinstance(item, str),
            "integer": lambda item: type(item) is int,
            "boolean": lambda item: type(item) is bool,
        }.get(expected)
        if valid is None or not valid(value):
            raise ValueError(f"{path} must be {schema}")
        return
    if not isinstance(schema, dict):
        raise ValueError(f"invalid schema at {path}")
    kind = schema.get("type")
    if value is None and schema.get("nullable", False):
        return
    if kind == "object":
        if not isinstance(value, dict):
            raise ValueError(f"{path} must be object")
        for name, child in schema["fields"].items():
            if name not in value:
                raise ValueError(f"{path} is missing {name}")
            _validate_value(value[name], child, f"{path}.{name}")
    elif kind == "array":
        if not isinstance(value, list):
            raise ValueError(f"{path} must be array")
        for index, item in enumerate(value):
            _validate_value(item, schema["items"], f"{path}[{index}]")
    elif kind == "tagged_union":
        if not isinstance(value, dict):
            raise ValueError(f"{path} must be object")
        tag = schema["tag"]
        variant = value.get(tag)
        if variant not in schema["variants"]:
            raise ValueError(f"{path}.{tag} has an undeclared value: {variant!r}")
        _validate_value(value, schema["variants"][variant], path)
        if value.get(tag) != variant:
            raise ValueError(f"{path}.{tag} must be {variant}")
    else:
        raise ValueError(f"invalid schema type {kind!r} at {path}")


def validate_result(command: str, result: Any, contract: dict[str, Any] | None = None) -> None:
    """Raise ValueError if a command result omits or mis-types declared fields recursively."""
    data = declaration() if contract is None else contract
    try:
        fields = data["commands"][command]["result"]
    except (KeyError, TypeError) as exc:
        raise ValueError(f"command is not declared: {command}") from exc
    if not isinstance(result, dict):
        raise ValueError(f"{command} result must be an object")
    for name, schema in fields.items():
        if name not in result:
            raise ValueError(f"{command} result is missing {name}")
        _validate_value(result[name], schema, f"{command}.result.{name}")


def validate_event(value: Any, contract: dict[str, Any] | None = None) -> None:
    """Raise ValueError if a progress event is missing fields or has invalid types."""
    data = declaration() if contract is None else contract
    event_schema = data["events"]["progress"]
    if not isinstance(value, dict):
        raise ValueError("progress event must be an object")
    if value.get("schema") != 1 or type(value.get("schema")) is not int:
        raise ValueError("progress event schema must be integer 1")
    if value.get("event") not in event_schema["values"]:
        raise ValueError(f"progress event has an undeclared event value: {value.get('event')!r}")
    if set(value) != set(event_schema["schema"]["fields"]):
        raise ValueError("progress event fields do not match the declaration")
    _validate_value(value, event_schema["schema"], "progress event")


def _schema_kind(schema: Any) -> tuple[str, bool]:
    if isinstance(schema, str):
        nullable = schema.endswith("|null")
        return schema.removesuffix("|null"), nullable
    if isinstance(schema, dict):
        return schema.get("type", "invalid"), schema.get("nullable", False)
    return "invalid", False


def _assert_enum_compatible(current: dict[str, Any], baseline: dict[str, Any], path: str) -> None:
    if "enum" not in current:
        return
    if "enum" not in baseline:
        raise AssertionError(f"{path} added an enum restriction")
    for value in baseline["enum"]:
        if value not in current["enum"]:
            raise AssertionError(f"{path} removed enum value {value!r}")


def _assert_schema_compatible(current: Any, baseline: Any, path: str) -> None:
    current_kind, current_nullable = _schema_kind(current)
    baseline_kind, baseline_nullable = _schema_kind(baseline)
    if current_kind != baseline_kind or current_nullable != baseline_nullable:
        raise AssertionError(f"{path} changed type")
    if isinstance(current, dict):
        _assert_enum_compatible(current, baseline if isinstance(baseline, dict) else {}, path)
    if isinstance(baseline, str):
        if isinstance(current, str) and current != baseline:
            raise AssertionError(f"{path} changed type")
        # A previously coarse object/array declaration may gain nested detail additively.
        return
    if isinstance(current, str) or not isinstance(current, dict):
        raise AssertionError(f"{path} changed type")
    if baseline_kind == "object":
        for name, old_schema in baseline["fields"].items():
            if name not in current["fields"]:
                raise AssertionError(f"{path} removed or renamed field {name}")
            _assert_schema_compatible(current["fields"][name], old_schema, f"{path}.{name}")
    elif baseline_kind == "array":
        _assert_schema_compatible(current["items"], baseline["items"], f"{path}[]")
    elif baseline_kind == "tagged_union":
        if current.get("tag") != baseline.get("tag"):
            raise AssertionError(f"{path} changed discriminator")
        for variant, old_schema in baseline["variants"].items():
            if variant not in current["variants"]:
                raise AssertionError(f"{path} removed or renamed variant {variant}")
            _assert_schema_compatible(current["variants"][variant], old_schema, f"{path}.{variant}")


def assert_compatible(current: dict[str, Any], baseline: dict[str, Any]) -> None:
    """Check that the current contract preserves the frozen baseline."""
    if current.get("contract_version") != baseline.get("contract_version"):
        raise AssertionError("contract_version changed against the accepted baseline")
    for section in ("commands", "errors", "events"):
        default = {} if section == "events" else None
        now = current.get(section, default)
        old = baseline.get(section, default)
        if not isinstance(now, dict) or not isinstance(old, dict):
            raise AssertionError(f"{section} must be objects")
        missing = set(old) - set(now)
        if missing:
            raise AssertionError(f"{section} removed or renamed: {sorted(missing)[0]}")
    for name, old_command in baseline["commands"].items():
        command = current["commands"][name]
        for flag in old_command["flags"]:
            if flag not in command["flags"]:
                raise AssertionError(f"command {name} removed or renamed flag {flag}")
        for field, field_schema in old_command["result"].items():
            if field not in command["result"]:
                raise AssertionError(f"command {name} removed or renamed result field {field}")
            _assert_schema_compatible(command["result"][field], field_schema, f"command {name}.result.{field}")
    for code, exit_class in baseline["errors"].items():
        if current["errors"][code] != exit_class:
            raise AssertionError(f"error {code} changed exit class")
    for kind, old_event in baseline.get("events", {}).items():
        event = current["events"][kind]
        _assert_schema_compatible(event["schema"], old_event["schema"], f"event {kind}")
        for value in old_event["values"]:
            if value not in event["values"]:
                raise AssertionError(f"event {kind} removed or renamed value {value}")
    old_tools = baseline.get("mcp_tools", {})
    new_tools = current.get("mcp_tools", {})
    if not isinstance(old_tools, dict) or not isinstance(new_tools, dict):
        raise AssertionError("mcp_tools must be objects")
    missing_tools = set(old_tools) - set(new_tools)
    if missing_tools:
        raise AssertionError(f"MCP tools removed or renamed: {sorted(missing_tools)[0]}")
    for name, old_tool in old_tools.items():
        new_tool = new_tools[name]
        if new_tool.get("annotations") != old_tool.get("annotations"):
            raise AssertionError(f"MCP tool {name} changed annotations")
        old_schema = old_tool["inputSchema"]
        new_schema = new_tool["inputSchema"]
        old_properties = old_schema.get("properties", {})
        new_properties = new_schema.get("properties", {})
        missing_properties = set(old_properties) - set(new_properties)
        if missing_properties:
            raise AssertionError(f"MCP tool {name} removed or renamed input property {sorted(missing_properties)[0]}")
        for prop, old_property in old_properties.items():
            new_property = new_properties[prop]
            _assert_json_schema_compatible(new_property, old_property, f"MCP tool {name}.input.{prop}")
        newly_required = set(new_schema.get("required", [])) - set(old_schema.get("required", []))
        if newly_required:
            raise AssertionError(f"MCP tool {name} made optional input property required: {sorted(newly_required)[0]}")


def _assert_json_schema_compatible(current: dict[str, Any], baseline: dict[str, Any], path: str) -> None:
    if current.get("type") != baseline.get("type"):
        raise AssertionError(f"{path} changed type")
    _assert_enum_compatible(current, baseline, path)
    if baseline.get("type") == "array":
        _assert_json_schema_compatible(current["items"], baseline["items"], f"{path}[]")
