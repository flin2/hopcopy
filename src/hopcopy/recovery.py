# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Resume, inspect and clean up saved HopCopy attempts."""

from __future__ import annotations

import ast
import fnmatch
import json
import os
import socket
from contextlib import contextmanager
from typing import Any

from . import engine, progress, relayctl
from .common.config import load_config
from .common.output import ToolError, observed_at
from .common.sites import Site, load_site
from .endpoint.manifest import canonical_json
from .plan import abandoned_error
from .receipts import build_compact_receipt
from .records import (
    attempt_dir,
    attempt_lock,
    ensure_journal_outcome,
    is_attempt_id,
    load_record,
    save_record,
    write_attempt_file,
)
from .remote import open_endpoint_session
from .settings import CONFIG_KEYS, SITE_TABLES


def _attempt_or_error(attempt: str, config: Any, *, result_kind: str = "copy") -> dict[str, Any]:
    if not is_attempt_id(attempt) or not (attempt_dir(attempt, config.state_dir) / "record.json").is_file():
        raise ToolError("attempt_not_found", f"attempt {attempt!r} was not found", exit_class="usage")
    try:
        return load_record(attempt, config.state_dir)
    except ToolError as exc:
        if exc.code == "record_unsupported":
            path = attempt_dir(attempt, config.state_dir) / "record.json"
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, json.JSONDecodeError):
                raw = {}
            route = raw.get("route") if isinstance(raw.get("route"), dict) else {}
            source = raw.get("source") if isinstance(raw.get("source"), dict) else {}
            destination = raw.get("destination") if isinstance(raw.get("destination"), dict) else {}
            publication = raw.get("publication") if isinstance(raw.get("publication"), dict) else {}
            copy_result = {
                "attempt": attempt,
                "request_id": raw.get("request_id"),
                "outcome": raw.get("outcome"),
                "route": route.get("current"),
                "route_reason": route.get("reason"),
                "source": {"site": source.get("site"), "path": source.get("path")},
                "destination": {"site": destination.get("site"), "path": destination.get("path")},
                "phase": raw.get("phase"),
                "cleanup": raw.get("cleanup"),
                "receipt": publication.get("receipt"),
                "detached": False,
                "next": f"hopcopy resume {attempt}",
            }
            if result_kind == "cleanup":
                raw_owned = raw.get("owned") if isinstance(raw.get("owned"), list) else []
                exc.result = {
                    "attempt": attempt,
                    "cleanup": "pending",
                    "abandoned": False,
                    "owned": [
                        {key: item.get(key) for key in ("kind", "side", "location", "state")}
                        for item in raw_owned
                        if isinstance(item, dict)
                    ],
                }
            else:
                exc.result = copy_result
        raise


@contextmanager
def _locked_attempt(attempt: str, config: Any, record: dict[str, Any], *, cleanup_result: bool = False):
    try:
        with attempt_lock(attempt_dir(attempt, config.state_dir)):
            yield
    except ToolError as exc:
        if exc.result is None:
            exc.result = (
                _cleanup_result(record, pending=record["cleanup"] != "done") if cleanup_result else _result(record)
            )
        if cleanup_result and exc.result.get("next") is None:
            exc.result["next"] = f"hopcopy cleanup {attempt}"
        elif not cleanup_result and exc.result.get("next") is None:
            exc.result["next"] = f"hopcopy resume {attempt}"
        if exc.result.get("next"):
            exc.fix = exc.result["next"]
        raise


def _sites_and_sessions(record: dict[str, Any], config: Any) -> tuple[Site, Site, dict[str, Any]]:
    source_site = load_site(record["source"]["site"], SITE_TABLES, config=config)
    destination_site = load_site(record["destination"]["site"], SITE_TABLES, config=config)
    sessions_by_site = {}
    sessions = {}
    try:
        for side, site in (("source", source_site), ("destination", destination_site)):
            if site.key not in sessions_by_site:
                sessions_by_site[site.key] = open_endpoint_session(site, config)
            session = sessions_by_site[site.key]
            identity = record[side]["identity"]
            account = session.hello.get("user")
            host = session.hello.get("host")
            matches = isinstance(host, str) and any(
                fnmatch.fnmatchcase(host.lower(), pattern.lower()) for pattern in identity["hostnames"]
            )
            if account != identity["account"] or not matches:
                raise ToolError(
                    "identity_mismatch",
                    f"{side} site identity changed: expected account {identity['account']!r} and hostnames "
                    f"{identity['hostnames']!r}; saw account {account!r}, host {host!r}",
                    exit_class="refused",
                    fix=f"check the {side} site's [site] user and hostnames",
                )
            sessions[side] = session
    except BaseException:
        for session in sessions_by_site.values():
            session.close()
        raise
    return source_site, destination_site, sessions


def _close_sessions(sessions: dict[str, Any]) -> None:
    seen = set()
    for session in sessions.values():
        if id(session) not in seen:
            seen.add(id(session))
            session.close()


def _identity_from_error(error: ToolError) -> tuple[str | None, str | None]:
    marker = "; saw user "
    if marker not in error.message:
        return None, None
    values = error.message.rsplit(marker, 1)[1]
    account_text, separator, host_text = values.partition(", host ")
    if not separator:
        return None, None
    try:
        account = ast.literal_eval(account_text)
        host = ast.literal_eval(host_text)
    except (SyntaxError, ValueError):
        return None, None
    return (account if isinstance(account, str) else None, host if isinstance(host, str) else None)


def _work_item(record: dict[str, Any], side: str) -> dict[str, Any] | None:
    return next(
        (item for item in record["owned"] if item["kind"] == "work_dir" and item["side"] == side),
        None,
    )


def _ensure_relay_work(
    record: dict[str, Any], sessions: dict[str, Any], source_site: Site, destination_site: Site, config: Any
):
    if record["owned"]:
        return
    owned = []
    for side, site, role in (
        ("source", source_site, "sender"),
        ("destination", destination_site, "receiver"),
    ):
        placement = sessions[side].request(
            "work_place",
            {
                "role": role,
                "parents": site.tables.get("work", {}).get("parents", []),
                "synced_roots": site.tables.get("work", {}).get("synced_roots", []),
                "need_bytes": 0,
                "need_inodes": 0,
                **({"destination": record["destination"]["path"]} if role == "receiver" else {}),
            },
        )
        location = os.path.join(placement["parent"], f"{record['attempt']}.{role}")
        owned.append({"kind": "work_dir", "side": side, "location": location, "state": "recorded"})
        if side == "destination":
            owned.extend(
                [
                    {"kind": "stage", "side": "destination", "location": location + "/stage", "state": "recorded"},
                    {
                        "kind": "destination",
                        "side": "destination",
                        "location": record["destination"]["path"],
                        "state": "recorded",
                    },
                ]
            )
    record["owned"] = owned
    save_record(record, config.state_dir)


def _ensure_direct_work(record, sessions, destination_site, config):
    if record["owned"]:
        return
    placement = sessions["destination"].request(
        "work_place",
        {
            "role": "receiver",
            "parents": destination_site.tables.get("work", {}).get("parents", []),
            "synced_roots": destination_site.tables.get("work", {}).get("synced_roots", []),
            "destination": record["destination"]["path"],
            "need_bytes": 0,
            "need_inodes": 0,
        },
    )
    location = os.path.join(placement["parent"], record["attempt"] + ".receiver")
    record["owned"] = [
        {"kind": "work_dir", "side": "destination", "location": location, "state": "recorded"},
        {"kind": "stage", "side": "destination", "location": location + "/stage", "state": "recorded"},
        {
            "kind": "destination",
            "side": "destination",
            "location": record["destination"]["path"],
            "state": "recorded",
        },
    ]
    save_record(record, config.state_dir)


def _reconcile_work_dirs(record, sessions, config):
    for item in record["owned"]:
        if item["kind"] != "work_dir" or item["state"] != "recorded":
            continue
        side = item["side"]
        role = "sender" if side == "source" else "receiver"
        observed = sessions[side].request(
            "work_stat", {"path": item["location"], "attempt": record["attempt"], "role": role}
        )
        if observed["present"] and not observed["owned"]:
            raise ToolError(
                "busy",
                f"recorded {side} work directory exists without this attempt's ownership marker",
                exit_class="refused",
                fix=f"hopcopy inspect {record['attempt']}",
            )
        if observed["owned"]:
            item["state"] = "present"
            save_record(record, config.state_dir)


def _result(record: dict[str, Any]) -> dict[str, Any]:
    return engine._result(record)


def _save_reconciled_publication(record, sessions, source_site, destination_site, config, endpoint_receipt=None):
    receiver = _work_item(record, "destination")
    if receiver is None:
        raise ToolError(
            "publication_uncertain",
            "publication evidence has no recorded receiver work directory",
            exit_class="unknown",
        )
    published = sessions["destination"].request("read_published_manifest", {"work_dir": receiver["location"]})[
        "manifest"
    ]
    receipt = build_compact_receipt(
        record["attempt"],
        {"workstation": record["workstation"], "actor": record["actor"]},
        {
            "site": source_site.key,
            "path": record["source"]["path"],
            "account": sessions["source"].hello["user"],
            "host": sessions["source"].hello["host"],
        },
        {
            "site": destination_site.key,
            "path": record["destination"]["path"],
            "account": sessions["destination"].hello["user"],
            "host": sessions["destination"].hello["host"],
        },
        published,
        observed_at(),
        read_only=record["options"]["read_only"],
    )
    published_manifest = json.loads(canonical_json(published))
    write_attempt_file(
        record["attempt"],
        "receipt.json",
        (json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"),
        config.state_dir,
    )
    write_attempt_file(record["attempt"], "manifest.json", canonical_json(published_manifest), config.state_dir)
    record["publication"] = {
        "method": (endpoint_receipt or {}).get("method", record["publication"]["method"]),
        "state": "published",
        "destination": record["destination"]["path"],
        "receipt": receipt,
    }
    record["phase"] = "published"
    record["outcome"] = "published"
    record["status"] = "open"
    record["cleanup"] = "pending"
    for item in record["owned"]:
        if item["kind"] == "destination":
            item["state"] = "present"
    save_record(record, config.state_dir)
    progress.phase_saved(record["phase"])


def _reconcile(record, sessions, source_site, destination_site, config, *, abandon=False, read_only=False):
    receiver = _work_item(record, "destination")
    if receiver is None or receiver["state"] == "removed":
        return {"state": "published" if record["publication"]["state"] == "published" else "not_published"}
    role = "receiver"
    observed = sessions["destination"].request(
        "work_stat", {"path": receiver["location"], "attempt": record["attempt"], "role": role}
    )
    if not observed["present"]:
        return {"state": "published" if record["publication"]["state"] == "published" else "not_published"}
    if not observed["owned"]:
        return {"state": "uncertain", "detail": "the recorded receiver work directory is not owned by this attempt"}
    if read_only:
        status = sessions["destination"].request(
            "reconcile",
            {
                "work_dir": receiver["location"],
                "destination": record["destination"]["path"],
                "abandon": False,
                "read_only": True,
            },
        )
    else:
        status = sessions["destination"].request(
            "reconcile",
            {"work_dir": receiver["location"], "destination": record["destination"]["path"], "abandon": abandon},
        )
    if status["state"] == "published" and not read_only:
        _save_reconciled_publication(record, sessions, source_site, destination_site, config, status.get("receipt"))
    return status


def _finish_published_cleanup(record, sessions, source_site, destination_site, config):
    try:
        _cleanup_owned(record, sessions, source_site, destination_site, config)
    except ToolError as exc:
        record["cleanup"] = "pending"
        record["errors"].append(
            {"at": observed_at(), "phase": "published", "code": "cleanup_pending", "message": exc.message}
        )
        save_record(record, config.state_dir)
        result = _result(record)
        result["next"] = f"hopcopy cleanup {record['attempt']}"
        raise ToolError(
            "cleanup_pending",
            exc.message,
            exit_class="incomplete",
            fix=result["next"],
            result=result,
        ) from exc
    record["phase"] = "cleaned"
    record["status"] = "closed"
    record["outcome"] = "published"
    record["cleanup"] = "done"
    for item in record["owned"]:
        if item["kind"] in ("work_dir", "stage"):
            item["state"] = "removed"
    save_record(record, config.state_dir)
    progress.phase_saved(record["phase"])
    ensure_journal_outcome(record, config.state_dir)
    return _result(record)


@contextmanager
def _resume_attempt(attempt: str):
    """Lock and check the attempt before starting any endpoint work."""
    config = load_config(CONFIG_KEYS, site_tables=SITE_TABLES)
    initial = _attempt_or_error(attempt, config)
    if initial["workstation"] != socket.gethostname():
        result = _result(initial)
        result["next"] = f"hopcopy resume {attempt}"
        raise ToolError(
            "not_owner",
            f"attempt {attempt} belongs to workstation {initial['workstation']!r}",
            exit_class="refused",
            fix=f"run hopcopy resume {attempt} on {initial['workstation']}",
            result=result,
        )
    with _locked_attempt(attempt, config, initial):
        record = load_record(attempt, config.state_dir)
        if record["workstation"] != socket.gethostname():
            raise ToolError(
                "not_owner",
                f"attempt {attempt} belongs to workstation {record['workstation']!r}",
                exit_class="refused",
                result=_result(record),
            )
        if record["status"] == "abandoned":
            raise abandoned_error(record)
        complete = False
        if record["status"] == "closed":
            ensure_journal_outcome(record, config.state_dir)
            complete = record["outcome"] == "already_present" or (
                record["publication"]["state"] == "published" and record["cleanup"] == "done"
            )
        yield config, record, complete


def resume(attempt: str, *, direct: bool = False) -> dict[str, Any]:
    with _resume_attempt(attempt) as (config, record, complete):
        if complete:
            return _result(record)
        try:
            source_site, destination_site, sessions = _sites_and_sessions(record, config)
        except ToolError as exc:
            if exc.result is None:
                exc.result = _result(record)
            if exc.result.get("next") is None:
                exc.result["next"] = f"hopcopy resume {attempt}"
            exc.fix = exc.result["next"]
            raise
        try:
            progress.begin(attempt, config.state_dir, record["phase"])
            if (
                record["phase"] in ("verified", "published", "cleaned")
                and record["publication"]["state"] != "published"
            ):
                status = _reconcile(record, sessions, source_site, destination_site, config)
                if status["state"] == "conflict":
                    raise ToolError(
                        "destination_exists", status["detail"], exit_class="refused", result=_result(record)
                    )
                if status["state"] == "uncertain":
                    raise ToolError(
                        "publication_uncertain",
                        status["detail"],
                        exit_class="unknown",
                        fix=f"hopcopy inspect {attempt}",
                        result=_result(record),
                    )
            if record["status"] == "closed":
                record["status"] = "open"
                record["outcome"] = None
                save_record(record, config.state_dir)
            if record["phase"] == "published" and record["publication"]["state"] == "published":
                return _finish_published_cleanup(record, sessions, source_site, destination_site, config)
            if direct:
                result = engine.resume_direct(record, sessions, source_site, destination_site, config)
            else:
                if record["route"]["current"] == "relay" and not record["owned"]:
                    engine._credential_steps(record, sessions, source_site, destination_site, config)
                    _ensure_relay_work(record, sessions, source_site, destination_site, config)
                elif record["route"]["current"] == "direct" and not record["owned"]:
                    _ensure_direct_work(record, sessions, destination_site, config)
                _reconcile_work_dirs(record, sessions, config)
                if record["route"]["current"] == "relay":
                    sender = _work_item(record, "source")
                    for item in record["owned"]:
                        if item["kind"] != "relay_object" or item["state"] != "recorded" or sender is None:
                            continue
                        name = item["location"].rsplit("/", 1)[-1]
                        observed = sessions["source"].request(
                            "relay_stat",
                            {
                                "relay": engine._relay_facts(source_site),
                                "work_dir": sender["location"],
                                "prefix": attempt,
                                "name": name,
                            },
                        )
                        if observed["present"]:
                            item["state"] = "present"
                            save_record(record, config.state_dir)
                result = engine.advance(record, sessions, source_site, destination_site, config)
            return result
        except ToolError as exc:
            engine._record_attempt_error(record, exc, config.state_dir)
            if exc.result is None:
                exc.result = _result(record)
                exc.result["next"] = relayctl.resume_command(record)
            if exc.code == "publication_uncertain":
                exc.fix = f"hopcopy inspect {attempt}"
                exc.result["next"] = exc.fix
            elif exc.code in ("destination_exists", "route_not_allowed", "busy"):
                exc.result["next"] = f"hopcopy resume {attempt}"
            elif exc.code == "cleanup_pending":
                exc.result["next"] = f"hopcopy cleanup {attempt}"
            elif exc.result.get("next") is None:
                exc.result["next"] = f"hopcopy resume {attempt}"
            exc.fix = exc.result["next"]
            raise
        finally:
            _close_sessions(sessions)
            progress.finish()


def _cleanup_result(record, *, abandoned=False, pending=False):
    attempt = record["attempt"]
    if record["publication"]["state"] == "uncertain":
        next_command = f"hopcopy inspect {attempt}"
    elif record["publication"]["state"] == "published" and pending:
        next_command = f"hopcopy cleanup {attempt}"
    elif record["status"] == "open" or (pending and record["publication"]["state"] != "published"):
        next_command = f"hopcopy resume {attempt}"
    else:
        next_command = None
    return {
        "attempt": attempt,
        "cleanup": "pending" if pending else "done",
        "abandoned": abandoned,
        "owned": [{key: item[key] for key in ("kind", "side", "location", "state")} for item in record["owned"]],
        "next": next_command,
    }


def _cleanup_owned(record, sessions, source_site, destination_site, config):
    engine._cleanup_relay_objects(record, sessions, source_site, config)
    for item in record["owned"]:
        if item["kind"] != "work_dir" or item["state"] == "removed":
            continue
        engine._remove_owned_work_dir(record, sessions, item)
        save_record(record, config.state_dir)
    for item in record["owned"]:
        if item["kind"] in ("work_dir", "stage"):
            item["state"] = "removed"


def cleanup(attempt: str, *, abandon: bool = False, reason: str | None = None) -> dict[str, Any]:
    config = load_config(CONFIG_KEYS, site_tables=SITE_TABLES)
    initial = _attempt_or_error(attempt, config, result_kind="cleanup")
    if abandon and (not isinstance(reason, str) or not reason.strip()):
        raise ToolError("usage", "cleanup --abandon requires --reason TEXT", exit_class="usage")
    if initial["workstation"] != socket.gethostname():
        result = _cleanup_result(initial, pending=initial["cleanup"] != "done")
        result["next"] = f"hopcopy cleanup {attempt}"
        raise ToolError(
            "not_owner",
            f"attempt {attempt} belongs to workstation {initial['workstation']!r}",
            exit_class="refused",
            fix=f"run hopcopy cleanup {attempt} on {initial['workstation']}",
            result=result,
        )
    with _locked_attempt(attempt, config, initial, cleanup_result=True):
        record = load_record(attempt, config.state_dir)
        if record["workstation"] != socket.gethostname():
            raise ToolError(
                "not_owner",
                f"attempt {attempt} belongs to workstation {record['workstation']!r}",
                exit_class="refused",
                result=_cleanup_result(record, pending=record["cleanup"] != "done"),
            )
        if abandon and record["status"] == "abandoned":
            ensure_journal_outcome(record, config.state_dir)
            return _cleanup_result(record, abandoned=True)
        if not abandon and record["status"] == "closed" and record["cleanup"] == "done":
            ensure_journal_outcome(record, config.state_dir)
            return _cleanup_result(record)
        try:
            source_site, destination_site, sessions = _sites_and_sessions(record, config)
        except ToolError as exc:
            if exc.result is None:
                exc.result = _cleanup_result(record, pending=record["cleanup"] != "done")
            if exc.result.get("next") is None:
                exc.result["next"] = f"hopcopy cleanup {attempt}"
            exc.fix = exc.result["next"]
            raise
        try:
            if not abandon and record["publication"]["state"] != "published":
                if record["status"] != "closed" or record["phase"] not in ("published", "cleaned"):
                    fix = f"hopcopy resume {attempt} or hopcopy cleanup {attempt} --abandon --reason TEXT"
                    raise ToolError(
                        "attempt_open",
                        f"attempt {attempt} is open and unpublished",
                        exit_class="incomplete",
                        fix=fix,
                        result=_cleanup_result(record, pending=True),
                    )
            if abandon:
                status = _reconcile(record, sessions, source_site, destination_site, config, abandon=True)
                if status["state"] == "published":
                    raise ToolError(
                        "already_published",
                        "publication was confirmed while reconciling the attempt",
                        exit_class="refused",
                        fix=f"hopcopy cleanup {attempt}",
                        result=_cleanup_result(record, pending=True),
                    )
                if status["state"] in ("uncertain", "conflict"):
                    raise ToolError(
                        "publication_uncertain",
                        status.get("detail", "publication could not be ruled out"),
                        exit_class="unknown",
                        fix=f"hopcopy inspect {attempt}",
                        result=_cleanup_result(record, pending=True),
                    )
            try:
                _cleanup_owned(record, sessions, source_site, destination_site, config)
            except ToolError as exc:
                if abandon and exc.code == "busy":
                    raise
                record["cleanup"] = "pending"
                save_record(record, config.state_dir)
                result = _cleanup_result(record, pending=True)
                next_command = f"hopcopy cleanup {attempt}"
                raise ToolError(
                    "cleanup_pending",
                    exc.message,
                    exit_class="incomplete",
                    fix=next_command,
                    result=result,
                ) from exc
            if abandon:
                record["status"] = "abandoned"
                record["errors"].append(
                    {"at": observed_at(), "phase": record["phase"], "code": "abandoned", "message": reason.strip()}
                )
            else:
                record["phase"] = "cleaned"
                record["status"] = "closed"
            record["cleanup"] = "done"
            save_record(record, config.state_dir)
            if not abandon:
                progress.begin(attempt, config.state_dir, record["phase"], json_output=False)
                progress.phase_saved(record["phase"])
                progress.finish()
            ensure_journal_outcome(record, config.state_dir)
            return _cleanup_result(record, abandoned=abandon)
        except ToolError as exc:
            if exc.result is None:
                exc.result = _cleanup_result(record, pending=record["cleanup"] != "done")
            if exc.result.get("next") is None:
                exc.result["next"] = f"hopcopy cleanup {attempt}"
            exc.fix = exc.result["next"]
            raise
        finally:
            _close_sessions(sessions)


def inspect(attempt: str) -> dict[str, Any]:
    config = load_config(CONFIG_KEYS, site_tables=SITE_TABLES)
    record = _attempt_or_error(attempt, config)
    try:
        source_site = load_site(record["source"]["site"], SITE_TABLES, config=config)
        destination_site = load_site(record["destination"]["site"], SITE_TABLES, config=config)
    except ToolError:
        raise
    sites = {"source": source_site, "destination": destination_site}
    sessions: dict[str, Any] = {}
    endpoints = {}
    try:
        for side, site in sites.items():
            try:
                if site.key not in sessions:
                    sessions[site.key] = open_endpoint_session(site, config)
                session = sessions[site.key]
                endpoints[side] = {
                    "site": site.key,
                    "reachable": True,
                    "account": session.hello.get("user"),
                    "host": session.hello.get("host"),
                    "work": [],
                }
                for item in record["owned"]:
                    if item["kind"] != "work_dir" or item["side"] != side:
                        continue
                    role = "sender" if side == "source" else "receiver"
                    observed = session.request(
                        "work_stat", {"path": item["location"], "attempt": attempt, "role": role}
                    )
                    endpoints[side]["work"].append({"path": item["location"], **observed})
            except ToolError as exc:
                identity_mismatch = exc.code == "identity_mismatch"
                account, host = _identity_from_error(exc) if identity_mismatch else (None, None)
                endpoints[side] = {
                    "site": site.key,
                    "reachable": identity_mismatch is True,
                    "account": account,
                    "host": host,
                    "work": [
                        {"path": item["location"], "present": None, "owned": None}
                        for item in record["owned"]
                        if item["kind"] == "work_dir" and item["side"] == side
                    ],
                }
        publication = {"state": record["publication"]["state"], "destination": record["destination"]["path"]}
        destination_work = _work_item(record, "destination")
        destination_session = sessions.get(destination_site.key)
        if endpoints["destination"]["reachable"] and destination_session is not None and destination_work is not None:
            probe = _reconcile(
                record,
                {"source": sessions.get(source_site.key), "destination": destination_session},
                source_site,
                destination_site,
                config,
                read_only=True,
            )
            publication["state"] = probe["state"]
        relay_objects = []
        source_session = sessions.get(source_site.key)
        source_work = _work_item(record, "source")
        for item in record["owned"]:
            if item["kind"] != "relay_object":
                continue
            observed_present = None
            relay_facts = source_site.tables.get("relay")
            if source_session is not None and relay_facts is not None and source_work is not None:
                name = item["location"].rsplit("/", 1)[-1]
                try:
                    observed_present = source_session.request(
                        "relay_stat",
                        {
                            "relay": engine._relay_facts(source_site),
                            "work_dir": source_work["location"],
                            "prefix": attempt,
                            "name": name,
                        },
                    )["present"]
                except ToolError:
                    observed_present = None
            relay_objects.append({"object": item["location"], "present": observed_present})
        if publication["state"] == "uncertain":
            next_command = f"hopcopy inspect {attempt}"
        elif publication["state"] == "published" and (record["phase"] == "published" or record["cleanup"] == "pending"):
            next_command = f"hopcopy cleanup {attempt}"
        elif publication["state"] == "published":
            next_command = f"hopcopy resume {attempt}"
        elif record["status"] in ("open",) or (record["status"] == "closed" and record["outcome"] is None):
            next_command = f"hopcopy resume {attempt}"
        else:
            next_command = None
        return {
            "attempt": attempt,
            "observed_at": observed_at(),
            "phase": record["phase"],
            "ends": endpoints,
            "publication": publication,
            "relay_objects": relay_objects,
            "next": next_command,
        }
    finally:
        _close_sessions(sessions)


def render_result(result: dict[str, Any]) -> str:
    if "ends" in result:
        lines = [f"attempt: {result['attempt']} ({result['phase']})", f"publication: {result['publication']['state']}"]
        for side in ("source", "destination"):
            endpoint = result["ends"][side]
            lines.append(f"{side}: {endpoint['site']} ({'reachable' if endpoint['reachable'] else 'unreachable'})")
        lines.append(f"next: {result['next'] or 'none'}")
        return "\n".join(lines)
    if "cleanup" in result and "abandoned" in result:
        lines = [f"attempt: {result['attempt']}", f"cleanup: {result['cleanup']}"]
        if result["abandoned"]:
            lines.append("abandoned: yes")
        lines.append(f"next: {'none' if result['cleanup'] == 'done' else 'hopcopy cleanup ' + result['attempt']}")
        return "\n".join(lines)
    return (
        f"attempt: {result['attempt']}\noutcome: {result['outcome'] or 'open'}\n"
        f"phase: {result['phase']}\nnext: {result['next'] or 'none'}"
    )
