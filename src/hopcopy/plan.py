# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Preflight copy operands and decide route and work placement."""

from __future__ import annotations

import json
import re
import shlex
import socket
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import progress, relayctl
from .common import checkpoints
from .common.actor import current_actor
from .common.config import Config, effective_alias, load_config
from .common.output import EXIT_TABLE, ToolError, envelope, error_object, exit_code, observed_at
from .common.sites import Site, list_sites, load_site
from .contract import ERROR_CLASSES
from .endpoint import manifest
from .endpoint.server import OpError
from .receipts import build_compact_receipt
from .records import (
    append_journal,
    attempt_dir,
    attempt_lock,
    build_record,
    ensure_journal_outcome,
    finish_request_attempt,
    finish_request_refused,
    is_open,
    load_record,
    load_request,
    new_attempt_id,
    require_new_record,
    reserve_request,
    reserved_attempt_lock,
    save_record,
    write_attempt_file,
)
from .remote import open_endpoint_session
from .settings import CONFIG_KEYS, SITE_TABLES

_SITE_OPERAND = re.compile(r"^([a-z0-9][a-z0-9_-]*):(.*)$", re.DOTALL)
_DIRECT_ORDER = {"never": 0, "small": 1, "allowed": 2}
_FALLBACK_ORDER = {"never": 0, "evidence": 1}


@dataclass
class CopyPlan:
    result: dict[str, Any]
    sessions: dict[str, Any]
    args: Any
    config: Config | None
    source_site: Site | None
    destination_site: Site | None
    source_facts: dict[str, Any] | None = None
    destination_facts: dict[str, Any] | None = None
    source_manifest: dict[str, Any] | None = None
    attempt_id: str | None = None
    route_policy: dict[str, Any] | None = None

    def close(self) -> None:
        for session in self.sessions.values():
            session.close()
        self.sessions.clear()


def _load_config() -> Config:
    return load_config(CONFIG_KEYS, site_tables=SITE_TABLES)


def _local_site(config: Config) -> Site:
    sites = list_sites(config=config)
    broken = [item for item in sites if item.error is not None]
    if broken:
        raise ToolError(
            "config_invalid", f"cannot identify the workstation site: {broken[0].error.message}", exit_class="usage"
        )
    local = [
        item.site for item in sites if item.site is not None and effective_alias(item.site, config).value == "local"
    ]
    if len(local) != 1:
        raise ToolError(
            "config_invalid",
            "exactly one site must have effective SSH alias 'local'",
            exit_class="usage",
            fix='map this workstation\'s site to "local" in config.toml [alias]',
        )
    return local[0]


def _operand_site(text: str, config: Config, local: Site) -> tuple[Site, str]:
    if not text:
        raise ToolError("usage", "operands must be nonempty paths", exit_class="usage")
    match = _SITE_OPERAND.match(text)
    if match:
        if not match.group(2):
            raise ToolError("usage", "a SITE:PATH operand needs a path after the colon", exit_class="usage")
        return load_site(match.group(1), SITE_TABLES, config=config), match.group(2)
    return local, text


def _selection(arguments: Any) -> list[str] | None:
    paths = list(arguments.only or [])
    explicit = bool(arguments.only)
    if arguments.files_from is not None:
        explicit = True
        try:
            text = Path(arguments.files_from).read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            raise ToolError(
                "usage",
                f"cannot read --files-from {arguments.files_from!r}: {exc}",
                exit_class="usage",
                fix="correct the --files-from path and provide a UTF-8 file",
            ) from exc
        paths.extend(line for line in text.splitlines() if line.strip())
    if not explicit:
        return None
    try:
        normalized = manifest.normalise_selection(paths)
    except OpError as exc:
        raise ToolError(
            exc.code,
            exc.message,
            exit_class="usage",
            fix="use normalized relative paths below a directory source",
        ) from exc
    return normalized


def _journal(
    arguments: Any,
    actor: dict[str, Any],
    *,
    error: ToolError | None,
    outcome: str,
    source: dict[str, Any] | None,
    destination: dict[str, Any] | None,
    route: str | None = None,
) -> None:
    if arguments.plan:
        return
    append_journal(
        {
            "schema": 1,
            "at": observed_at(),
            "attempt": None,
            "request_id": arguments.request_id,
            "outcome": outcome,
            "exit": 0 if error is None else exit_code(error.exit_class),
            "error": None if error is None else {"code": error.code, "message": error.message},
            "source": {"site": None, "path": None} if source is None else source,
            "destination": {"site": None, "path": None} if destination is None else destination,
            "route": route,
            "project": arguments.project,
            "run": arguments.run,
            "actor": actor,
            "workstation": socket.gethostname(),
        }
    )


def _refuse(
    arguments: Any,
    actor: dict[str, Any],
    error: ToolError,
    source: dict[str, Any] | None,
    destination: dict[str, Any] | None,
    route: str | None = None,
    *,
    reserved_attempt: str | None = None,
    state_dir: Path | None = None,
) -> CopyPlan:
    lock = nullcontext() if reserved_attempt is None else reserved_attempt_lock(arguments.request_id, state_dir)
    with lock:
        if reserved_attempt is not None:
            previous = replay_request(arguments.request_id, state_dir)
            if previous is not None:
                return CopyPlan(previous, {}, None, None, None, None)
            if error.code == "busy":
                raise error
            if error.exit_class in ("usage", "refused"):
                finish_request_refused(
                    arguments.request_id,
                    envelope(result=error.result, error=error_object(error)),
                    exit_code(error.exit_class),
                    state_dir,
                )
        _journal(
            arguments,
            actor,
            error=error,
            outcome="refused",
            source=source,
            destination=destination,
            route=route,
        )
    raise error


def _raw_journal_operand(text: str) -> dict[str, str | None]:
    match = _SITE_OPERAND.match(text)
    if match:
        return {"site": match.group(1), "path": match.group(2)}
    return {"site": None, "path": text}


def _refusal_fix(exc: ToolError, source_site: Site, destination_site: Site) -> None:
    if exc.fix is not None:
        return
    fixes = {
        "destination_parent_missing": "choose a destination whose parent already exists as a directory",
        "no_space": "free space or inodes on the reported device, then retry",
        "selection_invalid": "use relative paths below a directory source",
        "selection_missing": "remove or correct the missing path in --only or --files-from",
        "unsupported_source": "use a regular file or directory as the source",
        "no_work_place": "add a usable [work] parents entry on the affected site",
    }
    if exc.code == "identity_mismatch":
        exc.fix = f"check [site] user and hostnames in {source_site.path} and {destination_site.path}"
    else:
        exc.fix = fixes.get(exc.code)


def governing_route_policy(source_site: Site, destination_site: Site, local_site_key: str | None = None):
    """Return the frozen route settings using the same governing sites as route selection."""
    governed = _governing_sites(source_site, destination_site, local_site_key)
    route_settings = [site.tables.get("route", {}) for site in governed]
    direct = min((item.get("direct", "small") for item in route_settings), key=lambda item: _DIRECT_ORDER[item])
    direct_max_bytes = min((item.get("direct_max_bytes", 1048576) for item in route_settings), default=1048576)
    fallback = min(
        (item.get("fallback", "evidence") for item in route_settings), key=lambda item: _FALLBACK_ORDER[item]
    )
    return {"direct": direct, "direct_max_bytes": direct_max_bytes, "fallback": fallback}


def choose_route(
    source_site: Site,
    destination_site: Site,
    byte_count: int,
    direct: bool,
    reason: str | None,
    *,
    local_site_key: str | None = None,
):
    """Choose a route using the applicable single-site or stricter pair policy."""
    governed = _governing_sites(source_site, destination_site, local_site_key)
    policy = governing_route_policy(source_site, destination_site, local_site_key)
    direct_setting = policy["direct"]
    limit = policy["direct_max_bytes"]
    relay_at_both = "relay" in source_site.tables and "relay" in destination_site.tables
    if direct_setting == "never" and relay_at_both:
        return "relay", "direct_never", None
    if direct and direct_setting == "allowed":
        return "direct", "direct_requested", reason
    if byte_count <= limit and direct_setting != "never":
        return "direct", "small_payload", None
    if byte_count > limit and relay_at_both and not direct:
        return "relay", "large_payload", None
    if not relay_at_both and direct_setting != "never":
        return "direct", "no_relay", None
    setting_name = "[route] direct" if direct_setting == "never" else "[relay]"
    raise ToolError(
        "route_not_allowed",
        f"no allowed route for this payload; check {setting_name} on {', '.join(site.key for site in governed)}",
        exit_class="refused",
        fix=f"configure {setting_name} or use an allowed route policy",
    )


def _governing_sites(source_site: Site, destination_site: Site, local_site_key: str | None) -> list[Site]:
    if source_site.key == destination_site.key:
        return [source_site]
    elif source_site.key == local_site_key:
        return [destination_site]
    elif destination_site.key == local_site_key:
        return [source_site]
    return [source_site, destination_site]


def _route_limit(source_site: Site, destination_site: Site, local_site_key: str) -> int:
    return governing_route_policy(source_site, destination_site, local_site_key)["direct_max_bytes"]


def _identity_endpoint(site: Site, session: Any, path: str) -> dict[str, Any]:
    hello = session.hello
    return {
        "site": site.key,
        "path": path,
        "identity": {
            "account": hello["user"],
            "hostnames": list(site.site["hostnames"]),
            "host_seen": hello["host"],
        },
    }


def _receipt_endpoint(site: Site, session: Any, path: str) -> dict[str, str]:
    return {"site": site.key, "path": path, "account": session.hello["user"], "host": session.hello["host"]}


def _method_for_probe(probe: dict[str, Any]) -> str | None:
    return probe.get("method")


def _empty_result(source: dict[str, Any], destination: dict[str, Any], args: Any) -> dict[str, Any]:
    return {
        "outcome": "nothing_selected",
        "attempt": None,
        "request_id": args.request_id,
        "route": None,
        "route_reason": None,
        "source": source,
        "destination": destination,
        "phase": None,
        "cleanup": "none",
        "receipt": None,
        "detached": False,
        "next": None,
    }


def _build_already_present(plan: CopyPlan, manifest_result: dict[str, Any]) -> dict[str, Any]:
    args = plan.args
    source_facts = plan.source_facts
    destination_facts = plan.destination_facts
    source_session = plan.sessions[plan.source_site.key]
    destination_session = plan.sessions[plan.destination_site.key]
    source_record = _identity_endpoint(plan.source_site, source_session, source_facts["path"])
    destination_record = _identity_endpoint(plan.destination_site, destination_session, destination_facts["path"])
    route, reason = plan.result["route"], plan.result["route_reason"]
    manifest_doc = manifest_result["manifest"]
    attempt = plan.attempt_id or new_attempt_id()
    source_receipt = _receipt_endpoint(plan.source_site, source_session, source_facts["path"])
    destination_receipt = _receipt_endpoint(plan.destination_site, destination_session, destination_facts["path"])
    actor = current_actor(flag=args.actor)
    receipt = build_compact_receipt(
        attempt,
        {"workstation": socket.gethostname(), "actor": actor},
        source_receipt,
        destination_receipt,
        manifest_doc,
        observed_at(),
        read_only=args.read_only,
    )
    record = build_record(
        attempt=attempt,
        source=source_record,
        destination=destination_record,
        shape=source_facts["type"],
        options={
            "if_exists": args.if_exists,
            "read_only": args.read_only,
            "yes_large": args.yes_large,
            "direct": args.direct,
            "reason": args.reason,
        },
        policy={
            "source": plan.source_site.tables.get("route", {}),
            "destination": plan.destination_site.tables.get("route", {}),
            "route": plan.route_policy,
            "confirm_above_bytes": plan.config.values.get("confirm_above_bytes"),
        },
        route={"current": route, "reason": reason, "history": []},
        actor=actor,
        request_id=args.request_id,
        project=args.project,
        run=args.run,
        status="closed",
        phase="created",
        outcome="already_present",
        selection=args.selection,
        publication={
            "method": None,
            "state": "not_published",
            "destination": destination_facts["path"],
            "receipt": receipt,
        },
        cleanup="none",
        sizes={"bytes": source_facts["bytes"], "files": source_facts["files"]},
        hashes={"manifest_sha256": receipt["manifest_sha256"], "archive_sha256": None},
    )
    published_manifest = json.loads(manifest.canonical_json(manifest_doc).decode("utf-8"))
    if args.read_only:
        for entry in published_manifest["entries"]:
            if "mode" in entry:
                entry["mode"] &= ~0o222
    state_dir = plan.config.state_dir
    lock = reserved_attempt_lock(args.request_id, state_dir) if args.request_id else nullcontext()
    with lock:
        if args.request_id:
            previous = replay_request(args.request_id, state_dir)
            if previous is not None:
                return previous
        with attempt_lock(attempt_dir(attempt, state_dir)):
            require_new_record(attempt, state_dir)
            write_attempt_file(
                attempt,
                "receipt.json",
                (json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"),
                state_dir,
            )
            write_attempt_file(attempt, "manifest.json", manifest.canonical_json(published_manifest), state_dir)
            save_record(record, state_dir)
            progress.begin(attempt, state_dir, record["phase"])
            progress.phase_saved(record["phase"])
            checkpoints.checkpoint("ctl.attempt_saved")
            if args.request_id:
                finish_request_attempt(args.request_id, attempt, state_dir)
            ensure_journal_outcome(record, state_dir)
    return _record_result(record)


def _record_result(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "outcome": record["outcome"],
        "attempt": record["attempt"],
        "request_id": record["request_id"],
        "route": record["route"]["current"],
        "route_reason": record["route"]["reason"],
        "source": {"site": record["source"]["site"], "path": record["source"]["path"]},
        "destination": {"site": record["destination"]["site"], "path": record["destination"]["path"]},
        "phase": record["phase"],
        "cleanup": record["cleanup"],
        "receipt": record["publication"]["receipt"],
        "detached": False,
        "next": f"hopcopy resume {record['attempt']}" if is_open(record) else None,
    }


def abandoned_error(record: dict[str, Any]) -> ToolError:
    attempt = record["attempt"]
    result = _record_result(record)
    result["next"] = f"hopcopy show {attempt}"
    return ToolError(
        "attempt_abandoned",
        f"attempt {attempt} was abandoned",
        exit_class=ERROR_CLASSES["attempt_abandoned"],
        fix=result["next"],
        result=result,
    )


def replay_request(request_id: str, state_dir: Path | None = None) -> dict[str, Any] | None:
    """Answer a settled request under its request lock, then its attempt lock if needed."""
    entry = load_request(request_id, state_dir)
    if entry is None:
        return None
    if entry["state"] == "refused":
        stored = entry["refusal"]
        body = stored["envelope"]
        error = body.get("error") or {}
        raise ToolError(
            error.get("code", "internal"),
            error.get("message", "stored request was refused"),
            exit_class=dict(EXIT_TABLE)[stored["exit"]],
            retry=bool(error.get("retry", False)),
            fix=error.get("fix"),
            result=body.get("result"),
        )
    try:
        record = load_record(entry["attempt"], state_dir)
    except ToolError as exc:
        if entry["state"] == "planning" and isinstance(exc.__cause__, FileNotFoundError):
            return None
        raise
    if entry["state"] == "planning":
        finish_request_attempt(request_id, entry["attempt"], state_dir)
    if record["status"] == "closed" and record["outcome"] in ("published", "already_present"):
        try:
            with attempt_lock(attempt_dir(entry["attempt"], state_dir)):
                record = load_record(entry["attempt"], state_dir)
                if record["status"] == "closed" and record["outcome"] in ("published", "already_present"):
                    ensure_journal_outcome(record, state_dir)
        except ToolError as exc:
            if exc.code != "busy":
                raise
    return replay_record(record, request_id=request_id)


def replay_record(record: dict[str, Any], *, request_id: str | None = None) -> dict[str, Any]:
    """Return the copy-replay result or error for an already loaded attempt record."""
    if record["status"] == "abandoned":
        raise abandoned_error(record)
    result = _record_result(record)
    if is_open(record):
        description = (
            f"request {request_id!r} already has open attempt {record['attempt']} at phase {record['phase']}"
            if request_id is not None
            else f"attempt {record['attempt']} is open at phase {record['phase']}"
        )
        raise ToolError(
            "attempt_open",
            description,
            exit_class="incomplete",
            fix=f"hopcopy resume {record['attempt']}",
            result=result,
        )
    if record["outcome"] in ("published", "already_present"):
        return result
    errors = record.get("errors", [])
    if errors:
        last = errors[-1]
        result["next"] = relayctl.resume_command(record)
        raise ToolError(
            last["code"],
            last["message"],
            exit_class=ERROR_CLASSES.get(last["code"], "internal"),
            fix=result["next"],
            result=result,
        )
    return result


def build_plan(arguments: Any) -> CopyPlan:
    """Build an endpoint-verified plan; successful sessions stay open for the engine."""
    if arguments.request_id and not arguments.plan:
        with reserved_attempt_lock(arguments.request_id):
            previous = replay_request(arguments.request_id)
        if previous is not None:
            return CopyPlan(previous, {}, None, None, None, None)
    actor = current_actor(flag=arguments.actor)
    try:
        for label in ("project", "run", "request_id"):
            value = getattr(arguments, label)
            if value is not None and not value:
                raise ToolError("usage", f"--{label.replace('_', '-')} must not be empty", exit_class="usage")
        if arguments.plan and arguments.request_id is not None:
            raise ToolError("usage", "--request-id cannot be used with --plan", exit_class="usage")
        if bool(arguments.direct) != bool(arguments.reason):
            raise ToolError(
                "usage",
                "--direct and --reason must be used together",
                exit_class="usage",
                fix="pass both --direct and --reason TEXT, or neither",
            )
        selection = _selection(arguments)
    except ToolError as exc:
        _journal(
            arguments,
            actor,
            error=exc,
            outcome="refused",
            source=_raw_journal_operand(arguments.source),
            destination=_raw_journal_operand(arguments.destination),
        )
        raise
    arguments.selection = selection
    try:
        config = _load_config()
        local = _local_site(config)
    except ToolError as exc:
        return _refuse(
            arguments,
            actor,
            exc,
            {"site": None, "path": arguments.source},
            {"site": None, "path": arguments.destination},
        )
    try:
        source_site, source_operand = _operand_site(arguments.source, config, local)
    except ToolError as exc:
        return _refuse(
            arguments,
            actor,
            exc,
            {"site": None, "path": arguments.source},
            {"site": None, "path": arguments.destination},
        )
    try:
        destination_site, destination_operand = _operand_site(arguments.destination, config, local)
    except ToolError as exc:
        return _refuse(
            arguments,
            actor,
            exc,
            {"site": source_site.key, "path": source_operand},
            {"site": None, "path": arguments.destination},
        )
    source_stub = {"site": source_site.key, "path": source_operand}
    destination_stub = {"site": destination_site.key, "path": destination_operand}
    if selection == []:
        result = _empty_result(source_stub, destination_stub, arguments)
        _journal(
            arguments, actor, error=None, outcome="nothing_selected", source=source_stub, destination=destination_stub
        )
        return CopyPlan(result, {}, arguments, config, source_site, destination_site)

    reserved_attempt = None
    if arguments.request_id is not None:
        entry, created = reserve_request(arguments.request_id, new_attempt_id(), config.state_dir)
        if created:
            checkpoints.checkpoint("ctl.request_saved")
        else:
            with reserved_attempt_lock(arguments.request_id, config.state_dir):
                previous = replay_request(arguments.request_id, config.state_dir)
            if previous is not None:
                return CopyPlan(previous, {}, None, None, None, None)
        reserved_attempt = entry["attempt"]

    if source_site.key == local.key and destination_site.key == local.key:
        error = ToolError(
            "no_remote_operand",
            "at least one operand must be a remote site",
            exit_class="usage",
            fix="use a SITE:PATH operand for one end of the copy",
        )
        return _refuse(
            arguments,
            actor,
            error,
            source_stub,
            destination_stub,
            reserved_attempt=reserved_attempt,
            state_dir=config.state_dir,
        )

    sessions: dict[str, Any] = {}
    route: str | None = None
    source_result: dict[str, Any] = source_stub
    destination_result: dict[str, Any] = destination_stub
    try:
        # engine/direct-route reserves --request-id here, before the first endpoint session.
        for site in (source_site, destination_site):
            if site.key not in sessions:
                sessions[site.key] = open_endpoint_session(site, config)
        source_session = sessions[source_site.key]
        destination_session = sessions[destination_site.key]
        source_facts = source_session.request(
            "operand_facts", {"role": "source", "path": source_operand, "selection": selection}
        )
        destination_facts = destination_session.request(
            "operand_facts", {"role": "destination", "path": destination_operand, "selection": None}
        )
        source_result = {"site": source_site.key, "path": source_facts["path"]}
        destination_result = {"site": destination_site.key, "path": destination_facts["path"]}
        byte_count = source_facts["bytes"]
        confirm_limit = config.values.get("confirm_above_bytes", 21474836480)
        route_error = None
        route_policy = governing_route_policy(source_site, destination_site, local.key)
        try:
            route, route_reason, route_reason_text = choose_route(
                source_site,
                destination_site,
                byte_count,
                arguments.direct,
                arguments.reason,
                local_site_key=local.key,
            )
        except ToolError as exc:
            route_error = exc
            route, route_reason, route_reason_text = None, None, None
        if byte_count > confirm_limit and not arguments.yes_large:
            fix = _without_plan(arguments)
            if "--yes-large" not in fix.split():
                fix += " --yes-large"
            message = (
                f"payload is {byte_count} bytes, above confirm_above_bytes={confirm_limit}; "
                f"source {source_result['site']}:{source_result['path']} to "
                f"destination {destination_result['site']}:{destination_result['path']}; "
                f"planned route is {route or 'unavailable'} ({route_reason or 'route_not_allowed'})"
            )
            raise ToolError(
                "confirmation_needed",
                message,
                exit_class="refused",
                fix=fix,
            )
        if route_error is not None:
            raise route_error

        if destination_facts["exists"] and arguments.if_exists == "refuse":
            raise ToolError(
                "destination_exists",
                f"destination already exists: {destination_facts['path']}",
                exit_class="refused",
                fix="choose a new destination or use --if-exists same",
            )

        result_base = {
            "outcome": "planned",
            "attempt": None,
            "request_id": arguments.request_id,
            "route": route,
            "route_reason": route_reason,
            "source": source_result,
            "destination": destination_result,
            "phase": None,
            "cleanup": "none",
            "receipt": None,
            "detached": False,
            "next": _without_plan(arguments),
        }
        plan = CopyPlan(
            result_base,
            sessions,
            arguments,
            config,
            source_site,
            destination_site,
            source_facts,
            destination_facts,
            attempt_id=reserved_attempt,
            route_policy=route_policy,
        )

        if destination_facts["exists"] and arguments.if_exists == "same":
            source_manifest = source_session.request(
                "build_manifest", {"source": source_facts["path"], "selection": selection}
            )
            comparison = destination_session.request(
                "compare_existing",
                {
                    "destination": destination_facts["path"],
                    "manifest": source_manifest["manifest"],
                    "read_only": arguments.read_only,
                },
            )
            if not comparison["same"]:
                first = comparison["differences"][0] if comparison["differences"] else {"path": ".", "kind": "content"}
                differences_text = json.dumps(comparison["differences"], ensure_ascii=False, separators=(",", ":"))
                error = ToolError(
                    "destination_exists",
                    f"destination differs at {first['path']} ({first['kind']}); differences: {differences_text}",
                    exit_class="refused",
                    fix="choose a new destination or make the existing destination identical",
                )
                error.detail = comparison["differences"]
                raise error
            plan.source_manifest = source_manifest
            if not arguments.plan:
                plan.result = _build_already_present(plan, source_manifest)
                plan.close()
                return plan

        # Policy decisions for each endpoint determine its required write footprint.
        work = {"source": None, "destination": None}
        space_reports: list[dict[str, Any]] = []
        archive_bytes = byte_count + 1536 * source_facts["entries"] + 10240
        archive_inodes = source_facts["entries"] + 8
        if route == "relay":
            sender_work = source_session.request(
                "work_place",
                {
                    "role": "sender",
                    "parents": source_site.tables.get("work", {}).get("parents", []),
                    "synced_roots": source_site.tables.get("work", {}).get("synced_roots", []),
                    "need_bytes": 0,
                    "need_inodes": 0,
                },
            )
            work["source"] = {"parent": sender_work["parent"], "space": sender_work["space"]}
            sender_space = source_session.request(
                "space_check",
                {"needs": [{"path": sender_work["parent"], "bytes": archive_bytes, "inodes": archive_inodes}]},
            )
            space_reports.extend({"site": source_site.key, **item} for item in sender_space["devices"])
        else:
            sender_space = source_session.request("space_check", {"needs": []})
            space_reports.extend({"site": source_site.key, **item} for item in sender_space["devices"])

        receiver_work = destination_session.request(
            "work_place",
            {
                "role": "receiver",
                "parents": destination_site.tables.get("work", {}).get("parents", []),
                "synced_roots": destination_site.tables.get("work", {}).get("synced_roots", []),
                "destination": destination_facts["path"],
                "need_bytes": 0,
                "need_inodes": 0,
            },
        )
        work["destination"] = {"parent": receiver_work["parent"], "space": receiver_work["space"]}
        receiver_needs = [{"path": receiver_work["parent"], "bytes": byte_count, "inodes": source_facts["entries"]}]
        if route == "relay":
            receiver_needs.append({"path": receiver_work["parent"], "bytes": archive_bytes, "inodes": archive_inodes})
        receiver_space = destination_session.request("space_check", {"needs": receiver_needs})
        space_reports.extend({"site": destination_site.key, **item} for item in receiver_space["devices"])

        publication_method = None
        probe = destination_session.request(
            "plan_probe",
            {"parent": receiver_work["parent"], "shape": source_facts["type"], "create": not arguments.plan},
        )
        publication_method = _method_for_probe(probe)
        if probe.get("parent_exists") and publication_method is None:
            publication_fix = (
                f"choose a work parent with supported publication methods in {destination_site.key}'s [work] parents"
            )
            raise ToolError(
                "no_publication_method",
                f"no supported publication method for {source_facts['type']} in {receiver_work['parent']}",
                exit_class="refused",
                fix=publication_fix,
            )

        result_base["plan"] = {
            "bytes": byte_count,
            "files": source_facts["files"],
            "shape": source_facts["type"],
            "direct_max_bytes": _route_limit(source_site, destination_site, local.key),
            "route_reason_detail": route_reason_text,
            "ends": {
                "source": {
                    "site": source_site.key,
                    "account": source_session.hello["user"],
                    "host": source_session.hello["host"],
                },
                "destination": {
                    "site": destination_site.key,
                    "account": destination_session.hello["user"],
                    "host": destination_session.hello["host"],
                },
            },
            "work": work,
            "publication_method": publication_method,
            "space": space_reports,
        }
        return plan
    except ToolError as exc:
        if exc.code == "unsupported_source" and "source final component is a symlink; target: " in exc.message:
            target = exc.message.partition("target: ")[2]
            exc.fix = f"use the symlink target as the source: {target}"
        if exc.code == "identity_mismatch":
            # Session opening asserts identity before an endpoint can inspect paths.
            source_result = source_stub
            destination_result = destination_stub
        _refusal_fix(exc, source_site, destination_site)
        for session in sessions.values():
            session.close()
        return _refuse(
            arguments,
            actor,
            exc,
            source_result,
            destination_result,
            route,
            reserved_attempt=reserved_attempt,
            state_dir=config.state_dir,
        )
    except OpError as exc:
        exit_class = "usage" if exc.code == "selection_invalid" else "internal"
        tool_error = ToolError(exc.code, exc.message, exit_class=exit_class)
        _refusal_fix(tool_error, source_site, destination_site)
        for session in sessions.values():
            session.close()
        return _refuse(
            arguments,
            actor,
            tool_error,
            source_result,
            destination_result,
            route,
            reserved_attempt=reserved_attempt,
            state_dir=config.state_dir,
        )
    finally:
        # A successful plan intentionally keeps sessions for engine/direct-route.
        pass


def _without_plan(arguments: Any) -> str:
    raw = getattr(arguments, "raw_args", None)
    if raw is None:
        return "hopcopy copy"
    return "hopcopy " + shlex.join([item for item in raw if item not in ("--plan", "--detach")])


def render_plan(result: dict[str, Any]) -> str:
    lines = []
    route = result.get("route")
    plan = result.get("plan")
    if route and plan:
        reason = result.get("route_reason")
        amount = plan.get("bytes", 0)
        limit = plan.get("direct_max_bytes", 1048576)
        detail = plan.get("route_reason_detail")
        if reason == "small_payload":
            why = f"{_format_bytes(amount)} <= {_format_bytes(limit)}"
        elif reason == "large_payload":
            why = f"{_format_bytes(amount)} > {_format_bytes(limit)}"
        elif reason == "direct_requested":
            why = detail or "caller requested direct"
        elif reason == "no_relay":
            why = "relay is not configured at both ends"
        else:
            why = f"{amount} bytes"
        lines.append(f"route: {route} ({reason}: {why})")
        for side, endpoint in plan["ends"].items():
            lines.append(f"{side}: {endpoint['site']} account={endpoint['account']} host={endpoint['host']}")
        lines.append(f"payload: {plan['bytes']} bytes, {plan['files']} files ({plan['shape']})")
        for side, work in plan["work"].items():
            if work is not None:
                lines.append(f"work {side}: {work['parent']}")
        lines.append(f"publication: {plan['publication_method'] or 'not probed'}")
    else:
        lines.append(f"outcome: {result.get('outcome')}")
        if result.get("route"):
            lines.append(f"verdict: {result.get('outcome')} via {result['route']} ({result.get('route_reason')})")
    return "\n".join(lines)


def _format_bytes(amount: int) -> str:
    value = float(amount)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{int(value)} {unit}" if unit == "B" else f"{value:.0f} {unit}"
        value /= 1024
