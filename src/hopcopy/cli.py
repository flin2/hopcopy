# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import argparse
import sys

from .common.output import ToolError
from .common.runner import ToolArgumentParser, run
from .common.tool import COMMAND
from .guard import add_commands as add_guard_commands
from .history import add_commands as add_history_commands
from .mcp import add_commands as add_mcp_commands
from .owns import add_commands as add_owns_commands
from .plan import build_plan, render_plan
from .reads import add_commands as add_read_commands
from .sitecmd import add_commands


def main(argv=None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    json_output = "--json" in arguments
    parser = build_parser()
    try:
        parsed = parser.parse_args(arguments)
    except ToolError as exc:
        return run(lambda error=exc: _raise(error), json_output=json_output)
    except SystemExit as exc:
        return int(exc.code or 0)

    if getattr(parsed, "handler", None) is not None:
        parsed.raw_args = arguments
        if getattr(parsed, "mcp_stdio", False):
            return parsed.handler()
        return run(
            lambda: parsed.handler(parsed),
            json_output=json_output or getattr(parsed, "json", False),
            render=getattr(parsed, "renderer", None),
        )

    def missing_command():
        raise ToolError("usage", parser.format_help().rstrip(), exit_class="usage", fix=f"{COMMAND} --help")

    return run(missing_command, json_output=json_output)


def build_parser():
    """Build the real argument parser for command dispatch and contract checks."""
    parser = ToolArgumentParser(prog=COMMAND, description="Copy files between configured sites.")
    parser.add_argument("--json", action="store_true", help="write the result as JSON")
    subparsers = parser.add_subparsers(dest="command")
    add_commands(subparsers)
    _add_copy_command(subparsers)
    _add_recovery_commands(subparsers)
    add_read_commands(subparsers)
    _add_follow_command(subparsers)
    add_history_commands(subparsers)
    add_owns_commands(subparsers)
    add_guard_commands(subparsers)
    add_mcp_commands(subparsers)
    return parser


def _raise(exc: ToolError):
    raise exc


def _copy(arguments):
    from . import progress
    from .engine import run_copy

    progress.configure(bool(arguments.json))
    try:
        if arguments.detach:
            from .detach import copy as detached_copy

            return detached_copy(arguments)
        plan = build_plan(arguments)
        if plan.result.get("outcome") in ("nothing_selected", "already_present", "published"):
            return plan.result
        if arguments.plan:
            plan.close()
            return plan.result
        return run_copy(plan)
    finally:
        progress.finish()


def _render_copy_result(result):
    if isinstance(result, dict) and result.get("detached"):
        from .detach import render_detached

        return render_detached(result)
    return render_plan(result)


def _add_copy_command(subparsers):
    copy = subparsers.add_parser("copy", help="plan or copy one file or directory")
    copy.add_argument("source")
    copy.add_argument("destination")
    copy.add_argument("--only", action="append", default=[])
    copy.add_argument("--files-from")
    copy.add_argument("--if-exists", choices=("refuse", "same"), default="refuse")
    copy.add_argument("--read-only", action="store_true")
    copy.add_argument("--yes-large", action="store_true")
    copy.add_argument("--project")
    copy.add_argument("--run")
    copy.add_argument("--request-id")
    copy.add_argument("--actor")
    copy.add_argument("--direct", action="store_true")
    copy.add_argument("--reason")
    copy.add_argument("--plan", action="store_true")
    copy.add_argument("--detach", action="store_true")
    copy.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="write the result as JSON")
    copy.set_defaults(handler=_copy, renderer=_render_copy_result)


def _add_recovery_commands(subparsers):
    resume = subparsers.add_parser("resume", help="continue an interrupted attempt")
    resume.add_argument("attempt")
    resume.add_argument("--direct", action="store_true")
    resume.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="write the result as JSON")
    resume.set_defaults(handler=_resume, renderer=_render_recovery)

    cleanup = subparsers.add_parser("cleanup", help="retry cleanup or abandon an unpublished attempt")
    cleanup.add_argument("attempt")
    cleanup.add_argument("--abandon", action="store_true")
    cleanup.add_argument("--reason")
    cleanup.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="write the result as JSON")
    cleanup.set_defaults(handler=_cleanup, renderer=_render_recovery)

    inspect = subparsers.add_parser("inspect", help="observe owned work and publication evidence")
    inspect.add_argument("attempt")
    inspect.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="write the result as JSON")
    inspect.set_defaults(handler=_inspect, renderer=_render_recovery)


def _add_follow_command(subparsers):
    follow = subparsers.add_parser("follow", help="follow an attempt's live progress")
    follow.add_argument("attempt")
    follow.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="write progress events as JSON")
    follow.set_defaults(handler=_follow, renderer=_render_recovery)


def _resume(arguments):
    from . import progress
    from .recovery import resume

    progress.configure(bool(arguments.json))
    try:
        return resume(arguments.attempt, direct=arguments.direct)
    finally:
        progress.finish()


def _follow(arguments):
    from .follow import follow

    return follow(arguments.attempt, json_output=arguments.json)


def _cleanup(arguments):
    from .recovery import cleanup

    if arguments.reason is not None and not arguments.abandon:
        raise ToolError("usage", "--reason requires --abandon", exit_class="usage")
    return cleanup(arguments.attempt, abandon=arguments.abandon, reason=arguments.reason)


def _inspect(arguments):
    from .recovery import inspect

    return inspect(arguments.attempt)


def _render_recovery(result):
    from .recovery import render_result

    return render_result(result)
