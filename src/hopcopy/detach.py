# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Start a planned copy in a detached resume process."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from . import engine
from .common import checkpoints
from .common.output import ToolError
from .follow import attempt_is_busy
from .plan import _load_config, build_plan, replay_record, replay_request
from .records import (
    attempt_dir,
    attempt_lock,
    finish_request_attempt,
    load_record,
    new_attempt_id,
    require_new_record,
    reserved_attempt_lock,
)


def copy(arguments: Any) -> dict[str, Any]:
    """Plan a copy, save its attempt, and launch its production resume command."""
    if arguments.request_id and not arguments.plan:
        repeated = _replay_detached_request(arguments.request_id)
        if repeated is not None:
            result, should_start = repeated
            if should_start:
                started = _start_child(result["attempt"], _load_config().state_dir, result)
                if started is not None:
                    return started
            return result

    try:
        plan = build_plan(arguments)
    except ToolError as exc:
        if arguments.request_id and exc.code == "attempt_open" and exc.result is not None:
            config = _load_config()
            result = _detached_open_result(exc.result)
            if not attempt_is_busy(attempt_dir(result["attempt"], config.state_dir)):
                started = _start_child(result["attempt"], config.state_dir, result)
                if started is not None:
                    return started
            return result
        raise
    if plan.result.get("outcome") in ("nothing_selected", "already_present", "published") or arguments.plan:
        plan.close()
        return plan.result

    attempt = plan.attempt_id or new_attempt_id()
    record = engine._initial_record(plan, attempt)
    state_dir = plan.config.state_dir
    request_lock = reserved_attempt_lock(arguments.request_id, state_dir) if arguments.request_id else nullcontext()
    try:
        with request_lock:
            if arguments.request_id is not None:
                previous = replay_request(arguments.request_id, state_dir)
                if previous is not None:
                    return _successful_repeat(previous)
            with attempt_lock(attempt_dir(attempt, state_dir)):
                require_new_record(attempt, state_dir)
                engine._save_initial_record(record, plan)
                checkpoints.checkpoint("ctl.attempt_saved")
                if arguments.request_id is not None:
                    finish_request_attempt(arguments.request_id, attempt, state_dir)
        result = engine._result(record)
    except ToolError as exc:
        if arguments.request_id is not None and exc.code == "attempt_open" and exc.result is not None:
            result = _detached_open_result(exc.result)
            should_start = not attempt_is_busy(attempt_dir(result["attempt"], state_dir))
            if should_start:
                plan.close()
                started = _start_child(result["attempt"], state_dir, result)
                if started is not None:
                    return started
            return result
        raise
    finally:
        # The detached child opens its own endpoint sessions after acquiring the attempt lock.
        plan.close()

    result["detached"] = True
    result["next"] = f"hopcopy follow {attempt}"
    started = _start_child(attempt, state_dir, result)
    if started is not None:
        return started
    return result


def _replay_detached_request(request_id: str) -> tuple[dict[str, Any], bool] | None:
    config = _load_config()
    with reserved_attempt_lock(request_id, config.state_dir):
        try:
            result = replay_request(request_id, config.state_dir)
        except ToolError as exc:
            if exc.code != "attempt_open" or exc.result is None:
                raise
            result = _detached_open_result(exc.result)
            return result, not attempt_is_busy(attempt_dir(result["attempt"], config.state_dir))
    if result is None:
        return None
    return _successful_repeat(result), False


def _successful_repeat(result: dict[str, Any]) -> dict[str, Any]:
    repeated = dict(result)
    repeated["detached"] = False
    return repeated


def _detached_open_result(result: dict[str, Any]) -> dict[str, Any]:
    detached = dict(result)
    detached["detached"] = True
    detached["next"] = f"hopcopy follow {detached['attempt']}"
    return detached


def _start_child(
    attempt: str, state_dir: str | os.PathLike[str], result: dict[str, Any], *, direct: bool = False
) -> dict[str, Any] | None:
    log_path = Path(state_dir) / "attempts" / attempt / "detached.log"
    directory = attempt_dir(attempt, state_dir)
    command = [sys.executable, "-m", "hopcopy", "resume", attempt]
    if direct:
        command.append("--direct")
    try:
        with log_path.open("ab") as output:
            child = subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
                env=os.environ.copy(),
                start_new_session=True,
            )
    except OSError as exc:
        failure = dict(result)
        failure["detached"] = False
        failure["next"] = f"hopcopy resume {attempt}"
        raise ToolError(
            "internal",
            f"could not start detached resume for attempt {attempt}: {exc}",
            exit_class="internal",
            result=failure,
            fix=f"hopcopy resume {attempt}",
        ) from exc

    deadline = time.monotonic() + 15
    while True:
        if attempt_is_busy(directory):
            return None
        if child.poll() is not None:
            replayed = replay_record(load_record(attempt, state_dir), request_id=result.get("request_id"))
            result.clear()
            result.update(replayed)
            return result
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.05)


def render_detached(result: dict[str, Any]) -> str:
    """Render a detached start with the attempt and its follow command."""
    from .plan import render_plan

    lines = [render_plan(result)]
    if result.get("attempt"):
        lines.append(f"attempt: {result['attempt']}")
    if result.get("next"):
        lines.append(f"next: {result['next']}")
    return "\n".join(line for line in lines if line)
