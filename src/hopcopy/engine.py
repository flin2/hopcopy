# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Attempt phase machine for direct copies."""

from __future__ import annotations

import base64
import json
import os
import secrets
import socket
import threading
from contextlib import ExitStack, nullcontext, suppress
from typing import Any

from . import progress, relayctl
from .common import checkpoints
from .common.actor import current_actor
from .common.output import ToolError, observed_at
from .common.sites import read_toml
from .endpoint.manifest import canonical_json
from .plan import CopyPlan, _record_result, replay_request
from .receipts import build_compact_receipt
from .records import (
    append_log,
    attempt_dir,
    attempt_lock,
    build_record,
    ensure_journal_outcome,
    finish_request_attempt,
    require_new_record,
    reserved_attempt_lock,
    save_record,
    write_attempt_file,
)


def _endpoint(site, session, path):
    return {
        "site": site.key,
        "path": path,
        "identity": {
            "account": session.hello["user"],
            "hostnames": list(site.site["hostnames"]),
            "host_seen": session.hello["host"],
        },
    }


def _receipt_endpoint(site, session, path):
    return {"site": site.key, "path": path, "account": session.hello["user"], "host": session.hello["host"]}


def _result(record):
    return _record_result(record)


def _initial_record(plan: CopyPlan, attempt: str) -> dict[str, Any]:
    """Build the record that run_copy saves before doing transfer work."""
    args = plan.args
    source_facts = plan.source_facts
    destination_facts = plan.destination_facts
    source_session = plan.sessions[plan.source_site.key]
    destination_session = plan.sessions[plan.destination_site.key]
    return build_record(
        attempt=attempt,
        source=_endpoint(plan.source_site, source_session, source_facts["path"]),
        destination=_endpoint(plan.destination_site, destination_session, destination_facts["path"]),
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
        route={"current": plan.result["route"], "reason": plan.result["route_reason"], "history": []},
        publication={
            "method": plan.result["plan"]["publication_method"],
            "state": "pending",
            "destination": destination_facts["path"],
            "receipt": None,
        },
        actor=current_actor(flag=args.actor),
        request_id=args.request_id,
        project=args.project,
        run=args.run,
        selection=args.selection,
        sizes={"bytes": source_facts["bytes"], "files": source_facts["files"]},
        owned=[],
    )


def _save_initial_record(record: dict[str, Any], plan: CopyPlan) -> None:
    """Persist the initial attempt state before the first transfer operation."""
    state_dir = plan.config.state_dir
    attempt = record["attempt"]
    save_record(record, state_dir)
    progress.begin(attempt, state_dir)
    progress.phase_saved(record["phase"])
    append_log(attempt, "attempt_created", state_dir, phase="created")


def _save_phase(record, state_dir):
    save_record(record, state_dir)
    progress.phase_saved(record)


def _channel_copy(sender_session, receiver_session, sender_args, receiver_args):
    sender_channel = sender_session.open_channel()
    receiver_channel = receiver_session.open_channel()
    sender_args = {**sender_args, "token": sender_channel.token}
    receiver_args = {**receiver_args, "token": receiver_channel.token}
    results = {}
    failures = {}

    def request(label, session, op, args):
        try:
            callback = progress.callback("transfer") if label == "receiver" else None
            results[label] = session.request(op, args, progress=callback)
        except BaseException as exc:
            failures[label] = exc

    receiver_thread = threading.Thread(
        target=request, args=("receiver", receiver_session, "receive_stream", receiver_args), daemon=True
    )
    sender_thread = threading.Thread(
        target=request, args=("sender", sender_session, "send_stream", sender_args), daemon=True
    )
    receiver_thread.start()
    sender_thread.start()
    pump_error = None
    try:
        while True:
            block = sender_channel.read(1024 * 1024)
            if not block:
                break
            receiver_channel.write(block)
        receiver_channel.close_write()
    except BaseException as exc:
        with suppress(OSError):
            sender_channel.close()
        with suppress(OSError):
            receiver_channel.close()
        if not isinstance(exc, OSError):
            raise
        pump_error = exc
    finally:
        sender_thread.join()
        receiver_thread.join()
        sender_channel.close()
        receiver_channel.close()
    sender_error = failures.get("sender")
    receiver_error = failures.get("receiver")
    if getattr(sender_error, "code", None) == "source_changed":
        raise sender_error
    if getattr(receiver_error, "code", None) in ("no_space", "busy", "bad_request"):
        raise receiver_error
    if sender_error is not None:
        raise sender_error
    if receiver_error is not None:
        raise receiver_error
    if pump_error is not None:
        raise pump_error
    return results["sender"], results["receiver"]


def _publish_destination(record, session, work_dir, config):
    try:
        return session.request(
            "publish",
            {
                "work_dir": work_dir,
                "attempt": record["attempt"],
                "destination": record["destination"]["path"],
                "shape": record["shape"],
                "read_only": record["options"]["read_only"],
                "force_method": record["publication"]["method"],
            },
        )
    except ToolError as exc:
        if exc.code == "destination_not_writable":
            record["publication"]["state"] = "not_published"
            save_record(record, config.state_dir)
        raise


def _remove_owned_work_dir(record, sessions, item):
    side = item["side"]
    role = "sender" if side == "source" else "receiver"
    removed = sessions[side].request(
        "work_remove", {"path": item["location"], "attempt": record["attempt"], "role": role}
    )
    if removed.get("outcome") not in ("removed", "already_gone"):
        raise ToolError(
            "cleanup_pending",
            f"work directory {item['location']} was kept: {removed.get('reason', 'ownership could not be proved')}",
            exit_class="incomplete",
        )
    item["state"] = "removed"


def advance(
    record: dict[str, Any],
    sessions: dict[str, Any],
    source_site: Any,
    destination_site: Any,
    config: Any,
) -> dict[str, Any]:
    """Continue one attempt from its saved phase on the selected route."""
    if record["route"]["current"] == "relay":
        return _advance_relay(record, sessions, source_site, destination_site, config)
    if record["route"]["current"] != "direct":
        raise ToolError("internal", "the engine received an unknown route", exit_class="internal")
    return _advance_direct(record, sessions, source_site, destination_site, config)


def _advance_direct(record, sessions, source_site, destination_site, config):
    attempt = record["attempt"]
    source_session = sessions["source"]
    destination_session = sessions["destination"]
    source_path = record["source"]["path"]
    destination_path = record["destination"]["path"]
    work_dir_item = next(
        item for item in record["owned"] if item["kind"] == "work_dir" and item["side"] == "destination"
    )
    work_dir = work_dir_item["location"]
    sender_result = None
    receiver_result = None
    verified_at = None

    if record["phase"] in ("created", "transferred"):
        if record["phase"] == "created" and work_dir_item["state"] == "recorded":
            created = destination_session.request(
                "work_create",
                {"parent": os.path.dirname(work_dir), "attempt": attempt, "role": "receiver"},
            )
            work_dir = created["path"]
            checkpoints.checkpoint("ctl.work_created")
            work_dir_item["location"] = work_dir
            work_dir_item["state"] = "present"
            save_record(record, config.state_dir)
        else:
            work_dir = work_dir_item["location"]
        sender_result, receiver_result = _channel_copy(
            source_session,
            destination_session,
            {"path": source_path, "shape": record["shape"], "selection": record["selection"]},
            {
                "work_dir": work_dir,
                "attempt": attempt,
                "shape": record["shape"],
                "bytes_total": record["sizes"]["bytes"],
            },
        )
        checkpoints.checkpoint("ctl.transfer_done")
        record["phase"] = "transferred"
        record["sizes"] = {"bytes": sender_result["bytes"], "files": sender_result["files"]}
        record["hashes"] = {
            "manifest_sha256": sender_result["manifest_sha256"],
            "archive_sha256": sender_result["archive_sha256"],
        }
        for item in record["owned"]:
            if item["kind"] == "stage":
                item["state"] = "present"
        _save_phase(record, config.state_dir)
        checkpoints.checkpoint("ctl.transferred_saved")

    if record["phase"] == "transferred":
        matches = all(
            sender_result[key] == receiver_result[key]
            for key in ("manifest_sha256", "archive_sha256", "bytes", "files")
        )
        if not matches:
            if record["shape"] == "file":
                current = source_session.request("build_manifest", {"source": source_path, "selection": None})
                if current["manifest_sha256"] != sender_result["manifest_sha256"]:
                    raise ToolError("source_changed", "source changed after it was sent", exit_class="failed")
            raise ToolError(
                "verification_mismatch", "sender and receiver stream checks do not match", exit_class="failed"
            )
        checkpoints.checkpoint("ctl.verified_done")
        verified_at = observed_at()
        record["phase"] = "verified"
        record["sizes"] = {"bytes": sender_result["bytes"], "files": sender_result["files"]}
        record["hashes"] = {
            "manifest_sha256": sender_result["manifest_sha256"],
            "archive_sha256": sender_result["archive_sha256"],
        }
        _save_phase(record, config.state_dir)
        checkpoints.checkpoint("ctl.verified_saved")

    if record["phase"] == "verified":
        publication = _publish_destination(record, destination_session, work_dir, config)
        checkpoints.checkpoint("ctl.published_done")
        published = destination_session.request("read_published_manifest", {"work_dir": work_dir})["manifest"]
        if verified_at is None:
            verified_at = observed_at()
        receipt = build_compact_receipt(
            attempt,
            {"workstation": socket.gethostname(), "actor": record["actor"]},
            _receipt_endpoint(source_site, source_session, source_path),
            _receipt_endpoint(destination_site, destination_session, destination_path),
            published,
            verified_at,
            read_only=record["options"]["read_only"],
        )
        published_manifest = json.loads(canonical_json(published))
        write_attempt_file(
            attempt,
            "receipt.json",
            (json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"),
            config.state_dir,
        )
        write_attempt_file(attempt, "manifest.json", canonical_json(published_manifest), config.state_dir)
        record["phase"] = "published"
        record["outcome"] = "published"
        record["publication"] = {
            "method": publication["method"],
            "state": "published",
            "destination": destination_path,
            "receipt": receipt,
        }
        for item in record["owned"]:
            if item["kind"] == "destination":
                item["state"] = "present"
        _save_phase(record, config.state_dir)
        checkpoints.checkpoint("ctl.published_saved")

    if record["phase"] == "published":
        try:
            _cleanup_relay_objects(record, sessions, source_site, config)
            for item in record["owned"]:
                if item["kind"] == "work_dir" and item["state"] != "removed":
                    _remove_owned_work_dir(record, sessions, item)
        except ToolError as exc:
            record["cleanup"] = "pending"
            result = _result(record)
            result["next"] = f"hopcopy cleanup {attempt}"
            record["errors"].append(
                {"at": observed_at(), "phase": "published", "code": "cleanup_pending", "message": exc.message}
            )
            save_record(record, config.state_dir)
            raise ToolError(
                "cleanup_pending", exc.message, exit_class="incomplete", fix=result["next"], result=result
            ) from exc
        checkpoints.checkpoint("ctl.cleaned_done")
        record["phase"] = "cleaned"
        record["status"] = "closed"
        record["outcome"] = "published"
        record["cleanup"] = "done"
        for item in record["owned"]:
            if item["kind"] in ("work_dir", "stage"):
                item["state"] = "removed"
        _save_phase(record, config.state_dir)
        checkpoints.checkpoint("ctl.cleaned_saved")
        ensure_journal_outcome(record, config.state_dir)
    result = _result(record)
    return result


def _relay_location(site, attempt, name):
    root = site.tables["relay"]["root"].rstrip("/")
    return f"{root}/{attempt}/{name}"


def _relay_facts(site):
    root, _sources = read_toml(site.path)
    return root["relay"]


def _owned(record, kind, side=None, name=None):
    for item in record["owned"]:
        if item["kind"] != kind or (side is not None and item["side"] != side):
            continue
        if name is not None and item["location"].rsplit("/", 1)[-1] != name:
            continue
        return item
    return None


def _relay_call(session, op, site, work_dir, *, progress_callback=None, **values):
    try:
        return session.request(
            op, {"relay": _relay_facts(site), "work_dir": work_dir, **values}, progress=progress_callback
        )
    except ToolError as exc:
        detail = exc.detail if isinstance(getattr(exc, "detail", None), dict) else {}
        exc.detail = {**detail, "side": site.key}
        raise


def _cleanup_relay_objects(record, sessions, source_site, config):
    objects = [item for item in record["owned"] if item["kind"] == "relay_object" and item["state"] != "removed"]
    if not objects:
        return
    sender_dir = _owned(record, "work_dir", "source")
    if sender_dir is None or sender_dir["state"] == "removed":
        raise ToolError(
            "relay_unavailable", "sender work directory is unavailable for relay cleanup", exit_class="incomplete"
        )
    for item in objects:
        name = item["location"].rsplit("/", 1)[-1]
        _relay_call(
            sessions["source"],
            "relay_delete",
            source_site,
            sender_dir["location"],
            prefix=record["attempt"],
            name=name,
        )
        item["state"] = "removed"
        save_record(record, config.state_dir)
    _relay_call(
        sessions["source"],
        "relay_prune",
        source_site,
        sender_dir["location"],
        prefix=record["attempt"],
    )
    checkpoints.checkpoint("ctl.relay_deleted")
    save_record(record, config.state_dir)


def _relay_pair_threshold():
    test = checkpoints.test_items()
    if isinstance(test, dict) and "nonce_min_bytes" in test:
        value = test["nonce_min_bytes"]
        try:
            threshold = int(value)
        except (TypeError, ValueError) as exc:
            raise ToolError(
                "bad_request", "test switch nonce_min_bytes must be a nonnegative integer", exit_class="internal"
            ) from exc
        if threshold < 0:
            raise ToolError(
                "bad_request", "test switch nonce_min_bytes must be a nonnegative integer", exit_class="internal"
            )
        return threshold
    return 1024**3


def _credential_steps(record, sessions, source_site, destination_site, config):
    failures = []
    for label, session, site in (
        ("source", sessions["source"], source_site),
        ("destination", sessions["destination"], destination_site),
    ):
        started = observed_at()
        try:
            result = session.request("relay_check", {"relay": _relay_facts(site)})
        except ToolError as exc:
            result = {"ok": False, "code": exc.code, "message": exc.message, "observed_at": observed_at()}
            failures.append((label, site.key, exc))
        else:
            result["observed_at"] = observed_at()
        append_log(
            record["attempt"], "relay_credential_check", config.state_dir, side=label, started_at=started, **result
        )
    if failures:
        label, site_key, failure = failures[0]
        code = failure.code
        record["status"] = "closed"
        record["outcome"] = None
        record["errors"].append(
            {"at": observed_at(), "phase": record["phase"], "code": code, "message": failure.message, "side": site_key}
        )
        save_record(record, config.state_dir)
        append_log(record["attempt"], "attempt_closed", config.state_dir, phase=record["phase"], code=code, side=label)
    else:
        save_record(record, config.state_dir)
    checkpoints.checkpoint("ctl.credentials_saved")
    if failures:
        label, site_key, failure = failures[0]
        code = failure.code
        result = _result(record)
        result["next"] = relayctl.resume_command(record)
        raise ToolError(
            code, failure.message, exit_class=failure.exit_class, fix=result["next"], result=result
        ) from failure


def _relay_visibility(record, sessions, source_site, destination_site, config, source_dir, receiver_dir):
    attempt = record["attempt"]
    if (
        relayctl.pair_proven(source_site, destination_site, config.state_dir, attempt=attempt)
        and record["sizes"]["bytes"] < _relay_pair_threshold()
    ):
        return
    nonce = _owned(record, "relay_object", name="nonce")
    if nonce is None:
        nonce = {
            "kind": "relay_object",
            "side": "relay",
            "location": _relay_location(source_site, attempt, "nonce"),
            "state": "recorded",
        }
        record["owned"].append(nonce)
        save_record(record, config.state_dir)
        checkpoints.checkpoint("ctl.check_recorded")
    expected = base64.b64encode(secrets.token_bytes(32)).decode("ascii")
    source_nonce = {"work_dir": source_dir}
    receiver_nonce = {"work_dir": receiver_dir}
    sender = sessions["source"]
    receiver = sessions["destination"]
    try:
        sender.request("relay_nonce_write", {**source_nonce, "nonce": expected})
        _relay_call(
            sender,
            "relay_upload",
            source_site,
            source_dir,
            prefix=attempt,
            name="nonce",
            local=os.path.join(source_dir, "nonce"),
        )
        nonce["state"] = "present"
        save_record(record, config.state_dir)
        sender.request("relay_nonce_remove", source_nonce)
        _relay_call(
            receiver,
            "relay_download",
            destination_site,
            receiver_dir,
            prefix=attempt,
            name="nonce",
            local=os.path.join(receiver_dir, "nonce"),
        )
        comparison = receiver.request("relay_nonce_compare", {**receiver_nonce, "nonce": expected})
        receiver.request("relay_nonce_remove", receiver_nonce)
        if not comparison["matches"]:
            raise ToolError(
                "relay_unavailable", "the receiver read different bytes from the relay nonce", exit_class="unreachable"
            )
        _relay_call(sessions["source"], "relay_delete", source_site, source_dir, prefix=attempt, name="nonce")
        nonce["state"] = "removed"
        checkpoints.checkpoint("ctl.check_done")
        save_record(record, config.state_dir)
        relayctl.record_pair(source_site, destination_site, config.state_dir, attempt)
    except ToolError as exc:
        if exc.code == "relay_unavailable":
            raise
        raise ToolError(
            "relay_unavailable", f"relay visibility check failed: {exc.message}", exit_class="unreachable"
        ) from exc


def _advance_relay(record, sessions, source_site, destination_site, config):
    attempt = record["attempt"]
    source_path = record["source"]["path"]
    destination_path = record["destination"]["path"]
    source_work = _owned(record, "work_dir", "source")
    destination_work = _owned(record, "work_dir", "destination")
    if source_work is None or destination_work is None:
        raise ToolError("internal", "relay attempt has no recorded work directories", exit_class="internal")
    for item, side, role in ((source_work, "source", "sender"), (destination_work, "destination", "receiver")):
        if item["state"] == "recorded":
            created = sessions[side].request(
                "work_create", {"parent": os.path.dirname(item["location"]), "attempt": attempt, "role": role}
            )
            item["location"] = created["path"]
            item["state"] = "present"
            save_record(record, config.state_dir)
    checkpoints.checkpoint("ctl.work_created")
    source_dir, receiver_dir = source_work["location"], destination_work["location"]

    if record["phase"] == "created":
        packed = sessions["source"].request(
            "pack_payload",
            {
                "path": source_path,
                "shape": record["shape"],
                "selection": record["selection"],
                "work_dir": source_dir,
                "bytes_total": record["sizes"]["bytes"],
            },
            progress=progress.callback("pack", record["phase"]),
        )
        checkpoints.checkpoint("ctl.packed_done")
        record["phase"] = "packed"
        record["sizes"] = {"bytes": packed["bytes"], "files": packed["files"]}
        record["hashes"] = {"manifest_sha256": packed["manifest_sha256"], "archive_sha256": packed["archive_sha256"]}
        _save_phase(record, config.state_dir)
        checkpoints.checkpoint("ctl.packed_saved")
    packed = sessions["source"].request("read_payload_manifest", {"work_dir": source_dir})

    if record["phase"] == "packed":
        _relay_visibility(record, sessions, source_site, destination_site, config, source_dir, receiver_dir)
        payload_object = _owned(record, "relay_object", name="payload")
        if payload_object is None:
            payload_object = {
                "kind": "relay_object",
                "side": "relay",
                "location": _relay_location(source_site, attempt, "payload"),
                "state": "recorded",
            }
            record["owned"].append(payload_object)
            save_record(record, config.state_dir)
        if payload_object["state"] != "present":
            checkpoints.checkpoint("ctl.upload_recorded")
            _relay_call(
                sessions["source"],
                "relay_upload",
                source_site,
                source_dir,
                prefix=attempt,
                name="payload",
                local=os.path.join(source_dir, "payload"),
                progress_callback=progress.callback("upload", record["phase"]),
            )
            checkpoints.checkpoint("ctl.upload_done")
            payload_object["state"] = "present"
            save_record(record, config.state_dir)
        target_name = "payload" if record["shape"] == "directory" else "stage"
        target = os.path.join(receiver_dir, target_name)
        _relay_call(
            sessions["destination"],
            "relay_download",
            destination_site,
            receiver_dir,
            prefix=attempt,
            name="payload",
            local=target,
            progress_callback=progress.callback("download", record["phase"]),
        )
        if record["shape"] == "directory":
            verified = sessions["destination"].request(
                "unpack_payload",
                {"work_dir": receiver_dir, "bytes_total": record["sizes"]["bytes"]},
                progress=progress.callback("unpack", record["phase"]),
            )
        else:
            verified = None
        checkpoints.checkpoint("ctl.transfer_done")
        record["phase"] = "transferred"
        _save_phase(record, config.state_dir)
        checkpoints.checkpoint("ctl.transferred_saved")
    elif record["phase"] == "transferred" and record["shape"] == "directory":
        verified = sessions["destination"].request(
            "unpack_payload",
            {"work_dir": receiver_dir, "bytes_total": record["sizes"]["bytes"]},
            progress=progress.callback("unpack", record["phase"]),
        )
    else:
        verified = None

    if record["phase"] == "transferred":
        if record["shape"] == "file":
            verified = sessions["destination"].request(
                "verify_file_payload", {"work_dir": receiver_dir, "expected": packed}
            )
        matches = (
            verified is not None
            and all(
                verified.get(key) == record["hashes"][field]
                for key, field in (("manifest_sha256", "manifest_sha256"), ("archive_sha256", "archive_sha256"))
            )
            and verified.get("bytes") == record["sizes"]["bytes"]
            and verified.get("files") == record["sizes"]["files"]
        )
        if not matches:
            if record["shape"] == "file":
                current = sessions["source"].request("build_manifest", {"source": source_path, "selection": None})
                if current["manifest_sha256"] != record["hashes"]["manifest_sha256"]:
                    raise ToolError("source_changed", "source changed after it was packed", exit_class="failed")
            raise ToolError(
                "verification_mismatch", "sender and receiver relay checks do not match", exit_class="failed"
            )
        checkpoints.checkpoint("ctl.verified_done")
        record["phase"] = "verified"
        _save_phase(record, config.state_dir)
        checkpoints.checkpoint("ctl.verified_saved")

    if record["phase"] == "verified":
        publication = _publish_destination(record, sessions["destination"], receiver_dir, config)
        checkpoints.checkpoint("ctl.published_done")
        published = sessions["destination"].request("read_published_manifest", {"work_dir": receiver_dir})["manifest"]
        verified_at = observed_at()
        receipt = build_compact_receipt(
            attempt,
            {"workstation": socket.gethostname(), "actor": record["actor"]},
            _receipt_endpoint(source_site, sessions["source"], source_path),
            _receipt_endpoint(destination_site, sessions["destination"], destination_path),
            published,
            verified_at,
            read_only=record["options"]["read_only"],
        )
        published_manifest = json.loads(canonical_json(published))
        write_attempt_file(
            attempt,
            "receipt.json",
            (json.dumps(receipt, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8"),
            config.state_dir,
        )
        write_attempt_file(attempt, "manifest.json", canonical_json(published_manifest), config.state_dir)
        record["phase"] = "published"
        record["outcome"] = "published"
        record["publication"] = {
            "method": publication["method"],
            "state": "published",
            "destination": destination_path,
            "receipt": receipt,
        }
        for item in record["owned"]:
            if item["kind"] == "destination":
                item["state"] = "present"
        _save_phase(record, config.state_dir)
        checkpoints.checkpoint("ctl.published_saved")

    if record["phase"] == "published":
        try:
            _cleanup_relay_objects(record, sessions, source_site, config)
            for item in record["owned"]:
                if item["kind"] == "work_dir" and item["state"] != "removed":
                    _remove_owned_work_dir(record, sessions, item)
                    save_record(record, config.state_dir)
        except ToolError as exc:
            record["cleanup"] = "pending"
            result = _result(record)
            result["next"] = f"hopcopy cleanup {attempt}"
            record["errors"].append(
                {"at": observed_at(), "phase": "published", "code": "cleanup_pending", "message": exc.message}
            )
            save_record(record, config.state_dir)
            raise ToolError(
                "cleanup_pending", exc.message, exit_class="incomplete", fix=result["next"], result=result
            ) from exc
        checkpoints.checkpoint("ctl.cleaned_done")
        record["phase"] = "cleaned"
        record["status"] = "closed"
        record["outcome"] = "published"
        record["cleanup"] = "done"
        for item in record["owned"]:
            if item["kind"] in ("work_dir", "stage"):
                item["state"] = "removed"
        _save_phase(record, config.state_dir)
        checkpoints.checkpoint("ctl.cleaned_saved")
        ensure_journal_outcome(record, config.state_dir)
    return _result(record)


def resume_direct(record, sessions, source_site, destination_site, config):
    """Switch an attempt with recorded relay failure to the frozen direct fallback."""
    failure = relayctl.relay_failure(record)
    if record["route"]["current"] != "relay" or failure is None or not relayctl.fallback_allowed(record["policy"]):
        raise ToolError(
            "route_not_allowed",
            "direct fallback is not allowed without a recorded relay failure and frozen evidence policy",
            exit_class="refused",
        )
    receiver = _owned(record, "work_dir", "destination")
    if receiver is None:
        placed = sessions["destination"].request(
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
        location = os.path.join(placed["parent"], record["attempt"] + ".receiver")
        record["owned"].extend(
            [
                {"kind": "work_dir", "side": "destination", "location": location, "state": "recorded"},
                {"kind": "stage", "side": "destination", "location": location + "/stage", "state": "recorded"},
            ]
        )
    if _owned(record, "destination") is None:
        record["owned"].append(
            {
                "kind": "destination",
                "side": "destination",
                "location": record["destination"]["path"],
                "state": "recorded",
            }
        )
    reason = f"fallback: {failure['code']} on {failure.get('side', source_site.key)}"
    record["route"]["history"].append({"route": "direct", "reason": reason, "at": observed_at()})
    record["route"]["current"] = "direct"
    record["route"]["reason"] = reason
    record["status"] = "open"
    if record["phase"] != "verified":
        record["phase"] = "created"
    _save_phase(record, config.state_dir)
    receiver = _owned(record, "work_dir", "destination")
    if receiver["state"] == "recorded":
        created = sessions["destination"].request(
            "work_create",
            {"parent": os.path.dirname(receiver["location"]), "attempt": record["attempt"], "role": "receiver"},
        )
        receiver["location"] = created["path"]
        receiver["state"] = "present"
        save_record(record, config.state_dir)
    if _owned(record, "stage") is None:
        record["owned"].append(
            {
                "kind": "stage",
                "side": "destination",
                "location": os.path.join(receiver["location"], "stage"),
                "state": "recorded",
            }
        )
    save_record(record, config.state_dir)
    return _advance_direct(record, sessions, source_site, destination_site, config)


def _record_attempt_error(record, exc: ToolError, state_dir) -> None:
    duplicate = bool(record["errors"]) and record["errors"][-1]["code"] == exc.code
    if exc.code != "cleanup_pending" and not duplicate:
        detail = getattr(exc, "detail", None)
        error_entry = {"at": observed_at(), "phase": record["phase"], "code": exc.code, "message": exc.message}
        if isinstance(detail, dict) and detail.get("side"):
            error_entry["side"] = detail["side"]
        record["errors"].append(error_entry)
        save_record(record, state_dir)
    append_log(record["attempt"], "attempt_error", state_dir, phase=record["phase"], code=exc.code)


def run_copy(plan: CopyPlan) -> dict[str, Any]:
    """Create and advance one new attempt while holding its lock."""
    if plan.result.get("route") not in ("direct", "relay"):
        plan.close()
        raise ToolError("internal", "the selected route is unavailable in this engine package", exit_class="internal")
    attempt = plan.attempt_id
    if attempt is None:
        from .records import new_attempt_id

        attempt = new_attempt_id()
    args = plan.args
    destination_facts = plan.destination_facts
    source_session = plan.sessions[plan.source_site.key]
    destination_session = plan.sessions[plan.destination_site.key]
    work_location = plan.result["plan"]["work"]["destination"]["parent"] + "/" + attempt + ".receiver"
    record = _initial_record(plan, attempt)
    record_started = False
    state_dir = plan.config.state_dir
    locks = ExitStack()
    locks.callback(plan.close)
    try:
        reservation = reserved_attempt_lock(args.request_id, state_dir) if args.request_id else nullcontext()
        with reservation:
            if args.request_id:
                previous = replay_request(args.request_id, state_dir)
                if previous is not None:
                    return previous
            locks.enter_context(attempt_lock(attempt_dir(attempt, state_dir)))
            require_new_record(attempt, state_dir)
            _save_initial_record(record, plan)
            record_started = True
            checkpoints.checkpoint("ctl.attempt_saved")
            if args.request_id:
                finish_request_attempt(args.request_id, attempt, state_dir)
        if record["route"]["current"] == "relay":
            _credential_steps(
                record,
                {"source": source_session, "destination": destination_session},
                plan.source_site,
                plan.destination_site,
                plan.config,
            )
            source_parent = plan.result["plan"]["work"]["source"]["parent"]
            source_work_location = source_parent + "/" + attempt + ".sender"
            record["owned"] = [
                {"kind": "work_dir", "side": "source", "location": source_work_location, "state": "recorded"},
                {"kind": "work_dir", "side": "destination", "location": work_location, "state": "recorded"},
                {"kind": "stage", "side": "destination", "location": work_location + "/stage", "state": "recorded"},
                {
                    "kind": "destination",
                    "side": "destination",
                    "location": destination_facts["path"],
                    "state": "recorded",
                },
            ]
        else:
            record["owned"] = [
                {"kind": "work_dir", "side": "destination", "location": work_location, "state": "recorded"},
                {"kind": "stage", "side": "destination", "location": work_location + "/stage", "state": "recorded"},
                {
                    "kind": "destination",
                    "side": "destination",
                    "location": destination_facts["path"],
                    "state": "recorded",
                },
            ]
        save_record(record, plan.config.state_dir)
        checkpoints.checkpoint("ctl.work_recorded")
        sessions = {
            "source": source_session,
            "destination": destination_session,
        }
        return advance(record, sessions, plan.source_site, plan.destination_site, plan.config)
    except ToolError as exc:
        if record_started:
            _record_attempt_error(record, exc, state_dir)
            result = _result(record)
            result["next"] = relayctl.resume_command(record)
            if exc.code == "cleanup_pending":
                result["next"] = f"hopcopy cleanup {attempt}"
            exc.fix = result["next"]
            exc.result = result
        raise
    except BaseException as exc:
        if record_started:
            interrupted = isinstance(exc, KeyboardInterrupt) or type(exc).__name__ == "_Terminated"
            if interrupted:
                record["errors"].append(
                    {
                        "at": observed_at(),
                        "phase": record["phase"],
                        "code": "interrupted",
                        "message": "copy interrupted by SIGINT or SIGTERM",
                    }
                )
                save_record(record, plan.config.state_dir)
                append_log(attempt, "attempt_interrupted", plan.config.state_dir, phase=record["phase"])
                result = _result(record)
                result["next"] = f"hopcopy resume {attempt}"
                exc.result = result
                raise
            if isinstance(exc, Exception):
                error = ToolError("internal", f"{type(exc).__name__}: {exc}", exit_class="internal")
                record["errors"].append(
                    {"at": observed_at(), "phase": record["phase"], "code": error.code, "message": error.message}
                )
                save_record(record, plan.config.state_dir)
                result = _result(record)
                result["next"] = f"hopcopy resume {attempt}"
                error.result = result
                append_log(attempt, "attempt_error", plan.config.state_dir, phase=record["phase"], code=error.code)
                raise error from exc
        raise
    finally:
        locks.close()
        progress.finish()
