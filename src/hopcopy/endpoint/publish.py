# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Exclusive publication, receipts and reconciliation for endpoint work."""

import errno
import hashlib
import json
import os
import secrets
import stat
import tempfile
import time
from contextlib import contextmanager, nullcontext

from . import archive, workdir
from .manifest import MAX_MANIFEST_BYTES, canonical_json, canonical_path_key, manifest_sha256, parse_manifest
from .server import OpError

_CROSS_LINK_ERRNO = getattr(errno, "EREMOTEIO", errno.EXDEV)
HARDLINK_UNSUPPORTED_ERRNOS = {
    errno.EPERM,
    errno.EXDEV,
    errno.EMLINK,
    _CROSS_LINK_ERRNO,
    getattr(errno, "ENOTSUP", errno.EPERM),
    getattr(errno, "EOPNOTSUPP", errno.EPERM),
}
_METHODS = {"file": ("link", "rename", "park_link"), "directory": ("rename", "reserve", "plain_rename")}
_DIRECTORY_CONFLICT_ERRNOS = {errno.EEXIST, errno.ENOTEMPTY, errno.ENOTDIR}
_DESTINATION_PERMISSION_ERRNOS = {errno.EACCES, errno.EPERM, errno.EROFS}
_INTENT_NAME = "intent.json"
_RECEIPT_NAME = "receipt.json"
_MANIFEST_NAME = "manifest.json"
_STAGE_NAME = "stage"
_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_DESTINATION_UNREADABLE = object()


def _noop_checkpoint(_name):
    return None


def _utc_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _identity(info):
    return info.st_dev, info.st_ino


def _lexists(path):
    return os.path.lexists(path)


def _is_integer(value):
    return isinstance(value, int) and not isinstance(value, bool)


def _unique_object(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError(f"duplicate JSON key: {key!r}")
        value[key] = item
    return value


def _read_json(path, limit=MAX_MANIFEST_BYTES):
    try:
        with open(path, "rb") as stream:
            raw = stream.read(limit + 1)
    except OSError as exc:
        raise OpError("publication_uncertain", f"cannot read publication record {path}: {exc}") from exc
    if len(raw) > limit:
        raise OpError("publication_uncertain", f"publication record exceeds {limit} bytes: {path}")
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise OpError("publication_uncertain", f"invalid JSON publication record {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise OpError("publication_uncertain", f"publication record is not an object: {path}")
    return value


def _atomic_json(path, value, create=False):
    """Atomically write a work-directory record, never replacing a publication path."""
    parent = os.path.dirname(path)
    descriptor, temporary = tempfile.mkstemp(prefix=".hopcopy-record-", dir=parent)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(canonical_json(value))
            stream.flush()
            os.fsync(stream.fileno())
        if create:
            try:
                workdir.rename_noreplace(temporary, path)
            except workdir.ExclusiveRenameUnsupported:
                # Fallback for metadata only; the work-directory lock protects this name.
                if _lexists(path):
                    raise FileExistsError(errno.EEXIST, "publication record already exists", path) from None
                os.replace(temporary, path)
        else:
            # This replacement is limited to an intent/receipt record in the work directory.
            os.replace(temporary, path)
        directory_fd = os.open(parent, _DIRECTORY_FLAGS)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _manifest_argument(value):
    if isinstance(value, (bytes, bytearray, memoryview)):
        return parse_manifest(value)
    if not isinstance(value, dict):
        raise OpError("bad_request", "manifest must be an object")
    return parse_manifest(canonical_json(value))


def _published_manifest(manifest, read_only):
    document = {"schema": 1, "entries": []}
    for source in manifest["entries"]:
        entry = dict(source)
        if read_only and entry["type"] in ("file", "directory"):
            entry["mode"] &= ~0o222
        document["entries"].append(entry)
    return document


def _write_manifest(path, manifest):
    raw = canonical_json(manifest)
    descriptor, temporary = tempfile.mkstemp(prefix=".hopcopy-manifest-", dir=os.path.dirname(path))
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        # This replacement updates only the manifest record in the private work directory.
        os.replace(temporary, path)
        directory_fd = os.open(os.path.dirname(path), _DIRECTORY_FLAGS)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    return raw


def _manifest_for_work_dir(work_dir):
    path = os.path.join(work_dir, _MANIFEST_NAME)
    try:
        with open(path, "rb") as stream:
            raw = stream.read(MAX_MANIFEST_BYTES + 1)
    except OSError as exc:
        raise OpError("bad_request", f"cannot read verified manifest {path}: {exc}") from exc
    if len(raw) > MAX_MANIFEST_BYTES:
        raise OpError("bad_request", "verified manifest exceeds the manifest size limit")
    return parse_manifest(raw)


def _manifest_root(manifest, shape):
    root = manifest["entries"][0]
    if shape == "directory" and root["type"] != "directory":
        raise OpError("verification_mismatch", "verified manifest root is not a directory")
    if shape == "file" and (root["type"] != "file" or len(manifest["entries"]) != 1):
        raise OpError("verification_mismatch", "verified manifest root is not a single file")
    return root


def _stage_info(stage, shape):
    try:
        info = os.lstat(stage)
    except OSError as exc:
        raise OpError("verification_mismatch", f"verified stage is unavailable: {stage}: {exc}") from exc
    expected_type = stat.S_ISDIR if shape == "directory" else stat.S_ISREG
    if not expected_type(info.st_mode):
        raise OpError("verification_mismatch", f"verified stage has the wrong type: {stage}")
    return info


def _verify_stage_file(stage, expected):
    try:
        initial = os.lstat(stage)
        if not stat.S_IMODE(initial.st_mode) & stat.S_IRUSR:
            # A verified stage may have no owner-read bit. Temporarily make it
            # readable for the required final size and digest check.
            os.chmod(stage, stat.S_IMODE(initial.st_mode) | stat.S_IRUSR)
    except OSError as exc:
        raise OpError("verification_mismatch", f"verified stage file cannot be made readable: {exc}") from exc
    try:
        descriptor = os.open(stage, _READ_FLAGS)
    except OSError as exc:
        raise OpError("verification_mismatch", f"verified stage file cannot be opened: {exc}") from exc
    try:
        before = os.fstat(descriptor)
        digest = hashlib.sha256()
        count = 0
        try:
            with os.fdopen(os.dup(descriptor), "rb") as stream:
                while True:
                    block = stream.read(archive.CHUNK_SIZE)
                    if not block:
                        break
                    digest.update(block)
                    count += len(block)
        except OSError as exc:
            raise OpError("verification_mismatch", f"verified stage file cannot be read: {exc}") from exc
        after_fd = os.fstat(descriptor)
        try:
            after_path = os.lstat(stage)
        except OSError as exc:
            raise OpError("verification_mismatch", f"verified stage file changed while checking: {exc}") from exc
        if (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (
            after_fd.st_dev,
            after_fd.st_ino,
            after_fd.st_size,
            after_fd.st_mtime_ns,
            after_fd.st_ctime_ns,
        ) or (before.st_dev, before.st_ino, before.st_size) != (
            after_path.st_dev,
            after_path.st_ino,
            after_path.st_size,
        ):
            raise OpError("verification_mismatch", "verified stage file changed while checking")
        actual_digest = digest.hexdigest()
        if count != expected["size"] or actual_digest != expected["sha256"]:
            raise OpError(
                "verification_mismatch",
                "verified stage file does not match the manifest",
                {
                    "expected_size": expected["size"],
                    "actual_size": count,
                    "expected_sha256": expected["sha256"],
                    "actual_sha256": actual_digest,
                },
            )
    finally:
        os.close(descriptor)


def _stage_path(stage, relative):
    if relative == ".":
        return stage
    return os.path.join(stage, *relative.split("/"))


def _prepare_stage(stage, manifest, shape, read_only):
    published = _published_manifest(manifest, read_only)
    root = _manifest_root(published, shape)
    if shape == "file":
        _verify_stage_file(stage, root)
        os.chmod(stage, root["mode"])
        return published, root
    # Keep the root accessible to the receiver through rename and opening its descriptor.
    directories = [entry for entry in published["entries"] if entry["type"] == "directory"]
    os.chmod(stage, 0o700)
    for entry in sorted(directories, key=lambda item: (item["path"].count("/"), canonical_path_key(item["path"]))):
        if entry["path"] != ".":
            os.chmod(_stage_path(stage, entry["path"]), entry["mode"] | 0o700)
    for entry in published["entries"]:
        if entry["path"] == "." or entry["type"] == "symlink":
            continue
        if entry["type"] == "file":
            os.chmod(_stage_path(stage, entry["path"]), entry["mode"])
    for entry in sorted(directories, key=lambda item: (-item["path"].count("/"), canonical_path_key(item["path"]))):
        if entry["path"] != ".":
            os.chmod(_stage_path(stage, entry["path"]), entry["mode"])
    root_mode_during_move = root["mode"] | 0o700
    os.chmod(stage, root_mode_during_move)
    return published, root


def _load_intent(path):
    if not _lexists(path):
        return None
    value = _read_json(path)
    required = {
        "schema",
        "attempt",
        "shape",
        "destination",
        "method",
        "stage",
        "stage_device",
        "stage_inode",
        "reservation",
        "manifest_sha256",
        "read_only",
        "written_at",
    }
    if set(value) != required or not _is_integer(value.get("schema")) or value.get("schema") != 1:
        raise OpError("publication_uncertain", "intent record has an unsupported shape")
    if value.get("shape") not in ("directory", "file") or value.get("method") not in _METHODS[value["shape"]]:
        raise OpError("publication_uncertain", "intent record has an unsupported publication method")
    if not _is_integer(value.get("stage_device")) or not _is_integer(value.get("stage_inode")):
        raise OpError("publication_uncertain", "intent stage identity is invalid")
    if (
        not isinstance(value.get("attempt"), str)
        or not isinstance(value.get("destination"), str)
        or not isinstance(value.get("stage"), str)
        or not isinstance(value.get("manifest_sha256"), str)
        or len(value["manifest_sha256"]) != 64
        or any(char not in "0123456789abcdef" for char in value["manifest_sha256"])
        or type(value.get("read_only")) is not bool
        or not isinstance(value.get("written_at"), str)
    ):
        raise OpError("publication_uncertain", "intent record contains invalid publication fields")
    if value["method"] == "park_link":
        try:
            workdir._validate_attempt(value["attempt"])
        except OpError as exc:
            raise OpError("publication_uncertain", "intent attempt ID is invalid") from exc
        _check_park_destination(value["destination"], value["attempt"])
    reservation = value.get("reservation")
    if reservation is not None and (
        not isinstance(reservation, dict)
        or set(reservation) != {"device", "inode"}
        or not _is_integer(reservation.get("device"))
        or not _is_integer(reservation.get("inode"))
    ):
        raise OpError("publication_uncertain", "intent reservation identity is invalid")
    if value["shape"] == "file" and reservation is not None:
        raise OpError("publication_uncertain", "a file publication cannot have a directory reservation")
    return value


def _load_receipt(path):
    if not _lexists(path):
        return None
    value = _read_json(path)
    required = {
        "schema",
        "attempt",
        "destination",
        "device",
        "inode",
        "method",
        "published_at",
        "manifest_sha256",
        "file_count",
        "byte_count",
        "read_only",
    }
    if set(value) != required or not _is_integer(value.get("schema")) or value.get("schema") != 1:
        raise OpError("publication_uncertain", "receipt record has an unsupported shape")
    if not _is_integer(value.get("device")) or not _is_integer(value.get("inode")):
        raise OpError("publication_uncertain", "receipt identity is invalid")
    if (
        not isinstance(value.get("attempt"), str)
        or not isinstance(value.get("destination"), str)
        or not any(value.get("method") in methods for methods in _METHODS.values())
        or not isinstance(value.get("published_at"), str)
        or not isinstance(value.get("manifest_sha256"), str)
        or len(value["manifest_sha256"]) != 64
        or any(char not in "0123456789abcdef" for char in value["manifest_sha256"])
        or not _is_integer(value.get("file_count"))
        or value["file_count"] < 0
        or not _is_integer(value.get("byte_count"))
        or value["byte_count"] < 0
        or type(value.get("read_only")) is not bool
    ):
        raise OpError("publication_uncertain", "receipt record contains invalid publication fields")
    return value


def _destination_state(destination, intent, receipt):
    try:
        current = os.lstat(destination)
    except FileNotFoundError:
        return None, "absent"
    except OSError:
        return _DESTINATION_UNREADABLE, "other"
    current_identity = _identity(current)
    expected = None
    if receipt is not None:
        expected = (receipt.get("device"), receipt.get("inode"))
    elif intent is not None:
        expected_identities = {(intent.get("stage_device"), intent.get("stage_inode"))}
        reservation = intent.get("reservation")
        if reservation is not None:
            expected_identities.add((reservation.get("device"), reservation.get("inode")))
        return current, "ours" if current_identity in expected_identities else "other"
    return current, "ours" if expected == current_identity else "other"


def _same_empty_directory(path, identity=None):
    try:
        current = os.lstat(path)
        if not stat.S_ISDIR(current.st_mode) or (identity is not None and _identity(current) != identity):
            return None
        # This is only used to classify a reservation. The subsequent rename
        # still relies on the filesystem to refuse a non-empty directory.
        if os.listdir(path):
            return None
        return current
    except OSError:
        return None


def _receipt_document(intent, info, manifest):
    files = [entry for entry in manifest["entries"] if entry["type"] == "file"]
    return {
        "schema": 1,
        "attempt": intent["attempt"],
        "destination": intent["destination"],
        "device": info.st_dev,
        "inode": info.st_ino,
        "method": intent["method"],
        "published_at": _utc_now(),
        "manifest_sha256": intent["manifest_sha256"],
        "file_count": len(files),
        "byte_count": sum(entry["size"] for entry in files),
        "read_only": intent["read_only"],
    }


def _check_published_name(destination, identity):
    try:
        info = os.lstat(destination)
    except OSError as exc:
        raise OpError("publication_uncertain", f"published destination cannot be inspected: {exc}") from exc
    if _identity(info) != identity:
        raise OpError("publication_uncertain", "destination identity does not match the verified stage")
    return info


@contextmanager
def _published_root(destination, identity):
    try:
        fd = os.open(destination, _DIRECTORY_FLAGS)
    except OSError as exc:
        raise OpError("publication_uncertain", f"cannot open the published root: {exc}") from exc
    try:
        if _identity(os.fstat(fd)) != identity:
            raise OpError("publication_uncertain", "destination identity does not match the verified stage")
        yield fd
    finally:
        os.close(fd)


def _set_published_root_mode(fd, mode):
    try:
        if stat.S_IMODE(os.fstat(fd).st_mode) != mode:
            os.fchmod(fd, mode)
        return os.fstat(fd)
    except OSError as exc:
        raise OpError("publication_uncertain", f"cannot set the published root mode: {exc}") from exc


def _checked_published_manifest(work_dir, expected_digest):
    manifest = _manifest_for_work_dir(work_dir)
    if manifest_sha256(manifest) != expected_digest:
        raise OpError("publication_uncertain", "published manifest no longer matches the recorded intent")
    return manifest


def _write_receipt(work_dir, intent):
    destination = intent["destination"]
    identity = (intent["stage_device"], intent["stage_inode"])
    root_handle = _published_root(destination, identity) if intent["shape"] == "directory" else nullcontext()
    with root_handle as fd:
        manifest = _checked_published_manifest(work_dir, intent["manifest_sha256"])
        root = _manifest_root(manifest, intent["shape"])
        info = _check_published_name(destination, identity)
        if fd is not None:
            info = _set_published_root_mode(fd, root["mode"])
            _check_published_name(destination, identity)
        _remove_owned_park(intent)
        receipt = _save_receipt(work_dir, _receipt_document(intent, info, manifest))
        _check_published_name(destination, identity)
        return receipt


def _save_receipt(work_dir, receipt):
    path = os.path.join(work_dir, _RECEIPT_NAME)
    if _lexists(path):
        previous = _load_receipt(path)
        if previous == receipt:
            return previous
        # The timestamp differs after an interrupted write/retry; compare every
        # stable field and keep the original immutable receipt if it matches.
        stable = dict(receipt)
        stable["published_at"] = previous.get("published_at")
        if previous == stable:
            return previous
        raise OpError("publication_uncertain", "an existing receipt does not match this publication")
    _atomic_json(path, receipt, create=True)
    return receipt


def _repair_published_root_mode(work_dir, destination, info, receipt):
    if not stat.S_ISDIR(info.st_mode):
        return
    identity = (receipt["device"], receipt["inode"])
    manifest = _checked_published_manifest(work_dir, receipt["manifest_sha256"])
    root = _manifest_root(manifest, "directory")
    if stat.S_IMODE(info.st_mode) != root["mode"]:
        with _published_root(destination, identity) as fd:
            _set_published_root_mode(fd, root["mode"])
            _check_published_name(destination, identity)
    else:
        _check_published_name(destination, identity)


def _simulate_fs(ctx):
    test = getattr(ctx, "hello", {}).get("test", {})
    return isinstance(test, dict) and test.get("fs") == "no_cross_link"


def _link(source, destination, simulate_fs):
    if simulate_fs and os.path.dirname(source) != os.path.dirname(destination):
        raise OSError(_CROSS_LINK_ERRNO, os.strerror(_CROSS_LINK_ERRNO), destination)
    os.link(source, destination)


def _rename(source, destination, simulate_fs):
    if simulate_fs and os.path.isdir(source) and os.path.isdir(destination):
        raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), destination)
    os.rename(source, destination)


def _rename_noreplace(source, destination, simulate_fs):
    if simulate_fs:
        raise workdir.ExclusiveRenameUnsupported(errno.EINVAL, os.strerror(errno.EINVAL), destination)
    workdir.rename_noreplace(source, destination)


def _probe_link(source, target, work_dir, simulate_fs):
    try:
        _link(source, target, simulate_fs)
    except OSError as exc:
        if exc.errno not in HARDLINK_UNSUPPORTED_ERRNOS:
            raise OpError("no_publication_method", f"cannot probe hard-link support in {work_dir}: {exc}") from exc
        return False
    os.unlink(target)
    return True


def probe(work_dir, *, simulate_fs=False):
    """Probe rename and hard-link support using disposable work names."""
    if not os.path.isdir(work_dir) or os.path.islink(work_dir):
        raise OpError("bad_request", f"work directory is not a real directory: {work_dir}")
    token = secrets.token_hex(8)
    source = os.path.join(work_dir, ".hopcopy-probe-src-" + token)
    target = os.path.join(work_dir, ".hopcopy-probe-dst-" + token)
    link = os.path.join(work_dir, ".hopcopy-probe-link-" + token)
    subdir_link = os.path.join(target, "link")
    empty_directory = os.path.join(target, "empty")
    rename_supported = False
    try:
        os.mkdir(source, 0o700)
        try:
            _rename_noreplace(source, target, simulate_fs)
            rename_supported = True
        except workdir.ExclusiveRenameUnsupported:
            os.mkdir(target, 0o700)
        else:
            os.mkdir(source, 0o700)
        os.mkdir(empty_directory, 0o700)
        replaces_empty = True
        try:
            _rename(source, empty_directory, simulate_fs)
        except OSError as exc:
            if exc.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            replaces_empty = False
            os.rmdir(source)

        descriptor = os.open(source, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        os.close(descriptor)
        # Try the cross-directory link first so its source has only one name.
        return {
            "exclusive_rename": rename_supported,
            "hard_link": _probe_link(source, subdir_link, work_dir, simulate_fs),
            "same_dir_link": _probe_link(source, link, work_dir, simulate_fs),
            "dir_rename_replaces_empty": replaces_empty,
        }
    except OSError as exc:
        raise OpError("no_publication_method", f"cannot probe publication support in {work_dir}: {exc}") from exc
    finally:
        for path in (empty_directory, subdir_link, link, source, target):
            try:
                info = os.lstat(path)
            except OSError:
                continue
            try:
                if stat.S_ISDIR(info.st_mode):
                    os.rmdir(path)
                else:
                    os.unlink(path)
            except OSError:
                pass


def _check_destination(destination):
    if _lexists(destination):
        raise OpError("destination_exists", f"destination already exists: {destination}")


def _check_destination_permission_error(exc, destination):
    if exc.errno in _DESTINATION_PERMISSION_ERRNOS:
        parent = os.path.dirname(destination)
        raise OpError("destination_not_writable", f"cannot write to destination parent {parent}: {exc}") from exc


def _method_for(shape, support, force_method=None):
    if force_method is not None:
        if force_method not in _METHODS[shape]:
            raise OpError("bad_request", f"force_method is not valid for a {shape}: {force_method!r}")
        if force_method == "rename" and not support["exclusive_rename"]:
            raise OpError("no_publication_method", "exclusive rename is unavailable")
        if force_method == "link" and not support["hard_link"]:
            raise OpError("no_publication_method", "hard links are unavailable")
        if force_method == "park_link" and not support["same_dir_link"]:
            raise OpError("no_publication_method", "same-directory hard links are unavailable")
        if force_method == "plain_rename" and support["dir_rename_replaces_empty"]:
            raise OpError("no_publication_method", "plain rename can replace empty directories")
        return force_method
    if shape == "directory":
        if support["exclusive_rename"]:
            return "rename"
        return "reserve" if support["dir_rename_replaces_empty"] else "plain_rename"
    if support["hard_link"]:
        return "link"
    if support["exclusive_rename"]:
        return "rename"
    if support["same_dir_link"]:
        return "park_link"
    raise OpError("no_publication_method", "neither hard links nor exclusive rename are available")


def _new_intent(work_dir, attempt, destination, shape, method, stage, stage_info, manifest_digest, read_only):
    return {
        "schema": 1,
        "attempt": attempt,
        "shape": shape,
        "destination": destination,
        "method": method,
        "stage": stage,
        "stage_device": stage_info.st_dev,
        "stage_inode": stage_info.st_ino,
        "reservation": None,
        "manifest_sha256": manifest_digest,
        "read_only": bool(read_only),
        "written_at": _utc_now(),
    }


def _existing_intent(work_dir, attempt, destination, shape, stage):
    intent_path = os.path.join(work_dir, _INTENT_NAME)
    intent = _load_intent(intent_path)
    if intent is None:
        return None
    if (intent["attempt"], intent["destination"], intent["shape"], intent["stage"]) != (
        attempt,
        destination,
        shape,
        stage,
    ):
        raise OpError("publication_uncertain", "existing intent does not belong to this publication request")
    return intent


def _park_path(destination, attempt):
    return os.path.join(os.path.dirname(destination), f".hopcopy-{attempt}.park")


def _check_park_destination(destination, attempt):
    park = _park_path(destination, attempt)
    if os.path.basename(park).casefold() == os.path.basename(destination).casefold():
        raise OpError("publication_uncertain", "the park name coincides with the destination")


def _park_info(park):
    try:
        return os.lstat(park)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise OpError("publication_uncertain", f"cannot inspect park path {park}: {exc}") from exc


def _owns_stage(info, intent):
    return info is not None and _identity(info) == (intent["stage_device"], intent["stage_inode"])


def _stage_location(intent):
    if intent["method"] == "park_link":
        park = _park_path(intent["destination"], intent["attempt"])
        if _owns_stage(_park_info(park), intent):
            return park
    return intent["stage"]


def _park_stage(intent, checkpoint, simulate_fs):
    park = _park_path(intent["destination"], intent["attempt"])
    if _park_info(park) is not None:
        raise OpError("publication_uncertain", f"park path already exists: {park}")
    try:
        _rename(intent["stage"], park, simulate_fs)
    except OSError as exc:
        _check_destination_permission_error(exc, intent["destination"])
        raise OpError("publication_uncertain", f"cannot park verified stage at {park}: {exc}") from exc
    checkpoint("ep.parked")
    return park


def _remove_owned_park(intent):
    if intent["method"] != "park_link":
        return
    park = _park_path(intent["destination"], intent["attempt"])
    if _owns_stage(_park_info(park), intent):
        try:
            os.unlink(park)
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise OpError("publication_uncertain", f"cannot remove park path {park}: {exc}") from exc


def _remove_receipted_park(destination, intent, receipt):
    if receipt["method"] != "park_link":
        return
    if (
        intent is None
        or intent["method"] != "park_link"
        or intent["destination"] != destination
        or receipt["destination"] != destination
        or intent["attempt"] != receipt["attempt"]
        or (intent["stage_device"], intent["stage_inode"]) != (receipt["device"], receipt["inode"])
    ):
        raise OpError("publication_uncertain", "receipt does not match the park-link intent")
    _remove_owned_park(intent)


def _publish_existing_attempt(work_dir, intent, checkpoint, simulate_fs):
    destination = intent["destination"]
    try:
        current = os.lstat(destination)
    except FileNotFoundError:
        current = None
    except OSError as exc:
        raise OpError("publication_uncertain", f"cannot inspect destination: {exc}") from exc
    if _owns_stage(current, intent):
        receipt = _write_receipt(work_dir, intent)
        checkpoint("ep.receipt_written")
        return {"state": "published", "destination": destination, "method": intent["method"], "receipt": receipt}
    stage = _stage_location(intent)
    try:
        stage_info = os.lstat(stage)
    except FileNotFoundError:
        stage_info = None
    if not _owns_stage(stage_info, intent):
        raise OpError("publication_uncertain", "verified stage is missing or has a different identity")

    method = intent["method"]
    if current is not None:
        if method in ("rename", "reserve") and intent["shape"] == "directory" and stat.S_ISDIR(current.st_mode):
            empty = _same_empty_directory(destination)
            if empty is not None:
                # With an intent, an empty directory at the target is accepted as
                # the reservation, even if the earlier mkdir reply was lost.
                intent["method"] = "reserve"
                intent["reservation"] = {"device": empty.st_dev, "inode": empty.st_ino}
                _atomic_json(os.path.join(work_dir, _INTENT_NAME), intent)
                method = "reserve"
            else:
                raise OpError("destination_exists", f"destination is no longer an empty reservation: {destination}")
        else:
            raise OpError("destination_exists", f"destination already exists: {destination}")
    if method == "reserve":
        reservation = intent.get("reservation")
        if current is None:
            try:
                os.mkdir(destination, 0o700)
            except OSError as exc:
                _check_destination_permission_error(exc, destination)
                if exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
                    raise OpError("destination_exists", f"destination already exists: {destination}") from exc
                raise OpError("no_work_place", f"cannot reserve destination {destination}: {exc}") from exc
            checkpoint("ep.reserved")
            info = os.lstat(destination)
            intent["reservation"] = {"device": info.st_dev, "inode": info.st_ino}
            _atomic_json(os.path.join(work_dir, _INTENT_NAME), intent)
            checkpoint("ep.reservation_recorded")
            reservation = intent["reservation"]
        if reservation is None:
            info = _same_empty_directory(destination)
            if info is None:
                raise OpError("destination_exists", f"destination is not an empty reservation: {destination}")
            intent["reservation"] = {"device": info.st_dev, "inode": info.st_ino}
            _atomic_json(os.path.join(work_dir, _INTENT_NAME), intent)
            checkpoint("ep.reservation_recorded")
            reservation = intent["reservation"]
        try:
            current_info = os.lstat(destination)
        except OSError as exc:
            raise OpError("destination_exists", f"reservation disappeared before publication: {destination}") from exc
        if _identity(current_info) != (reservation["device"], reservation["inode"]):
            raise OpError("destination_exists", f"reservation changed before publication: {destination}")
        try:
            # The only replacing rename: its target is the empty directory whose
            # device and inode are recorded in this attempt's intent. The kernel
            # rejects it if the target gained any entries after our inspection.
            _rename(stage, destination, simulate_fs)
        except OSError as exc:
            if exc.errno in _DIRECTORY_CONFLICT_ERRNOS:
                raise OpError("destination_exists", f"destination is no longer empty: {destination}") from exc
            raise OpError("publication_uncertain", f"cannot publish over reservation {destination}: {exc}") from exc
    elif method == "plain_rename":
        _check_destination(destination)
        try:
            _rename(stage, destination, simulate_fs)
        except OSError as exc:
            _check_destination_permission_error(exc, destination)
            if exc.errno in _DIRECTORY_CONFLICT_ERRNOS:
                raise OpError("destination_exists", f"destination already exists: {destination}") from exc
            raise OpError("publication_uncertain", f"cannot publish {destination}: {exc}") from exc
    elif method == "rename":
        try:
            _rename_noreplace(stage, destination, simulate_fs)
        except FileExistsError as exc:
            raise OpError("destination_exists", f"destination already exists: {destination}") from exc
        except OSError as exc:
            _check_destination_permission_error(exc, destination)
            if exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
                raise OpError("destination_exists", f"destination already exists: {destination}") from exc
            if isinstance(exc, workdir.ExclusiveRenameUnsupported):
                raise OpError("no_publication_method", f"exclusive rename is unavailable: {exc}") from exc
            raise OpError("publication_uncertain", f"cannot publish {destination}: {exc}") from exc
    elif method in ("link", "park_link"):
        if method == "park_link":
            if stage == intent["stage"]:
                stage = _park_stage(intent, checkpoint, simulate_fs)
            if not _owns_stage(_park_info(stage), intent):
                raise OpError("publication_uncertain", "parked stage is missing or has a different identity")
        try:
            _link(stage, destination, simulate_fs)
        except FileExistsError as exc:
            raise OpError("destination_exists", f"destination already exists: {destination}") from exc
        except OSError as exc:
            _check_destination_permission_error(exc, destination)
            if exc.errno == errno.EEXIST:
                raise OpError("destination_exists", f"destination already exists: {destination}") from exc
            if exc.errno in HARDLINK_UNSUPPORTED_ERRNOS:
                raise OpError("no_publication_method", f"hard links are unavailable: {exc}") from exc
            raise OpError("publication_uncertain", f"cannot link {stage} to {destination}: {exc}") from exc
    else:
        raise OpError("publication_uncertain", f"unsupported publication method in intent: {method}")

    checkpoint("ep.published_unreceipted")
    receipt = _write_receipt(work_dir, intent)
    checkpoint("ep.receipt_written")
    return {"state": "published", "destination": destination, "method": intent["method"], "receipt": receipt}


def publish(
    work_dir,
    attempt,
    destination,
    shape,
    read_only=False,
    force_method=None,
    checkpoint=_noop_checkpoint,
    *,
    simulate_fs=False,
):
    """Publish the verified ``stage`` in a receiver work directory."""
    if shape not in ("directory", "file"):
        raise OpError("bad_request", "shape must be 'directory' or 'file'")
    if type(read_only) is not bool:
        raise OpError("bad_request", "read_only must be a boolean")
    work_dir = os.fspath(work_dir)
    workdir._validate_attempt(attempt)
    stage = os.path.join(work_dir, _STAGE_NAME)
    destination = os.fspath(destination)
    intent_path = os.path.join(work_dir, _INTENT_NAME)
    receipt = _load_receipt(os.path.join(work_dir, _RECEIPT_NAME))
    if receipt is not None:
        if receipt["attempt"] != attempt or receipt["destination"] != destination:
            raise OpError("publication_uncertain", "existing receipt does not belong to this publication request")
        if receipt["method"] == "park_link":
            intent = _existing_intent(work_dir, attempt, destination, shape, stage)
            _remove_receipted_park(destination, intent, receipt)
        try:
            current = os.lstat(destination)
        except FileNotFoundError:
            current = None
        if current is None or _identity(current) == (receipt["device"], receipt["inode"]):
            return {"state": "published", "destination": destination, "method": receipt["method"], "receipt": receipt}
        raise OpError("destination_exists", f"destination no longer belongs to this publication: {destination}")

    existing_intent = _existing_intent(work_dir, attempt, destination, shape, stage)
    if existing_intent is not None:
        return _publish_existing_attempt(work_dir, existing_intent, checkpoint, simulate_fs)

    stage_info = _stage_info(stage, shape)
    manifest = _manifest_for_work_dir(work_dir)
    published_manifest, _root = _prepare_stage(stage, manifest, shape, read_only)
    # Persist exactly the entries and modes that the receiver is about to publish.
    raw_manifest = _write_manifest(os.path.join(work_dir, _MANIFEST_NAME), published_manifest)
    manifest_digest = hashlib.sha256(raw_manifest).hexdigest()
    support = probe(work_dir, simulate_fs=simulate_fs)
    method = _method_for(shape, support, force_method)
    if method == "park_link":
        _check_park_destination(destination, attempt)
    _check_destination(destination)
    intent = _new_intent(
        work_dir,
        attempt,
        destination,
        shape,
        method,
        stage,
        stage_info,
        manifest_digest,
        read_only,
    )
    _atomic_json(intent_path, intent, create=True)
    checkpoint("ep.intent_written")
    return _publish_existing_attempt(work_dir, intent, checkpoint, simulate_fs)


def reconcile(work_dir, destination, abandon=False, checkpoint=_noop_checkpoint, read_only=False):
    """Settle publication from the receiver work directory's durable evidence."""
    if type(abandon) is not bool:
        raise OpError("bad_request", "abandon must be a boolean")
    if type(read_only) is not bool:
        raise OpError("bad_request", "read_only must be a boolean")
    if abandon and read_only:
        raise OpError("bad_request", "read_only reconciliation cannot abandon")
    work_dir = os.fspath(work_dir)
    destination = os.fspath(destination)
    intent = _load_intent(os.path.join(work_dir, _INTENT_NAME))
    receipt = _load_receipt(os.path.join(work_dir, _RECEIPT_NAME))
    current, destination_now = _destination_state(destination, intent, receipt)

    def answer(state, detail, **extra):
        result = {"state": state, "detail": detail, "destination_now": destination_now}
        result.update(extra)
        return result

    if receipt is not None:
        if not read_only:
            try:
                _remove_receipted_park(destination, intent, receipt)
                if destination_now == "ours":
                    _repair_published_root_mode(work_dir, destination, current, receipt)
            except OpError as exc:
                return answer("uncertain", exc.message, receipt=receipt)
        if destination_now in ("ours", "absent"):
            return answer("published", "the receipt confirms publication", receipt=receipt)
        return answer("uncertain", "a receipt exists but the destination identity differs", receipt=receipt)
    if intent is None:
        return answer("not_published", "no publication intent is recorded")
    if intent["destination"] != destination:
        return answer("uncertain", "the intent belongs to a different destination")
    if current is _DESTINATION_UNREADABLE:
        return answer("uncertain", "the destination cannot be inspected")
    if _owns_stage(current, intent):
        try:
            receipt = None if read_only else _write_receipt(work_dir, intent)
        except OpError as exc:
            return answer("uncertain", exc.message)
        destination_now = "ours"
        if not read_only:
            checkpoint("ep.receipt_written")
        return answer(
            "published",
            "the destination is the verified stage; the missing receipt can be restored",
            **({} if receipt is None else {"receipt": receipt}),
        )
    if abandon and intent["method"] == "park_link":
        park = _park_path(destination, intent["attempt"])
        try:
            _remove_owned_park(intent)
            if _park_info(park) is not None:
                try:
                    stage_info = os.lstat(intent["stage"])
                except OSError:
                    stage_info = None
                if not _owns_stage(stage_info, intent):
                    return answer("uncertain", f"cannot establish ownership of park path {park}")
        except OpError as exc:
            return answer("uncertain", exc.message)
        return answer("not_published", "the destination does not contain this attempt's verified file")
    if current is None:
        return answer("not_published", "the destination is absent")

    reservation = intent.get("reservation")
    if reservation is not None:
        identity = (reservation["device"], reservation["inode"])
        empty = _same_empty_directory(destination, identity)
        if empty is not None:
            if abandon:
                try:
                    os.rmdir(destination)
                except OSError as exc:
                    return answer("uncertain", f"the recorded empty reservation could not be removed: {exc}")
                destination_now = "absent"
                return answer("not_published", "the recorded empty reservation was removed")
            return answer("not_published", "the recorded empty reservation is still present")

    try:
        stage_path = _stage_location(intent)
        stage_info = os.lstat(stage_path)
    except OpError as exc:
        return answer("uncertain", exc.message)
    except OSError:
        stage_info = None
    if (
        intent["method"] not in ("plain_rename", "park_link")
        and reservation is None
        and _same_empty_directory(destination) is not None
    ):
        return answer("not_published", "an empty directory may be a reservation", reservation_candidate=True)
    if _owns_stage(stage_info, intent):
        if abandon and intent["method"] == "plain_rename":
            return answer("not_published", "this attempt's verified directory is still at the stage path")
        return answer(
            "conflict",
            "the destination exists while this attempt's verified stage is still present",
            stage=stage_path,
        )
    return answer("uncertain", "the destination cannot be shown to be this attempt's publication")


def compare_existing(destination, manifest, read_only=False):
    """Compare an existing path with a source manifest using one hash-only pass."""
    if type(read_only) is not bool:
        raise OpError("bad_request", "read_only must be a boolean")
    expected = _published_manifest(_manifest_argument(manifest), read_only)
    expected_digest = manifest_sha256(expected)
    destination = os.fspath(destination)
    try:
        info = os.lstat(destination)
    except FileNotFoundError:
        return {
            "same": False,
            "differences": [{"path": entry["path"], "kind": "missing"} for entry in expected["entries"]],
            "manifest_sha256": expected_digest,
        }
    except OSError as exc:
        raise OpError("check_failed", f"cannot inspect existing destination {destination}: {exc}") from exc
    if stat.S_ISLNK(info.st_mode):
        observed = {"schema": 1, "entries": [{"path": ".", "type": "symlink", "target": os.readlink(destination)}]}
    elif stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode):
        observed = archive.build_manifest(destination)["manifest"]
    else:
        observed = {"schema": 1, "entries": [{"path": ".", "type": "special"}]}

    expected_by_path = {entry["path"]: entry for entry in expected["entries"]}
    observed_by_path = {entry["path"]: entry for entry in observed["entries"]}
    differences = []
    for path in sorted(set(expected_by_path) | set(observed_by_path), key=canonical_path_key):
        left = expected_by_path.get(path)
        right = observed_by_path.get(path)
        if left is None:
            differences.append({"path": path, "kind": "extra"})
        elif right is None:
            differences.append({"path": path, "kind": "missing"})
        elif left["type"] != right["type"]:
            differences.append({"path": path, "kind": "type"})
        elif left["type"] in ("file", "directory") and left["mode"] != right["mode"]:
            differences.append({"path": path, "kind": "mode"})
        elif left["type"] == "file":
            if left["size"] != right["size"]:
                differences.append({"path": path, "kind": "size"})
            elif left["sha256"] != right["sha256"]:
                differences.append({"path": path, "kind": "content"})
        elif left["type"] == "symlink" and left["target"] != right["target"]:
            differences.append({"path": path, "kind": "target"})
    return {"same": not differences, "differences": differences, "manifest_sha256": expected_digest}


def read_published_manifest(work_dir):
    """Read the canonical manifest saved beside the publication intent."""
    manifest = _manifest_for_work_dir(os.fspath(work_dir))
    raw = canonical_json(manifest)
    return {"manifest": manifest, "manifest_sha256": hashlib.sha256(raw).hexdigest()}


def _arguments(args, required, optional=()):
    if not isinstance(args, dict):
        raise OpError("bad_request", "operation arguments must be an object")
    missing = set(required) - set(args)
    extra = set(args) - set(required) - set(optional)
    if missing or extra:
        parts = []
        if missing:
            parts.append("missing arguments: " + ", ".join(sorted(missing)))
        if extra:
            parts.append("unexpected arguments: " + ", ".join(sorted(extra)))
        raise OpError("bad_request", "; ".join(parts))
    return args


def _publish_probe_op(args, ctx):
    args = _arguments(args, ("work_dir",))
    with workdir.operation_lock(args["work_dir"]):
        return probe(args["work_dir"], simulate_fs=_simulate_fs(ctx))


def _publish_op(args, ctx):
    args = _arguments(args, ("work_dir", "attempt", "destination", "shape", "read_only", "force_method"))
    method = args["force_method"]
    test = getattr(ctx, "hello", {}).get("test", {})
    if method is None and isinstance(test, dict):
        method = test.get("publish_method")
    with workdir.operation_lock(args["work_dir"]):
        return publish(
            args["work_dir"],
            args["attempt"],
            args["destination"],
            args["shape"],
            args["read_only"],
            method,
            checkpoint=ctx.checkpoint,
            simulate_fs=_simulate_fs(ctx),
        )


def _reconcile_op(args, ctx):
    args = _arguments(args, ("work_dir", "destination", "abandon"), ("read_only",))
    if args.get("read_only", False):
        return reconcile(args["work_dir"], args["destination"], args["abandon"], read_only=True)
    with workdir.operation_lock(args["work_dir"]):
        return reconcile(args["work_dir"], args["destination"], args["abandon"], checkpoint=ctx.checkpoint)


def _compare_existing_op(args, ctx):
    args = _arguments(args, ("destination", "manifest", "read_only"))
    return compare_existing(args["destination"], args["manifest"], args["read_only"])


def _read_published_manifest_op(args, ctx):
    args = _arguments(args, ("work_dir",))
    with workdir.operation_lock(args["work_dir"]):
        return read_published_manifest(args["work_dir"])


OPS = {
    "publish_probe": _publish_probe_op,
    "publish": _publish_op,
    "reconcile": _reconcile_op,
    "compare_existing": _compare_existing_op,
    "read_published_manifest": _read_published_manifest_op,
}
