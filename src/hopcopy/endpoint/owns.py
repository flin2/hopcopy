# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Read-only ownership observations for endpoint paths."""

import os
import re
import stat

from . import paths, workdir
from .server import OpError

_ATTEMPT_RE = re.compile(r"^([0-9]{8}T[0-9]{6}Z-[0-9a-f]{8})\.(sender|receiver)$")


def _absolute(path):
    return os.path.normpath(os.path.abspath(path))


def _canonical_forms(path, *, resolve_missing=False):
    """Return the normalized spelling and, if different, the real path last."""
    normalized = _absolute(path)
    if resolve_missing or os.path.lexists(normalized):
        real = os.path.normpath(os.path.realpath(normalized))
        if real != normalized:
            return normalized, real
    return (normalized,)


def _contains(path, root):
    try:
        return os.path.commonpath((path, root)) == root
    except ValueError:
        return False


def _under_any(path_forms, root_forms):
    return any(_contains(path, root) for path in path_forms for root in root_forms)


def contained_locations(path_forms, candidates):
    """Report strict descendants from candidates on the filesystem being queried."""
    contained = {}
    for item in candidates:
        forms = _canonical_forms(item["location"])
        if any(form in path_forms for form in forms) or not _under_any(forms, path_forms):
            continue
        identity = (item["attempt"], item["kind"], item["role"], forms[-1])
        # Records come first and carry the original location and creation time.
        contained.setdefault(identity, item)
    ordered = sorted(contained.values(), key=lambda item: (item["created_at"], item["attempt"]), reverse=True)
    return [{key: item[key] for key in ("attempt", "kind", "role", "location", "evidence")} for item in ordered]


def _owner_marker(directory, attempt, role):
    marker = os.path.join(directory, workdir._OWNER_MARKER)
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(marker, flags)
    except OSError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return False
        chunks = []
        total = 0
        while True:
            chunk = os.read(descriptor, 4096)
            if not chunk:
                break
            total += len(chunk)
            if total > 4096:
                return False
            chunks.append(chunk)
        expected = workdir._owner_bytes(attempt, role)
        return b"".join(chunks) == expected
    finally:
        os.close(descriptor)


def _work_owner(directory):
    match = _ATTEMPT_RE.fullmatch(os.path.basename(directory))
    if match is None:
        return None
    attempt, role = match.groups()
    try:
        workdir._validate_attempt(attempt)
        info = os.lstat(directory)
    except (OpError, OSError):
        return None
    if stat.S_ISDIR(info.st_mode) and _owner_marker(directory, attempt, role):
        return attempt, role
    return None


def _contained_markers(path_forms, parents):
    home, user = paths._endpoint_user()
    for setting in parents:
        parent, error = workdir.resolve_path(setting, home, user)
        if error is not None or not _under_any(_canonical_forms(parent), path_forms):
            continue
        try:
            children = os.listdir(parent)
        except (FileNotFoundError, NotADirectoryError):
            continue
        for name in sorted(children):
            directory = os.path.join(parent, name)
            owner = _work_owner(directory)
            if owner is not None:
                attempt, role = owner
                yield {
                    "attempt": attempt,
                    "created_at": "",
                    "kind": "work_dir",
                    "role": role,
                    "evidence": "marker",
                    "location": directory,
                }


def _destination_candidates(path_forms, locations):
    found = []
    for item in locations:
        if item["kind"] not in ("destination", "park"):
            continue
        try:
            workdir._validate_attempt(item["attempt"])
            root = _absolute(paths._resolved(item["location"]))
        except OpError:
            continue
        if _under_any(path_forms, _canonical_forms(root)):
            found.append({**item, "location": root, "specificity": len(root)})
    return found


def observe_path(args, _ctx):
    """Observe ownership of an endpoint path and locations strictly inside it."""
    if not isinstance(args, dict) or set(args) != {"path", "locations", "parents"}:
        raise OpError("bad_request", "owns_path requires path, locations, and parents")
    locations = args["locations"]
    parents = args["parents"]
    if not isinstance(locations, list) or any(
        not isinstance(item, dict)
        or set(item) != {"attempt", "created_at", "kind", "location", "evidence", "role"}
        or not all(isinstance(item[key], str) for key in ("attempt", "created_at", "kind", "location"))
        or item["evidence"] != "records"
        or item["role"] not in (None, "sender", "receiver")
        for item in locations
    ):
        raise OpError("bad_request", "locations must be a list of recorded ownership locations")
    if not isinstance(parents, list) or any(not isinstance(parent, str) or "\0" in parent for parent in parents):
        raise OpError("bad_request", "parents must be a list of path strings without NUL bytes")
    path = _absolute(paths._resolved(args["path"]))
    # A path inside a reserved destination can be queried before that child exists.
    path_forms = _canonical_forms(path, resolve_missing=True)
    candidates = _destination_candidates(path_forms, locations)
    contained = contained_locations(path_forms, locations + list(_contained_markers(path_forms, parents)))

    current = path
    while True:
        owner = _work_owner(current)
        if owner is not None:
            attempt, role = owner
            stage_root = os.path.join(current, "stage")
            kind = "stage" if _contains(path, stage_root) else "work_dir"
            location = stage_root if kind == "stage" else current
            candidates.append(
                {
                    "attempt": attempt,
                    "created_at": "",
                    "kind": kind,
                    "role": role,
                    "evidence": "marker",
                    "location": location,
                    "specificity": len(location),
                }
            )
            break
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent

    return {"path": path, "candidates": candidates, "contains": contained}
