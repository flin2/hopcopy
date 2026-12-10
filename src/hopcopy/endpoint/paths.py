# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Endpoint-side operand inspection used by copy planning."""

import os
import re
import stat

from . import workdir
from .server import OpError, endpoint_home

_VARIABLE = re.compile(r"\$(?:HOME|USER)(?![A-Za-z0-9_])|\$\{(?:HOME|USER)\}")


def _endpoint_user():
    import pwd

    account = pwd.getpwuid(os.getuid())
    return endpoint_home(account), account.pw_name


def _resolved(path):
    home, user = _endpoint_user()
    if not isinstance(path, str) or not path or "\0" in path:
        raise OpError("bad_request", "path must be a nonempty string without NUL bytes")
    if path == "~":
        path = home
    elif path.startswith("~/"):
        path = os.path.join(home, path[2:])
    elif path.startswith("~"):
        raise OpError("bad_request", "unsupported leading ~ form")
    replacements = {"$HOME": home, "${HOME}": home, "$USER": user, "${USER}": user}
    path = _VARIABLE.sub(lambda match: replacements[match.group(0)], path)
    if "$" in path:
        raise OpError("bad_request", "unsupported variable reference")
    if not os.path.isabs(path):
        path = os.path.abspath(path)
    resolved, error = workdir.resolve_path(path, home, user)
    if error:
        raise OpError("bad_request", f"path cannot be resolved: {error}")
    return resolved


def _entry_facts(path):
    info = os.lstat(path)
    if stat.S_ISREG(info.st_mode):
        return "file", info.st_size, 1
    if stat.S_ISDIR(info.st_mode):
        return "directory", 0, 0
    if stat.S_ISLNK(info.st_mode):
        raise OpError("unsupported_source", f"source final component is a symlink; target: {os.readlink(path)}")
    raise OpError("unsupported_source", f"source is not a regular file or directory: {path}")


def _selected_facts(root, selection):
    # Count selected nodes and their required directory ancestors without reading file contents.
    root_type, root_bytes, root_files = _entry_facts(root)
    if root_type != "directory":
        if selection:
            raise OpError("selection_invalid", "a selection can only be used with a directory source")
        return root_type, root_bytes, root_files, 1

    selected = set()
    if selection is None:
        selected.add(".")
        for directory, dirs, files in os.walk(root, followlinks=False):
            rel_dir = os.path.relpath(directory, root)
            rel_dir = "." if rel_dir == "." else rel_dir.replace(os.sep, "/")
            selected.add(rel_dir)
            for name in dirs + files:
                relative = name if rel_dir == "." else rel_dir + "/" + name
                selected.add(relative)
    else:
        for item in selection:
            path = os.path.join(root, *item.split("/"))
            if not os.path.lexists(path):
                raise OpError("selection_missing", f"selected path does not exist: {item}")
            selected.add(item)
            parts = item.split("/")
            for index in range(1, len(parts)):
                selected.add("/".join(parts[:index]))
        selected.add(".")
        # A selected directory includes its whole subtree; ancestor directories are
        # included as entries but do not broaden the selection to their siblings.
        for item in selection:
            path = os.path.join(root, *item.split("/"))
            try:
                if stat.S_ISDIR(os.lstat(path).st_mode):
                    for directory, dirs, files in os.walk(path, followlinks=False):
                        base = os.path.relpath(directory, root).replace(os.sep, "/")
                        selected.add(base)
                        selected.update(base + "/" + name for name in dirs + files)
            except FileNotFoundError as exc:
                raise OpError("selection_missing", f"selected path does not exist: {item}") from exc

    total_bytes = 0
    files_count = 0
    for relative in selected:
        path = root if relative == "." else os.path.join(root, *relative.split("/"))
        try:
            info = os.lstat(path)
        except FileNotFoundError as exc:
            raise OpError("selection_missing", f"selected path does not exist: {relative}") from exc
        if stat.S_ISREG(info.st_mode):
            total_bytes += info.st_size
            files_count += 1
        elif not (stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode)):
            raise OpError("unsupported_source", f"source contains an unsupported entry: {relative}")
    return "directory", total_bytes, files_count, len(selected)


def operand_facts(role, path, selection=None):
    """Resolve and inspect one source or destination operand without hashing."""
    if role not in ("source", "destination"):
        raise OpError("bad_request", "role must be 'source' or 'destination'")
    resolved = _resolved(path)
    parent = os.path.dirname(resolved)
    try:
        parent_info = os.stat(parent)
        parent_is_directory = stat.S_ISDIR(parent_info.st_mode)
    except OSError:
        parent_info = None
        parent_is_directory = False
    if role == "destination":
        if not parent_is_directory:
            raise OpError("destination_parent_missing", f"destination parent is not an existing directory: {parent}")
        if not os.access(parent, os.W_OK | os.X_OK):
            raise OpError(
                "destination_not_writable",
                f"destination parent requires write and search access: {parent}",
                {"fix": f"grant write and search access to {parent} or choose another destination"},
            )
        try:
            info = os.lstat(resolved)
        except FileNotFoundError:
            return {
                "path": resolved,
                "exists": False,
                "type": None,
                "bytes": 0,
                "files": 0,
                "entries": 0,
                "parent": {"path": parent, "exists": True, "device": parent_info.st_dev},
            }
        if stat.S_ISDIR(info.st_mode):
            kind = "directory"
        elif stat.S_ISREG(info.st_mode):
            kind = "file"
        elif stat.S_ISLNK(info.st_mode):
            kind = "symlink"
        else:
            kind = "other"
        return {
            "path": resolved,
            "exists": True,
            "type": kind,
            "bytes": info.st_size if kind == "file" else 0,
            "files": 1 if kind == "file" else 0,
            "entries": 1,
            "parent": {"path": parent, "exists": True, "device": parent_info.st_dev},
        }

    try:
        kind, byte_count, file_count, entry_count = _selected_facts(resolved, selection)
    except OSError as exc:
        raise OpError("unsupported_source", f"cannot inspect source {resolved}: {exc.strerror or exc}") from exc
    return {
        "path": resolved,
        "exists": True,
        "type": kind,
        "bytes": byte_count,
        "files": file_count,
        "entries": entry_count,
        "parent": {
            "path": parent,
            "exists": parent_is_directory,
            "device": parent_info.st_dev if parent_info is not None else None,
        },
    }
