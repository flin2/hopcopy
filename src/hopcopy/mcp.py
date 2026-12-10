# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""MCP stdio server exposing HopCopy's typed caller tools."""

from __future__ import annotations

import io
import json
import os
import sys
from typing import Any, TextIO

from . import __version__
from .common.output import ToolError, envelope
from .contract import MCP_TOOLS

_SUPPORTED_PROTOCOLS = ("2025-06-18", "2024-11-05")


def add_commands(subparsers: Any) -> None:
    parser = subparsers.add_parser("mcp", help="serve HopCopy tools over MCP stdio")
    parser.set_defaults(handler=serve, mcp_stdio=True)


def serve() -> int:
    """Serve one JSON-RPC message per input line until standard input ends."""
    return serve_stream(sys.stdin, sys.stdout)


def serve_stream(source: TextIO, destination: TextIO) -> int:
    for line in source:
        try:
            request = json.loads(line, parse_constant=_reject_constant)
        except (json.JSONDecodeError, ValueError, RecursionError):
            _write(destination, _rpc_error(None, -32700, "Parse error"))
            continue

        response, has_response = _dispatch(request)
        if has_response:
            _write(destination, response)
    return 0


def _dispatch(request: Any) -> tuple[dict[str, Any] | None, bool]:
    if not isinstance(request, dict):
        return _rpc_error(None, -32600, "Invalid Request"), True
    if "id" not in request:
        return None, False
    request_id = request["id"]
    invalid_id = isinstance(request_id, bool) or not isinstance(request_id, (str, int, float, type(None)))
    if request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str) or invalid_id:
        return _rpc_error(request_id, -32600, "Invalid Request"), True
    params = request.get("params", {})
    if not isinstance(params, dict):
        return _rpc_error(request_id, -32602, "Invalid params"), True
    try:
        result = _method(request["method"], params)
        response = {"jsonrpc": "2.0", "id": request_id, "result": result}
    except _RPCFault as exc:
        response = _rpc_error(request_id, exc.code, exc.message)
    except Exception as exc:  # Keep server faults off stdout and preserve the RPC stream.
        print(f"hopcopy mcp: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        response = _rpc_error(request_id, -32603, "Internal error")
    return response, True


def _method(method: str, params: dict[str, Any]) -> dict[str, Any]:
    if method == "initialize":
        requested = params.get("protocolVersion")
        protocol = requested if requested in _SUPPORTED_PROTOCOLS else _SUPPORTED_PROTOCOLS[0]
        return {
            "protocolVersion": protocol,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "hopcopy", "version": __version__},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [{"name": name, **tool} for name, tool in MCP_TOOLS.items()]}
    if method == "tools/call":
        return _call_tool(params)
    raise _RPCFault(-32601, "Method not found")


def _call_tool(params: dict[str, Any]) -> dict[str, Any]:
    name = params.get("name")
    arguments = params.get("arguments", {})
    if not isinstance(name, str) or not isinstance(arguments, dict):
        raise _RPCFault(-32602, "Invalid params")
    tool = MCP_TOOLS.get(name)
    if tool is None:
        raise _RPCFault(-32602, f"Unknown tool: {name}")
    try:
        _validate_input(arguments, tool["inputSchema"], "arguments")
    except ValueError as exc:
        raise _RPCFault(-32602, str(exc)) from exc

    if name == "resume_transfer":
        raw_envelope = _resume_detached(arguments["attempt"], arguments.get("direct", False))
    else:
        raw_envelope = _run_cli(_command_args(name, arguments))
    return {
        "content": [{"type": "text", "text": json.dumps(raw_envelope, ensure_ascii=False, separators=(",", ":"))}],
        "structuredContent": raw_envelope,
        "isError": not bool(raw_envelope.get("ok")),
    }


def _command_args(name: str, arguments: dict[str, Any]) -> list[str]:
    operands = []
    if name == "list_transfers":
        argv = ["ls"]
        for key in ("project", "site", "since", "min_size", "cursor"):
            if key in arguments:
                argv.append(f"--{key.replace('_', '-')}={arguments[key]}")
        for key in ("needs_attention", "all"):
            if arguments.get(key):
                argv.append("--" + key.replace("_", "-"))
    elif name == "get_transfer":
        argv = ["show"]
        operands = [arguments["attempt"]]
    elif name in ("plan_transfer", "start_transfer"):
        argv = ["copy"]
        operands = [arguments["source"], arguments["destination"]]
        if name == "plan_transfer":
            argv.append("--plan")
        else:
            argv.extend(("--detach", f"--request-id={arguments['request_id']}"))
        for key, flag in (
            ("files_from", "--files-from"),
            ("if_exists", "--if-exists"),
            ("project", "--project"),
            ("run", "--run"),
            ("actor", "--actor"),
        ):
            if key in arguments:
                argv.append(f"{flag}={arguments[key]}")
        if arguments.get("only") == [] and "files_from" not in arguments:
            # The planner treats an empty selection file as an explicit selection.
            argv.append(f"--files-from={os.devnull}")
        for path in arguments.get("only", []):
            argv.append(f"--only={path}")
        for key in ("read_only", "yes_large"):
            if arguments.get(key):
                argv.append("--" + key.replace("_", "-"))
    elif name == "cleanup_transfer":
        argv = ["cleanup"]
        operands = [arguments["attempt"]]
        if arguments.get("abandon"):
            argv.append("--abandon")
        if "reason" in arguments:
            argv.append(f"--reason={arguments['reason']}")
    else:
        raise AssertionError(f"tool command is not mapped: {name}")
    argv.append("--json")
    if operands:
        argv.extend(("--", *operands))
    return argv


def _run_cli(argv: list[str]) -> dict[str, Any]:
    from .cli import main

    output = io.StringIO()
    previous_stdout, previous_stdin = sys.stdout, sys.stdin
    try:
        sys.stdout = output
        sys.stdin = io.StringIO("")
        main(argv)
    finally:
        sys.stdout, sys.stdin = previous_stdout, previous_stdin
    return _last_envelope(output.getvalue())


def _resume_detached(attempt: str, direct: bool) -> dict[str, Any]:
    from .common.runner import run
    from .detach import _start_child
    from .recovery import _result, _resume_attempt

    output = io.StringIO()

    def resume() -> dict[str, Any]:
        try:
            with _resume_attempt(attempt) as (config, record, complete):
                result = _result(record)
                if complete:
                    return result
        except ToolError as exc:
            if exc.code == "busy":
                exc.fix = f"hopcopy follow {attempt}"
            raise
        result["detached"] = True
        result["next"] = f"hopcopy follow {attempt}"
        finished = _start_child(attempt, config.state_dir, result, direct=direct)
        return result if finished is None else finished

    run(resume, json_output=True, stdout=output)
    return _last_envelope(output.getvalue())


def _last_envelope(output: str) -> dict[str, Any]:
    lines = output.splitlines()
    if lines:
        try:
            value = json.loads(lines[-1])
        except json.JSONDecodeError:
            value = None
        if isinstance(value, dict) and "ok" in value and "result" in value:
            return value
    return envelope(
        error={"code": "internal", "message": "tool produced no JSON envelope", "retry": False, "fix": None}
    )


def _validate_input(value: Any, schema: dict[str, Any], path: str) -> None:
    if schema.get("type") == "object":
        if not isinstance(value, dict):
            raise ValueError(f"{path} must be an object")
        properties = schema.get("properties", {})
        extra = set(value) - set(properties)
        if extra and schema.get("additionalProperties") is False:
            raise ValueError(f"{path} has unknown property {sorted(extra)[0]!r}")
        missing = set(schema.get("required", [])) - set(value)
        if missing:
            raise ValueError(f"{path} is missing required property {sorted(missing)[0]!r}")
        for key, item in value.items():
            if key in properties:
                _validate_input(item, properties[key], f"{path}.{key}")
        return
    expected = schema.get("type")
    valid = {
        "string": lambda item: isinstance(item, str),
        "boolean": lambda item: type(item) is bool,
        "integer": lambda item: type(item) is int,
        "number": lambda item: type(item) in (int, float),
        "array": lambda item: isinstance(item, list),
    }.get(expected)
    if valid is None or not valid(value):
        raise ValueError(f"{path} must be {expected}")
    if "enum" in schema and value not in schema["enum"]:
        raise ValueError(f"{path} must be one of {', '.join(schema['enum'])}")
    if expected == "array":
        for index, item in enumerate(value):
            _validate_input(item, schema["items"], f"{path}[{index}]")


def _reject_constant(value: str) -> None:
    raise ValueError(f"invalid JSON constant {value}")


def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class _RPCFault(Exception):
    def __init__(self, code: int, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


def _write(destination: TextIO, response: dict[str, Any]) -> None:
    destination.write(json.dumps(response, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n")
    destination.flush()
