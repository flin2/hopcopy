# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Site observations and filesystem probes performed on an endpoint."""

import os
import pwd
import sys

from . import publish
from .server import OpError, endpoint_home
from .workdir import resolve_path as _resolve


def _nearest_existing(path):
    current = path
    while not os.path.exists(current):
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent
    return current


def _contains(path, root):
    try:
        return os.path.commonpath((path, root)) == root
    except ValueError:
        return False


def _facts_for_parent(setting, path, roots):
    exists = os.path.exists(path)
    is_dir = os.path.isdir(path)
    writable = exists and is_dir and os.access(path, os.W_OK | os.X_OK)
    probe_path = _nearest_existing(path)
    probe_is_dir = os.path.isdir(probe_path)
    creatable = not os.path.lexists(path) and probe_is_dir and os.access(probe_path, os.W_OK | os.X_OK)

    resolved_path = os.path.realpath(path)
    synced_root = None
    for root_setting, root_path in roots:
        if _contains(resolved_path, os.path.realpath(root_path)):
            synced_root = root_setting
            break

    try:
        device = os.stat(probe_path).st_dev
        space = os.statvfs(probe_path)
        free_bytes = space.f_bavail * space.f_frsize
        free_inodes = space.f_favail
    except OSError as exc:
        return {
            "setting": setting,
            "path": path,
            "exists": exists,
            "is_dir": is_dir,
            "writable": writable,
            "creatable": creatable,
            "probe_path": probe_path,
            "device": None,
            "free_bytes": None,
            "free_inodes": None,
            "synced_root": synced_root,
            "error": f"cannot inspect filesystem: {exc}",
        }

    return {
        "setting": setting,
        "path": path,
        "exists": exists,
        "is_dir": is_dir,
        "writable": writable,
        "creatable": creatable,
        "probe_path": probe_path,
        "device": device,
        "free_bytes": free_bytes,
        "free_inodes": free_inodes,
        "synced_root": synced_root,
    }


def site_facts(args, ctx):
    """Return identity, interpreter and work-parent facts, including publication support."""
    if not isinstance(args, dict):
        raise OpError("bad_request", "site_facts arguments must be an object")
    parents = args.get("parents")
    synced_roots = args.get("synced_roots")
    if not isinstance(parents, list) or any(not isinstance(item, str) for item in parents):
        raise OpError("bad_request", "parents must be a list of strings")
    if not isinstance(synced_roots, list) or any(not isinstance(item, str) for item in synced_roots):
        raise OpError("bad_request", "synced_roots must be a list of strings")

    account = pwd.getpwuid(os.getuid())
    home = endpoint_home(account)
    user = account.pw_name

    resolved_roots = []
    root_facts = []
    for setting in synced_roots:
        path, error = _resolve(setting, home, user)
        if error is not None:
            root_facts.append({"setting": setting, "error": error})
            continue
        resolved_roots.append((setting, path))
        root_facts.append({"setting": setting, "path": path, "exists": os.path.exists(path)})

    parent_facts = []
    for setting in parents:
        path, error = _resolve(setting, home, user)
        if error is not None:
            parent_facts.append({"setting": setting, "error": error})
            continue
        facts = _facts_for_parent(setting, path, resolved_roots)
        if not facts.get("error") and (facts["writable"] or facts["creatable"]) and facts["synced_root"] is None:
            try:
                probe_path = os.path.realpath(facts["probe_path"])
                support = publish.probe(probe_path, simulate_fs=publish._simulate_fs(ctx))
                facts["directory_method"] = publish._method_for("directory", support)
                facts["file_method"] = publish._method_for("file", support)
            except OpError as exc:
                facts["publication_error"] = exc.message
        parent_facts.append(facts)

    version = sys.version_info
    return {
        "python": f"{version[0]}.{version[1]}.{version[2]}",
        "home": home,
        "user": user,
        "parents": parent_facts,
        "synced_roots": root_facts,
    }
