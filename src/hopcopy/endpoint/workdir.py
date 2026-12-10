# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Endpoint work-directory selection, locking, ownership and cleanup."""

import contextlib
import ctypes
import errno
import fcntl
import json
import os
import platform
import pwd
import re
import stat
import sys

from .server import OpError, endpoint_home

_VARIABLE = re.compile(r"\$(?:HOME|USER)(?![A-Za-z0-9_])|\$\{(?:HOME|USER)\}")
_ATTEMPT_RE = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
_OWNER_MARKER = ".hopcopy-owner"
_OP_LOCK = ".op.lock"
_ROLES = ("sender", "receiver")
_AT_FDCWD = -100
_RENAME_NOREPLACE = 0x1
_RENAME_EXCL = 0x00000004


class ExclusiveRenameUnsupported(OSError):
    """The endpoint filesystem or kernel cannot do an exclusive rename."""


def _noop_checkpoint(name):
    return None


def _raise_rename_error(error, destination):
    unsupported = {
        errno.EINVAL,
        errno.ENOSYS,
        getattr(errno, "ENOTSUP", errno.EOPNOTSUPP),
        getattr(errno, "EOPNOTSUPP", errno.ENOTSUP),
    }
    error_type = ExclusiveRenameUnsupported if error in unsupported else OSError
    raise error_type(error, os.strerror(error), destination)


def rename_noreplace(source, destination):
    """Rename without replacing an existing file, directory or symlink."""
    source_bytes = os.fsencode(source)
    destination_bytes = os.fsencode(destination)
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        function = getattr(libc, "renamex_np", None)
        if function is None:
            raise ExclusiveRenameUnsupported(errno.ENOTSUP, "renamex_np is unavailable", destination)
        function.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
        function.restype = ctypes.c_int
        ctypes.set_errno(0)
        result = function(source_bytes, destination_bytes, _RENAME_EXCL)
        if result != 0:
            _raise_rename_error(ctypes.get_errno(), destination)
        return
    if sys.platform.startswith("linux"):
        function = getattr(libc, "renameat2", None)
        if function is not None:
            function.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
            function.restype = ctypes.c_int
            ctypes.set_errno(0)
            result = function(_AT_FDCWD, source_bytes, _AT_FDCWD, destination_bytes, _RENAME_NOREPLACE)
            if result != 0:
                _raise_rename_error(ctypes.get_errno(), destination)
            return

        syscall_numbers = {"x86_64": 316, "amd64": 316, "aarch64": 276, "arm64": 276}
        syscall_number = syscall_numbers.get(platform.machine().lower())
        syscall = getattr(libc, "syscall", None)
        if syscall is None or syscall_number is None:
            raise ExclusiveRenameUnsupported(errno.ENOTSUP, "exclusive rename syscall is unavailable", destination)
        syscall.argtypes = (
            ctypes.c_long,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        )
        syscall.restype = ctypes.c_long
        ctypes.set_errno(0)
        result = syscall(
            syscall_number,
            _AT_FDCWD,
            source_bytes,
            _AT_FDCWD,
            destination_bytes,
            _RENAME_NOREPLACE,
        )
        if result != 0:
            _raise_rename_error(ctypes.get_errno(), destination)
        return
    raise ExclusiveRenameUnsupported(errno.ENOTSUP, "exclusive rename is unavailable", destination)


def resolve_path(setting, home, user):
    """Resolve an endpoint setting with the rule shared by endpoint checks."""
    if not isinstance(setting, str):
        return None, "setting must be a string"

    value = setting
    if value == "~":
        value = home
    elif value.startswith("~/"):
        value = os.path.join(home, value[2:])
    elif value.startswith("~"):
        return None, "unsupported leading ~ form"

    replacements = {"$HOME": home, "${HOME}": home, "$USER": user, "${USER}": user}
    value = _VARIABLE.sub(lambda match: replacements[match.group(0)], value)
    if "$" in value:
        return None, "unsupported variable reference"
    if not os.path.isabs(value):
        return None, "resolved path is not absolute"
    try:
        return os.path.normpath(value), None
    except (TypeError, ValueError) as exc:
        return None, f"invalid path: {exc}"


def _validate_attempt(attempt):
    if not isinstance(attempt, str) or _ATTEMPT_RE.fullmatch(attempt) is None:
        raise OpError("bad_request", "attempt must be a HopCopy attempt ID")


def _validate_role(role):
    if role not in _ROLES:
        raise OpError("bad_request", "role must be 'sender' or 'receiver'")


def _validate_count(value, name):
    if type(value) is not int or value < 0:
        raise OpError("bad_request", f"{name} must be a nonnegative integer")


def _endpoint_user():
    account = pwd.getpwuid(os.getuid())
    return endpoint_home(account), account.pw_name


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


def space(path):
    """Return free space and inode facts for the nearest existing ancestor."""
    return _space(path, None)


def _space(path, free_bytes_override):
    target = _nearest_existing(path)
    result = {"device": None, "free_bytes": None, "free_inodes": None, "known": False}
    try:
        result["device"] = os.stat(target).st_dev
    except OSError:
        return result
    try:
        info = os.statvfs(target)
    except (OSError, AttributeError):
        if free_bytes_override is not None:
            result["free_bytes"] = free_bytes_override
        return result
    result["free_bytes"] = info.f_bavail * info.f_frsize
    result["free_inodes"] = info.f_favail if getattr(info, "f_files", 0) else None
    result["known"] = True
    if free_bytes_override is not None:
        result["free_bytes"] = free_bytes_override
    return result


def _parent_state(path):
    if os.path.isdir(path):
        if os.access(path, os.W_OK | os.X_OK):
            return True, None
        return False, "no parent (directory is not writable)"
    if os.path.lexists(path):
        return False, "no parent (path is not a directory)"
    existing = _nearest_existing(path)
    if not os.path.isdir(existing):
        return False, "no parent (nearest existing path is not a directory)"
    if not os.access(existing, os.W_OK | os.X_OK):
        return False, "no parent (missing directory cannot be created)"
    return True, None


def _space_problem(facts, need_bytes, need_inodes):
    if not facts["known"]:
        return None
    short_bytes = max(0, need_bytes - facts["free_bytes"]) if facts["free_bytes"] is not None else 0
    short_inodes = max(0, need_inodes - facts["free_inodes"]) if facts["free_inodes"] is not None else 0
    if short_bytes or short_inodes:
        parts = []
        if short_bytes:
            parts.append(f"{short_bytes} bytes")
        if short_inodes:
            parts.append(f"{short_inodes} inodes")
        return "no room (short by " + " and ".join(parts) + ")"
    return None


def sender_place(parents, need_bytes, need_inodes, free_bytes_override=None):
    """Choose the first configured endpoint parent with room for sender work."""
    if not isinstance(parents, list) or any(not isinstance(item, str) for item in parents):
        raise OpError("bad_request", "parents must be a list of strings")
    if any(not item or "\0" in item for item in parents):
        raise OpError("bad_request", "parent settings must be nonempty strings without NUL bytes")
    _validate_count(need_bytes, "need_bytes")
    _validate_count(need_inodes, "need_inodes")
    home, user = _endpoint_user()
    rejected = []
    for setting in parents:
        path, error = resolve_path(setting, home, user)
        if error is not None:
            rejected.append({"parent": setting, "reason": f"no parent ({error})"})
            continue
        usable, problem = _parent_state(path)
        if not usable:
            rejected.append({"parent": path, "reason": problem})
            continue
        facts = _space(path, free_bytes_override)
        problem = _space_problem(facts, need_bytes, need_inodes)
        if problem is not None:
            rejected.append({"parent": path, "reason": problem})
            continue
        return {"parent": path, "space": facts, "rejected": rejected}
    raise _no_work_place(rejected)


def receiver_place(parents, destination, synced_roots, need_bytes, need_inodes, free_bytes_override=None):
    """Choose a configured parent on the destination device, outside sync roots."""
    if not isinstance(parents, list) or any(not isinstance(item, str) for item in parents):
        raise OpError("bad_request", "parents must be a list of strings")
    if not isinstance(synced_roots, list) or any(not isinstance(item, str) for item in synced_roots):
        raise OpError("bad_request", "synced_roots must be a list of strings")
    if any(not item or "\0" in item for item in parents + synced_roots):
        raise OpError("bad_request", "parent and synchronized-root settings must be nonempty strings without NUL bytes")
    if not isinstance(destination, str) or not destination:
        raise OpError("bad_request", "destination must be a nonempty path string")
    if "\0" in destination:
        raise OpError("bad_request", "destination must not contain NUL bytes")
    _validate_count(need_bytes, "need_bytes")
    _validate_count(need_inodes, "need_inodes")
    home, user = _endpoint_user()
    destination_path, error = resolve_path(destination, home, user)
    if error is not None:
        raise OpError("bad_request", f"destination cannot be resolved: {error}")
    destination_facts = _space(destination_path, None)
    destination_device = destination_facts["device"]

    resolved_roots = []
    invalid_roots = []
    for setting in synced_roots:
        path, error = resolve_path(setting, home, user)
        if error is not None:
            invalid_roots.append((setting, error))
        else:
            resolved_roots.append((setting, os.path.realpath(path)))

    rejected = []
    for setting in parents:
        path, error = resolve_path(setting, home, user)
        if error is not None:
            rejected.append({"parent": setting, "reason": f"no parent ({error})"})
            continue
        real_path = os.path.realpath(path)
        bad_root = None
        for root_setting, root_path in resolved_roots:
            if _contains(real_path, root_path):
                bad_root = root_setting
                break
        if bad_root is not None:
            rejected.append({"parent": path, "reason": f"inside a synchronized root ({bad_root})"})
            continue
        if invalid_roots:
            setting_name, root_error = invalid_roots[0]
            rejected.append(
                {"parent": path, "reason": f"cannot rule out a synchronized root ({setting_name}: {root_error})"}
            )
            continue
        usable, problem = _parent_state(path)
        if not usable:
            rejected.append({"parent": path, "reason": problem})
            continue
        facts = _space(path, free_bytes_override)
        if destination_device is None or facts["device"] != destination_device:
            rejected.append({"parent": path, "reason": "wrong device (not the destination's device)"})
            continue
        problem = _space_problem(facts, need_bytes, need_inodes)
        if problem is not None:
            rejected.append({"parent": path, "reason": problem})
            continue
        return {"parent": path, "space": facts, "rejected": rejected}
    if destination_device is None:
        rejected.insert(0, {"parent": destination_path, "reason": "wrong device (destination device is unknown)"})
    raise _no_work_place(rejected)


def _no_work_place(rejected):
    if rejected:
        detail = "; ".join(f"{item['parent']}: {item['reason']}" for item in rejected)
    else:
        detail = "no parent was configured"
    return OpError(
        "no_work_place",
        f"no usable work place from [work] parents: {detail}",
        {"setting": "[work] parents", "rejected": rejected},
    )


def space_check(needs, free_bytes_override=None):
    """Sum needs per known device and refuse a known shortfall."""
    if not isinstance(needs, list):
        raise OpError("bad_request", "needs must be a list")
    grouped = {}
    for index, need in enumerate(needs):
        if not isinstance(need, dict):
            raise OpError("bad_request", f"needs[{index}] must be an object")
        if set(need) != {"path", "bytes", "inodes"}:
            raise OpError("bad_request", f"needs[{index}] must contain only path, bytes and inodes")
        path = need.get("path")
        amount = need.get("bytes")
        inodes = need.get("inodes")
        if not isinstance(path, str) or not path or "\0" in path or not os.path.isabs(path):
            raise OpError("bad_request", f"needs[{index}].path must be a nonempty absolute path")
        _validate_count(amount, f"needs[{index}].bytes")
        _validate_count(inodes, f"needs[{index}].inodes")
        facts = _space(path, free_bytes_override)
        device = facts["device"]
        key = ("device", device) if device is not None else ("unknown", index)
        report = grouped.setdefault(
            key,
            {
                "device": device,
                "paths": [],
                "need_bytes": 0,
                "need_inodes": 0,
                "free_bytes": facts["free_bytes"],
                "free_inodes": facts["free_inodes"],
                "known": facts["known"],
            },
        )
        report["paths"].append(path)
        report["need_bytes"] += amount
        report["need_inodes"] += inodes
        report["known"] = report["known"] or facts["known"]
        if facts["known"]:
            if report["free_bytes"] is None:
                report["free_bytes"] = facts["free_bytes"]
            elif facts["free_bytes"] is not None:
                report["free_bytes"] = min(report["free_bytes"], facts["free_bytes"])
            if report["free_inodes"] is None:
                report["free_inodes"] = facts["free_inodes"]
            elif facts["free_inodes"] is not None:
                report["free_inodes"] = min(report["free_inodes"], facts["free_inodes"])

    reports = list(grouped.values())
    shortfalls = []
    for report in reports:
        if not report["known"]:
            continue
        short_bytes = max(0, report["need_bytes"] - report["free_bytes"]) if report["free_bytes"] is not None else 0
        short_inodes = max(0, report["need_inodes"] - report["free_inodes"]) if report["free_inodes"] is not None else 0
        if short_bytes or short_inodes:
            shortfalls.append(
                {
                    "device": report["device"],
                    "paths": list(report["paths"]),
                    "short_bytes": short_bytes,
                    "short_inodes": short_inodes,
                }
            )
    if shortfalls:
        first = shortfalls[0]
        parts = []
        if first["short_bytes"]:
            parts.append(f"{first['short_bytes']} bytes")
        if first["short_inodes"]:
            parts.append(f"{first['short_inodes']} inodes")
        message = (
            f"not enough space on device {first['device']} for paths {', '.join(first['paths'])}: "
            f"short by {' and '.join(parts)}"
        )
        raise OpError("no_space", message, {"devices": reports, "shortfalls": shortfalls})
    return {"devices": reports}


def _owner_bytes(attempt, role):
    value = json.dumps({"schema": 1, "attempt": attempt, "role": role}, separators=(",", ":")) + "\n"
    return value.encode("utf-8")


def _marker_matches(directory, attempt, role):
    marker = os.path.join(directory, _OWNER_MARKER)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(marker, flags)
    except OSError:
        return False
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return False
        chunks = []
        while True:
            part = os.read(descriptor, 4096)
            if not part:
                break
            chunks.append(part)
            if sum(map(len, chunks)) > 4096:
                return False
        return b"".join(chunks) == _owner_bytes(attempt, role)
    finally:
        os.close(descriptor)


def _open_lock(path):
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        os.close(descriptor)
        raise OpError("bad_request", "operation lock is not a regular file")
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(descriptor)
        raise OpError("busy", f"work directory is busy: {os.path.dirname(path)}") from exc
    return descriptor


@contextlib.contextmanager
def operation_lock(path):
    """Hold a work directory's `.op.lock` without waiting for another owner."""
    if not isinstance(path, str) or not path or "\0" in path:
        raise OpError("bad_request", "work directory must be a nonempty path")
    if not os.path.isdir(path) or os.path.islink(path):
        raise OpError("bad_request", f"work directory is not a real directory: {path}")
    descriptor = _open_lock(os.path.join(path, _OP_LOCK))
    try:
        yield
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def work_create(parent, attempt, role):
    """Create one exclusively named work directory and its owner marker."""
    _validate_attempt(attempt)
    _validate_role(role)
    if not isinstance(parent, str) or not parent or "\0" in parent or not os.path.isabs(parent):
        raise OpError("bad_request", "parent must be a nonempty absolute path")
    path = os.path.join(os.path.normpath(parent), f"{attempt}.{role}")
    try:
        os.makedirs(os.path.normpath(parent), mode=0o700, exist_ok=True)
        if not os.path.isdir(parent):
            raise OSError(errno.ENOTDIR, "work parent is not a directory", parent)
        os.mkdir(path, 0o700)
        os.chmod(path, 0o700)
        marker_fd = os.open(
            os.path.join(path, _OWNER_MARKER),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        try:
            data = _owner_bytes(attempt, role)
            offset = 0
            while offset < len(data):
                offset += os.write(marker_fd, data[offset:])
            os.fsync(marker_fd)
        finally:
            os.close(marker_fd)
        lock_fd = os.open(
            os.path.join(path, _OP_LOCK),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        os.close(lock_fd)
    except FileExistsError as exc:
        raise OpError("busy", f"work directory already exists: {path}") from exc
    except OSError as exc:
        raise OpError("no_work_place", f"cannot create work directory under [work] parents {parent}: {exc}") from exc
    return path


def _remove_entry(parent_fd, name):
    """Remove one entry relative to an open directory without following links."""
    while True:
        try:
            info = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(info.st_mode):
            try:
                os.unlink(name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
            return
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            child_fd = os.open(name, flags, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                continue
            raise
        try:
            mode = stat.S_IMODE(os.fstat(child_fd).st_mode)
            if mode & 0o700 != 0o700:
                os.fchmod(child_fd, mode | 0o700)
            while True:
                names = os.listdir(child_fd)
                for child in names:
                    _remove_entry(child_fd, child)
                try:
                    os.rmdir(name, dir_fd=parent_fd)
                    return
                except FileNotFoundError:
                    return
                except OSError as exc:
                    if exc.errno != errno.ENOTEMPTY:
                        raise
        finally:
            os.close(child_fd)


def remove_stage(work_dir):
    """Remove the private stage while the caller holds the work-directory lock."""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    directory_fd = os.open(work_dir, flags)
    try:
        _remove_entry(directory_fd, "stage")
    finally:
        os.close(directory_fd)


def _remove_tombstone_contents(path, attempt, role, checkpoint=_noop_checkpoint):
    parent = os.path.dirname(path)
    name = os.path.basename(path)
    parent_fd = os.open(parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
        try:
            directory_fd = os.open(name, flags, dir_fd=parent_fd)
        except FileNotFoundError:
            return
        try:
            for child in os.listdir(directory_fd):
                if child != _OWNER_MARKER:
                    _remove_entry(directory_fd, child)
            checkpoint("ep.marker_last")
            try:
                os.unlink(_OWNER_MARKER, dir_fd=directory_fd)
            except FileNotFoundError:
                pass
            try:
                os.rmdir(name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
            except OSError:
                # Keep a valid ownership proof if an unexpected entry prevented the final rmdir.
                marker_fd = os.open(
                    _OWNER_MARKER,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                    0o600,
                    dir_fd=directory_fd,
                )
                try:
                    os.write(marker_fd, _owner_bytes(attempt, role))
                finally:
                    os.close(marker_fd)
                raise
        finally:
            os.close(directory_fd)
    finally:
        os.close(parent_fd)


def _kept(reason):
    return {"outcome": "kept", "reason": reason}


def _check_owned_directory(path, attempt, role):
    if os.path.islink(path) or not os.path.isdir(path):
        return False, "path is not a real directory"
    if not _marker_matches(path, attempt, role):
        return False, "owner marker does not prove this attempt and role"
    return True, None


def _finish_tombstone(tombstone, attempt, role, checkpoint=_noop_checkpoint):
    if not os.path.lexists(tombstone):
        return "already_gone", None
    if os.path.basename(tombstone) != f"{attempt}.{role}.removing":
        return "kept", "tombstone name does not match this attempt and role"
    owned, reason = _check_owned_directory(tombstone, attempt, role)
    if not owned:
        if not os.path.lexists(tombstone):
            return "already_gone", None
        return "kept", reason
    try:
        with operation_lock(tombstone):
            owned, reason = _check_owned_directory(tombstone, attempt, role)
            if not owned:
                return "kept", reason
    except OpError as exc:
        if exc.code == "busy":
            raise
        if not os.path.lexists(tombstone):
            return "already_gone", None
        return "kept", exc.message
    except OSError as exc:
        if not os.path.lexists(tombstone):
            return "already_gone", None
        return "kept", f"could not lock removal tombstone: {exc}"
    try:
        _remove_tombstone_contents(tombstone, attempt, role, checkpoint)
    except OSError as exc:
        return "kept", f"could not finish removing tombstone: {exc}"
    if os.path.lexists(tombstone):
        if not _marker_matches(tombstone, attempt, role):
            return "kept", "tombstone remains without its owner marker"
        return "kept", "tombstone remains after cleanup"
    return "removed", None


def remove_work_dir(path, attempt, role, checkpoint=_noop_checkpoint):
    """Remove only an attempt-proven directory, using an NFS-safe tombstone."""
    _validate_attempt(attempt)
    _validate_role(role)
    if not isinstance(path, str) or not path or "\0" in path or not os.path.isabs(path):
        raise OpError("bad_request", "path must be a nonempty absolute path")
    path = os.path.normpath(path)
    expected = f"{attempt}.{role}"
    if os.path.basename(path) != expected:
        return _kept("directory name does not match this attempt and role")
    tombstone = path + ".removing"
    removed_tombstone = False

    if os.path.lexists(tombstone):
        status, reason = _finish_tombstone(tombstone, attempt, role, checkpoint)
        if status == "kept":
            return _kept(reason)
        removed_tombstone = status == "removed"
        if status == "already_gone" and os.path.lexists(tombstone):
            return _kept("tombstone changed during removal")

    if not os.path.lexists(path):
        return {"outcome": "removed" if removed_tombstone else "already_gone"}
    owned, reason = _check_owned_directory(path, attempt, role)
    if not owned:
        return _kept(reason)
    try:
        with operation_lock(path):
            owned, reason = _check_owned_directory(path, attempt, role)
            if not owned:
                return _kept(reason)
            try:
                try:
                    rename_noreplace(path, tombstone)
                except ExclusiveRenameUnsupported:
                    if os.path.lexists(tombstone):
                        raise FileExistsError(errno.EEXIST, "removal tombstone already exists", tombstone) from None
                    os.rename(path, tombstone)
                checkpoint("ep.tombstoned")
            except FileNotFoundError:
                if not os.path.lexists(path):
                    return {"outcome": "already_gone"}
                raise
    except OpError:
        raise
    except OSError as exc:
        if exc.errno == errno.EEXIST:
            return _kept("removal tombstone already exists")
        if exc.errno == errno.ENOENT and not os.path.lexists(path):
            return {"outcome": "already_gone"}
        return _kept(f"could not reserve removal tombstone: {exc}")

    status, reason = _finish_tombstone(tombstone, attempt, role, checkpoint)
    if status == "kept":
        return _kept(reason)
    return {"outcome": "removed"}
