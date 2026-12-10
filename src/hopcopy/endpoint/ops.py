# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import os

from . import archive, checks, owns, paths, publish, relay, relaycheck, relayops, stream, workdir
from .server import endpoint_home


def _progress(ctx, step, done, total):
    callback = getattr(ctx, "progress", None)
    if callback is not None:
        callback(step, done, total)


def _arguments(args, required, optional=()):
    if not isinstance(args, dict):
        raise workdir.OpError("bad_request", "operation arguments must be an object")
    missing = set(required) - set(args)
    extra = set(args) - set(required) - set(optional)
    if missing:
        raise workdir.OpError("bad_request", f"missing arguments: {', '.join(sorted(missing))}")
    if extra:
        raise workdir.OpError("bad_request", f"unexpected arguments: {', '.join(sorted(extra))}")
    return args


def _free_bytes_override(ctx):
    test = getattr(ctx, "hello", {}).get("test", {})
    if not isinstance(test, dict) or "free_bytes" not in test:
        return None
    value = test["free_bytes"]
    if not isinstance(value, str) or not value.isdecimal():
        raise workdir.OpError("bad_request", "test switch free_bytes must be a nonnegative integer")
    return int(value)


def _resolved_relay(facts, ctx):
    if not isinstance(facts, dict):
        raise workdir.OpError("config_invalid", "relay facts must be a table")
    resolved = dict(facts)
    user = ctx.hello.get("user")
    home = ctx.hello.get("home") or endpoint_home()
    for name in ("rclone", "config"):
        path, error = workdir.resolve_path(facts.get(name), home, user)
        if error is not None:
            raise workdir.OpError("config_invalid", f"relay {name} path cannot be resolved: {error}")
        resolved[name] = path
    return resolved


def _checkpoint_requested(ctx, name):
    hello = getattr(ctx, "hello", {})
    return isinstance(hello, dict) and name in hello.get("checkpoints", ())


def work_place(args, ctx):
    args = _arguments(
        args,
        ("role", "parents", "synced_roots", "need_bytes", "need_inodes"),
        ("destination",),
    )
    role = args["role"]
    if role == "receiver":
        if "destination" not in args:
            raise workdir.OpError("bad_request", "destination is required for receiver work placement")
        place = workdir.receiver_place(
            args["parents"],
            args["destination"],
            args["synced_roots"],
            args["need_bytes"],
            args["need_inodes"],
            free_bytes_override=_free_bytes_override(ctx),
        )
    elif role == "sender":
        if "destination" in args:
            raise workdir.OpError("bad_request", "destination is only valid for receiver work placement")
        place = workdir.sender_place(
            args["parents"],
            args["need_bytes"],
            args["need_inodes"],
            free_bytes_override=_free_bytes_override(ctx),
        )
    else:
        raise workdir.OpError("bad_request", "role must be 'sender' or 'receiver'")
    return place


def work_create(args, ctx):
    args = _arguments(args, ("parent", "attempt", "role"))
    return {"path": workdir.work_create(args["parent"], args["attempt"], args["role"])}


def work_remove(args, ctx):
    args = _arguments(args, ("path", "attempt", "role"))
    return workdir.remove_work_dir(args["path"], args["attempt"], args["role"], checkpoint=ctx.checkpoint)


def work_stat(args, ctx):
    args = _arguments(args, ("path", "attempt", "role"))
    path, attempt, role = args["path"], args["attempt"], args["role"]
    workdir._validate_attempt(attempt)
    workdir._validate_role(role)
    if not isinstance(path, str) or not os.path.isabs(path) or "\0" in path:
        raise workdir.OpError("bad_request", "work directory path must be absolute")
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return {"present": False, "owned": False}
    except OSError as exc:
        raise workdir.OpError("no_work_place", f"cannot inspect work directory {path}: {exc}") from exc
    present = workdir.stat.S_ISDIR(info.st_mode) and not workdir.os.path.islink(path)
    owned = present and workdir._marker_matches(path, attempt, role)
    return {"present": True, "owned": bool(owned)}


def space_check(args, ctx):
    args = _arguments(args, ("needs",))
    return workdir.space_check(args["needs"], free_bytes_override=_free_bytes_override(ctx))


def operand_facts(args, ctx):
    args = _arguments(args, ("role", "path", "selection"))
    return paths.operand_facts(args["role"], args["path"], args["selection"])


def owns_path(args, ctx):
    args = _arguments(args, ("path", "locations", "parents"))
    return owns.observe_path(args, ctx)


def plan_probe(args, ctx):
    args = _arguments(args, ("parent", "shape", "create"))
    if args["shape"] not in ("file", "directory"):
        raise workdir.OpError("bad_request", "shape must be 'file' or 'directory'")
    if type(args["create"]) is not bool:
        raise workdir.OpError("bad_request", "create must be a boolean")
    allowed_methods = publish._METHODS[args["shape"]]
    test = getattr(ctx, "hello", {}).get("test", {})
    forced_method = test.get("publish_method") if isinstance(test, dict) else None
    if forced_method is not None and forced_method not in allowed_methods:
        raise workdir.OpError(
            "bad_request",
            f"test switch publish_method must be one of {allowed_methods!r} for a {args['shape']}",
        )
    if not os.path.isdir(args["parent"]) or os.path.islink(args["parent"]):
        if args["create"]:
            try:
                os.makedirs(args["parent"], mode=0o700, exist_ok=True)
            except OSError as exc:
                raise workdir.OpError("no_work_place", f"cannot create work parent {args['parent']}: {exc}") from exc
            if not os.path.isdir(args["parent"]) or os.path.islink(args["parent"]):
                raise workdir.OpError("no_work_place", f"work parent is not a real directory: {args['parent']}")
        else:
            return {
                "exclusive_rename": False,
                "hard_link": False,
                "same_dir_link": False,
                "dir_rename_replaces_empty": False,
                "method": None,
                "parent_exists": False,
            }
    support = publish.probe(args["parent"], simulate_fs=publish._simulate_fs(ctx))
    try:
        method = publish._method_for(args["shape"], support, forced_method)
    except workdir.OpError as exc:
        if exc.code != "no_publication_method":
            raise
        method = None
    return {**support, "method": method, "parent_exists": True}


def build_manifest(args, ctx):
    args = _arguments(args, ("source", "selection"))
    return archive.build_manifest(args["source"], args["selection"])


def relay_check(args, ctx):
    args = _arguments(args, ("relay",))
    return relay.credential_check(_resolved_relay(args["relay"], ctx))


def relay_upload(args, ctx):
    args = _arguments(args, ("relay", "work_dir", "prefix", "name", "local"))
    with workdir.operation_lock(args["work_dir"]):
        return relay.upload(
            _resolved_relay(args["relay"], ctx),
            args["work_dir"],
            args["prefix"],
            args["name"],
            args["local"],
            checkpoint=lambda _done, _total: ctx.checkpoint("ep.upload_partial"),
            stop_on_checkpoint=_checkpoint_requested(ctx, "ep.upload_partial"),
            progress=lambda done, total: _progress(ctx, "upload", done, total),
        )


def relay_download(args, ctx):
    args = _arguments(args, ("relay", "work_dir", "prefix", "name", "local"))
    with workdir.operation_lock(args["work_dir"]):
        return relay.download(
            _resolved_relay(args["relay"], ctx),
            args["work_dir"],
            args["prefix"],
            args["name"],
            args["local"],
            checkpoint=lambda _done, _total: ctx.checkpoint("ep.download_partial"),
            stop_on_checkpoint=_checkpoint_requested(ctx, "ep.download_partial"),
            progress=lambda done, total: _progress(ctx, "download", done, total),
        )


def relay_delete(args, ctx):
    args = _arguments(args, ("relay", "work_dir", "prefix", "name"))
    with workdir.operation_lock(args["work_dir"]):
        return relay.delete(_resolved_relay(args["relay"], ctx), args["work_dir"], args["prefix"], args["name"])


def relay_stat(args, ctx):
    args = _arguments(args, ("relay", "work_dir", "prefix", "name"))
    return relay.stat_object(_resolved_relay(args["relay"], ctx), args["work_dir"], args["prefix"], args["name"])


def relay_prune(args, ctx):
    args = _arguments(args, ("relay", "work_dir", "prefix"))
    with workdir.operation_lock(args["work_dir"]):
        return relay.prune(_resolved_relay(args["relay"], ctx), args["work_dir"], args["prefix"])


OPS = {
    "site_facts": checks.site_facts,
    "operand_facts": operand_facts,
    "owns_path": owns_path,
    "plan_probe": plan_probe,
    "build_manifest": build_manifest,
    "work_place": work_place,
    "work_create": work_create,
    "work_remove": work_remove,
    "work_stat": work_stat,
    "space_check": space_check,
    "relay_check": relay_check,
    "relay_upload": relay_upload,
    "relay_download": relay_download,
    "relay_delete": relay_delete,
    "relay_stat": relay_stat,
    "relay_prune": relay_prune,
}
OPS.update(publish.OPS)
OPS.update(stream.OPS)
OPS.update(relayops.OPS)
OPS.update(relaycheck.OPS)
