# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Streaming archive creation, verification and private extraction."""

import errno
import hashlib
import os
import stat
import tarfile
from contextlib import contextmanager

from .manifest import (
    MAX_MANIFEST_BYTES,
    MODE_MASK,
    _normalise_selection_details,
    canonical_json,
    canonical_path_key,
    manifest_sha256,
    parse_manifest,
)
from .server import OpError

CHUNK_SIZE = 1024 * 1024
PAYLOAD_ROOT = "payload"
MANIFEST_NAME = "hopcopy/manifest.json"
_DIRECTORY_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
_READ_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)


def _noop_checkpoint(_name):
    return None


class _StreamReadError(Exception):
    """An I/O failure while consuming an incoming data stream."""


def _fingerprint(info):
    return (
        stat.S_IFMT(info.st_mode),
        info.st_mode & MODE_MASK,
        info.st_size,
        getattr(info, "st_mtime_ns", int(info.st_mtime * 1000000000)),
        getattr(info, "st_ctime_ns", int(info.st_ctime * 1000000000)),
        info.st_dev,
        info.st_ino,
    )


def _source_changed(path, cause=None):
    message = f"source changed or vanished while packing: {path}"
    if cause is None:
        raise OpError("source_changed", message)
    raise OpError("source_changed", message) from cause


def _stat_at(parent_fd, name, path):
    try:
        return os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError as exc:
        if isinstance(exc, FileNotFoundError) or exc.errno in (getattr(os, "ENOENT", 2), getattr(os, "ENOTDIR", 20)):
            _source_changed(path, exc)
        raise


class _HashingReader:
    """Read through a stream once while counting and hashing the bytes."""

    def __init__(self, stream, wrap_read_errors=False, progress=None):
        self.stream = stream
        self.wrap_read_errors = wrap_read_errors
        self.progress = progress
        self.digest = hashlib.sha256()
        self.size = 0
        self.trailer_offset = None
        self.trailer_bytes = 0
        self.nonzero_trailer = False
        self._tail = b""
        self._tail_start = 0

    def read(self, size=-1):
        if size is None or size < 0:
            size = CHUNK_SIZE
        try:
            block = self.stream.read(size)
        except OSError as exc:
            if self.wrap_read_errors:
                raise _StreamReadError(str(exc)) from exc
            raise
        if block is None:
            block = b""
        if not isinstance(block, bytes):
            if self.wrap_read_errors:
                raise _StreamReadError("binary input stream returned non-bytes")
            raise TypeError("binary input stream returned non-bytes")
        start = self.size
        self.digest.update(block)
        self.size += len(block)
        if block and self.progress is not None:
            self.progress(self.size)
        if self.trailer_offset is not None and start + len(block) > self.trailer_offset:
            trailer_start = max(0, self.trailer_offset - start)
            trailer = block[trailer_start:]
            self.trailer_bytes += len(trailer)
            if any(trailer):
                self.nonzero_trailer = True
        if block:
            self._tail = (self._tail + block)[-65536:]
            self._tail_start = self.size - len(self._tail)
        return block

    def set_trailer_offset(self, offset):
        self.trailer_offset = offset
        self.trailer_bytes = max(0, self.size - offset)
        if self.trailer_bytes:
            if offset < self._tail_start:
                self.nonzero_trailer = True
            else:
                trailer = self._tail[offset - self._tail_start :]
                if len(trailer) != self.trailer_bytes or any(trailer):
                    self.nonzero_trailer = True

    def close(self):
        self.stream.close()


class _HashingWriter:
    """Write completely to an output while hashing the archive bytes."""

    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()
        self.size = 0

    def write(self, value):
        view = memoryview(value)
        written = 0
        while written < len(view):
            count = self.stream.write(view[written:])
            if count is None or count <= 0:
                raise OSError("output stream did not accept archive bytes")
            part = view[written : written + count]
            self.digest.update(part)
            self.size += count
            written += count
        return written

    def flush(self):
        flush = getattr(self.stream, "flush", None)
        if flush is not None:
            flush()


@contextmanager
def _output_stream(out):
    if hasattr(out, "write"):
        yield out
    else:
        stream = open(os.fspath(out), "wb")
        try:
            yield stream
        finally:
            stream.close()


@contextmanager
def _input_stream(inp, wrap_open_errors=False):
    if hasattr(inp, "read"):
        yield inp
    else:
        try:
            stream = open(os.fspath(inp), "rb")
        except OSError as exc:
            if wrap_open_errors:
                raise _StreamReadError(str(exc)) from exc
            raise
        try:
            yield stream
        finally:
            stream.close()


def _stage_os_error(exc, stage):
    if exc.errno in (errno.ENOSPC, getattr(errno, "EDQUOT", -1)):
        raise OpError("no_space", f"not enough space writing stage {stage}: {exc}") from exc
    raise exc


def _write_stage_bytes(output, block):
    view = memoryview(block)
    written = 0
    while written < len(view):
        count = output.write(view[written:])
        if count is None or count <= 0:
            raise OSError(errno.EIO, "stage write made no progress")
        written += count
    output.flush()


def _write_stage_block(output, block, stage):
    try:
        _write_stage_bytes(output, block)
    except OSError as exc:
        _stage_os_error(exc, stage)


def _tar_info(name, kind, mode, size=0, linkname=""):
    info = tarfile.TarInfo(name)
    info.type = kind
    info.mode = mode & MODE_MASK
    info.size = size
    info.linkname = linkname
    info.mtime = 0
    info.uid = 0
    info.gid = 0
    info.uname = ""
    info.gname = ""
    return info


def _validate_component(component, path):
    if not component or component in (".", "..") or "/" in component or "\0" in component:
        raise OpError("archive_invalid", f"non-canonical source path: {path}")
    try:
        component.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise OpError("archive_invalid", f"source path is not valid UTF-8: {path}") from exc


def _same_fingerprint(left, right):
    return _fingerprint(left) == _fingerprint(right)


def _check_selection_exists(root_path, selected_paths):
    for relative in selected_paths or ():
        current = root_path
        parts = relative.split("/")
        exists = True
        for index, component in enumerate(parts):
            current = os.path.join(current, component)
            try:
                info = os.lstat(current)
            except FileNotFoundError:
                exists = False
                break
            if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
                exists = False
                break
        if not exists:
            raise OpError("selection_missing", f"selected path does not exist: {relative}")


def _reject_output_inside_source(root_path, out):
    if hasattr(out, "write"):
        return
    output_path = os.path.realpath(os.fspath(out))
    root_real = os.path.realpath(root_path)
    try:
        inside = os.path.commonpath((root_real, output_path)) == root_real
    except ValueError:
        inside = False
    if inside:
        raise OpError("unsupported_source", f"archive output would write inside the source: {output_path}")


def _scan_for_regular_file(directory_fd, relative, include_all, selected, ancestors, directory_states):
    before = os.fstat(directory_fd)
    directory_states[relative or "."] = before
    try:
        names = os.listdir(directory_fd)
    except OSError as exc:
        _source_changed(relative or ".", exc)
    found = False
    for name in names:
        path = name if not relative else relative + "/" + name
        include = include_all or path in selected or path in ancestors
        if not include:
            continue
        try:
            info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
        except OSError as exc:
            _source_changed(path, exc)
        if stat.S_ISREG(info.st_mode):
            found = True
            break
        if stat.S_ISDIR(info.st_mode):
            try:
                child_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=directory_fd)
            except OSError as exc:
                _source_changed(path, exc)
            try:
                opened = os.fstat(child_fd)
                if not _same_fingerprint(info, opened):
                    _source_changed(path)
                child_whole = include_all or path in selected
                found = _scan_for_regular_file(child_fd, path, child_whole, selected, ancestors, directory_states)
            finally:
                os.close(child_fd)
            if found:
                break
    if not _same_fingerprint(before, os.fstat(directory_fd)):
        _source_changed(relative or ".")
    return found


def _walk_directory(source_root, archive, selection=None, checkpoint=_noop_checkpoint, progress=None, bytes_total=None):
    """Build one directory manifest, optionally writing its archive members."""
    root_path = os.fspath(source_root)
    try:
        root_lstat = os.lstat(root_path)
    except OSError as exc:
        _source_changed(root_path, exc)
    if not stat.S_ISDIR(root_lstat.st_mode):
        raise OpError("unsupported_source", f"source root is not a directory: {root_path}")
    normalized, requested = _normalise_selection_details(selection)
    _check_selection_exists(root_path, requested)

    open_flags = _DIRECTORY_FLAGS
    try:
        root_fd = os.open(root_path, open_flags)
    except OSError as exc:
        _source_changed(root_path, exc)
    try:
        root_info = os.fstat(root_fd)
        if not stat.S_ISDIR(root_info.st_mode) or not _same_fingerprint(root_lstat, root_info):
            _source_changed(root_path)
        root_mode = root_info.st_mode & MODE_MASK
        entries = [{"path": ".", "type": "directory", "mode": root_mode}]
        states = {".": root_info}
        selected_set = None if normalized is None else set(normalized)
        requested_set = set(requested or ())
        ancestors = set()
        if selected_set is not None:
            for chosen in selected_set:
                pieces = chosen.split("/")
                ancestors.update("/".join(pieces[:index]) for index in range(1, len(pieces)))
        scan_directory_states = {}
        has_regular_file = _scan_for_regular_file(
            root_fd, "", selected_set is None, selected_set or set(), ancestors, scan_directory_states
        )
        found = set()
        total_bytes = 0
        progress_base = 0
        files = 0
        checkpoint_done = [False]

        def emit_file(parent_fd, name, relative, before):
            nonlocal total_bytes, files, progress_base
            try:
                descriptor = os.open(name, _READ_FLAGS, dir_fd=parent_fd)
            except OSError as exc:
                _source_changed(relative, exc)
            try:
                opened = os.fstat(descriptor)
                if not stat.S_ISREG(opened.st_mode) or not _same_fingerprint(before, opened):
                    _source_changed(relative)
                reader = _HashingReader(
                    os.fdopen(os.dup(descriptor), "rb"),
                    progress=None if progress is None else lambda done: progress(progress_base + done, bytes_total),
                )
                try:
                    if archive is None:
                        while reader.read(CHUNK_SIZE):
                            pass
                    else:
                        archive.addfile(
                            _tar_info(
                                f"{PAYLOAD_ROOT}/{relative}",
                                tarfile.REGTYPE,
                                opened.st_mode & MODE_MASK,
                                opened.st_size,
                            ),
                            reader,
                        )
                except OSError as exc:
                    _source_changed(relative, exc)
                finally:
                    reader.close()
                after_fd = os.fstat(descriptor)
                after_path = _stat_at(parent_fd, name, relative)
                if (
                    not _same_fingerprint(opened, after_fd)
                    or not _same_fingerprint(opened, after_path)
                    or reader.size != opened.st_size
                ):
                    _source_changed(relative)
                entries.append(
                    {
                        "path": relative,
                        "type": "file",
                        "mode": opened.st_mode & MODE_MASK,
                        "size": reader.size,
                        "sha256": reader.digest.hexdigest(),
                    }
                )
                total_bytes += reader.size
                progress_base += reader.size
                files += 1
            finally:
                os.close(descriptor)

        def visit(directory_fd, relative, include_all):
            nonlocal total_bytes, files
            before = os.fstat(directory_fd)
            scan_before = scan_directory_states.get(relative or ".")
            if scan_before is not None and not _same_fingerprint(scan_before, before):
                _source_changed(relative or root_path)
            try:
                names = os.listdir(directory_fd)
            except OSError as exc:
                _source_changed(relative or root_path, exc)
            try:
                names.sort(key=lambda value: value.encode("utf-8", errors="strict"))
            except UnicodeEncodeError as exc:
                raise OpError(
                    "unsupported_source", f"source contains a non-UTF-8 path under {relative or root_path}"
                ) from exc
            for name in names:
                path = name if not relative else relative + "/" + name
                _validate_component(name, path)
                include = include_all
                child_whole = include_all
                if not include_all:
                    if path in selected_set:
                        include = True
                        child_whole = True
                    elif path in ancestors:
                        include = True
                        child_whole = False
                if not include:
                    continue
                try:
                    info = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
                except OSError as exc:
                    _source_changed(path, exc)
                if path in requested_set:
                    found.add(path)
                mode = info.st_mode & MODE_MASK
                archive_name = f"{PAYLOAD_ROOT}/{path}"
                if stat.S_ISDIR(info.st_mode):
                    try:
                        child_fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=directory_fd)
                    except OSError as exc:
                        _source_changed(path, exc)
                    try:
                        opened = os.fstat(child_fd)
                        if not stat.S_ISDIR(opened.st_mode) or not _same_fingerprint(info, opened):
                            _source_changed(path)
                        states[path] = opened
                        entries.append({"path": path, "type": "directory", "mode": mode})
                        if archive is not None:
                            archive.addfile(_tar_info(archive_name, tarfile.DIRTYPE, mode))
                        if not has_regular_file and not checkpoint_done[0]:
                            checkpoint("ep.pack_partial")
                            checkpoint_done[0] = True
                        visit(child_fd, path, child_whole)
                        after_fd = os.fstat(child_fd)
                        after_path = _stat_at(directory_fd, name, path)
                        if not _same_fingerprint(opened, after_fd) or not _same_fingerprint(opened, after_path):
                            _source_changed(path)
                    finally:
                        os.close(child_fd)
                elif stat.S_ISREG(info.st_mode):
                    if not child_whole and path in ancestors:
                        raise OpError(
                            "selection_missing", f"selected path is below a non-directory source path: {path}"
                        )
                    emit_file(directory_fd, name, path, info)
                    states[path] = info
                    if has_regular_file and not checkpoint_done[0]:
                        checkpoint("ep.pack_partial")
                        checkpoint_done[0] = True
                elif stat.S_ISLNK(info.st_mode):
                    if not child_whole and path in ancestors:
                        raise OpError(
                            "selection_missing", f"selected path is below a non-directory source path: {path}"
                        )
                    try:
                        target = os.readlink(name, dir_fd=directory_fd)
                        after_path = _stat_at(directory_fd, name, path)
                    except OSError as exc:
                        _source_changed(path, exc)
                    if not _same_fingerprint(info, after_path):
                        _source_changed(path)
                    if "\0" in target:
                        raise OpError("unsupported_source", f"source symlink has an invalid target: {path}")
                    try:
                        target.encode("utf-8", errors="strict")
                    except UnicodeEncodeError as exc:
                        raise OpError(
                            "unsupported_source", f"source symlink target is not valid UTF-8: {path}"
                        ) from exc
                    if archive is not None:
                        archive.addfile(_tar_info(archive_name, tarfile.SYMTYPE, 0o777, linkname=target))
                    states[path] = info
                    entries.append({"path": path, "type": "symlink", "target": target})
                    if not has_regular_file and not checkpoint_done[0]:
                        checkpoint("ep.pack_partial")
                        checkpoint_done[0] = True
                else:
                    raise OpError("unsupported_source", f"unsupported special source entry: {path}")
            after = os.fstat(directory_fd)
            if not _same_fingerprint(before, after):
                _source_changed(relative or root_path)

        if archive is not None:
            archive.addfile(_tar_info(PAYLOAD_ROOT, tarfile.DIRTYPE, root_mode))
        visit(root_fd, "", selected_set is None)
        missing = requested_set - found
        if missing:
            # A path present at preflight but absent during the walk changed mid-pack.
            missing_path = sorted(missing, key=canonical_path_key)[0]
            raise OpError("source_changed", f"selected source path changed or vanished while packing: {missing_path}")
        for relative, before in states.items():
            path = root_path if relative == "." else os.path.join(root_path, *relative.split("/"))
            try:
                after = os.lstat(path)
            except OSError as exc:
                _source_changed(path, exc)
            if not _same_fingerprint(before, after):
                _source_changed(path)
        entries.sort(key=lambda entry: canonical_path_key(entry["path"]))
        document = {"schema": 1, "entries": entries}
        if archive is not None:
            raw_manifest = canonical_json(document)
            archive.addfile(
                _tar_info(MANIFEST_NAME, tarfile.REGTYPE, 0o600, len(raw_manifest)),
                _BytesReader(raw_manifest),
            )
        return {
            "manifest": document,
            "manifest_sha256": manifest_sha256(document),
            "bytes": total_bytes,
            "files": files,
        }
    finally:
        os.close(root_fd)


def build_manifest(source_root, selection=None):
    """Hash one file or directory tree in one pass, using pack's source checks."""
    root_path = os.fspath(source_root)
    try:
        root_info = os.lstat(root_path)
    except OSError as exc:
        _source_changed(root_path, exc)
    if stat.S_ISDIR(root_info.st_mode):
        return _walk_directory(root_path, None, selection=selection)
    if selection is not None:
        normalized, requested = _normalise_selection_details(selection)
        if normalized or requested:
            raise OpError("selection_invalid", "a selection can only be used with a directory source")
    return _hash_single_file(root_path, source_read_errors=True)


def _hash_single_file(
    source_path, output=None, source_read_errors=False, checkpoint=_noop_checkpoint, progress=None, bytes_total=None
):
    """Hash one regular file, optionally streaming the same bytes to an output."""
    source_path = os.fspath(source_path)
    try:
        before = os.lstat(source_path)
    except OSError as exc:
        _source_changed(source_path, exc)
    if not stat.S_ISREG(before.st_mode):
        raise OpError("unsupported_source", f"single-file source is not a regular file: {source_path}")
    if output is not None:
        _reject_output_inside_source(source_path, output)
    try:
        descriptor = os.open(source_path, _READ_FLAGS)
    except OSError as exc:
        _source_changed(source_path, exc)
    try:
        opened = os.fstat(descriptor)
        if not stat.S_ISREG(opened.st_mode) or not _same_fingerprint(before, opened):
            _source_changed(source_path)
        reader = _HashingReader(
            os.fdopen(os.dup(descriptor), "rb"),
            progress=None if progress is None else lambda done: progress(done, bytes_total),
        )
        writer = None
        try:
            if output is not None:
                with _output_stream(output) as output_stream:
                    writer = _HashingWriter(output_stream)
                    while True:
                        try:
                            block = reader.read(CHUNK_SIZE)
                        except OSError as exc:
                            if source_read_errors:
                                _source_changed(source_path, exc)
                            raise
                        if not block:
                            break
                        writer.write(block)
                        if reader.size < opened.st_size:
                            checkpoint("ep.pack_partial")
                    writer.flush()
            else:
                while True:
                    try:
                        block = reader.read(CHUNK_SIZE)
                    except OSError as exc:
                        if source_read_errors:
                            _source_changed(source_path, exc)
                        raise
                    if not block:
                        break
        finally:
            reader.close()
        after_fd = os.fstat(descriptor)
        try:
            after_path = os.lstat(source_path)
        except OSError as exc:
            _source_changed(source_path, exc)
        if (
            not _same_fingerprint(opened, after_fd)
            or not _same_fingerprint(opened, after_path)
            or reader.size != opened.st_size
        ):
            _source_changed(source_path)
        entry = {
            "path": ".",
            "type": "file",
            "mode": opened.st_mode & MODE_MASK,
            "size": reader.size,
            "sha256": reader.digest.hexdigest(),
        }
        document = {"schema": 1, "entries": [entry]}
        result = {
            "manifest": document,
            "manifest_sha256": manifest_sha256(document),
            "bytes": reader.size,
            "files": 1,
        }
        if writer is not None:
            result["archive_sha256"] = writer.digest.hexdigest()
        return result
    finally:
        os.close(descriptor)


def pack(source_root, out, selection=None, checkpoint=_noop_checkpoint, progress=None, bytes_total=None):
    """Stream a directory tree as a deterministic PAX tar and its manifest."""
    root_path = os.fspath(source_root)
    _reject_output_inside_source(root_path, out)
    with _output_stream(out) as output:
        hashing_output = _HashingWriter(output)
        with tarfile.open(fileobj=hashing_output, mode="w|", format=tarfile.PAX_FORMAT) as archive:
            result = _walk_directory(
                root_path,
                archive,
                selection=selection,
                checkpoint=checkpoint,
                progress=progress,
                bytes_total=bytes_total,
            )
        hashing_output.flush()
    result["archive_sha256"] = hashing_output.digest.hexdigest()
    return result


class _BytesReader:
    def __init__(self, value):
        self.value = value
        self.offset = 0

    def read(self, size=-1):
        if size is None or size < 0:
            size = len(self.value) - self.offset
        end = min(len(self.value), self.offset + size)
        result = self.value[self.offset : end]
        self.offset = end
        return result


def send_file(path, out, checkpoint=_noop_checkpoint, progress=None, bytes_total=None):
    """Stream one regular file without adding a tar container."""
    return _hash_single_file(path, output=out, checkpoint=checkpoint, progress=progress, bytes_total=bytes_total)


def _archive_invalid(message, cause=None):
    if cause is None:
        raise OpError("archive_invalid", message)
    raise OpError("archive_invalid", message) from cause


def _verification_mismatch(message):
    raise OpError("verification_mismatch", message)


def _member_path(member):
    name = member.name
    if not isinstance(name, str) or "\0" in name or name.startswith("/"):
        _archive_invalid(f"unsafe archive member path: {name!r}")
    if name == PAYLOAD_ROOT:
        return "."
    prefix = PAYLOAD_ROOT + "/"
    if not name.startswith(prefix):
        _archive_invalid(f"archive member is outside payload: {name!r}")
    relative = name[len(prefix) :]
    if not relative or relative.endswith("/"):
        _archive_invalid(f"non-canonical archive member path: {name!r}")
    try:
        parts = relative.split("/")
        if any(not part or part in (".", "..") or "\0" in part for part in parts):
            _archive_invalid(f"non-canonical archive member path: {name!r}")
        for part in parts:
            part.encode("utf-8", errors="strict")
    except UnicodeEncodeError as exc:
        raise OpError("archive_invalid", f"archive member path is not valid UTF-8: {name!r}") from exc
    return relative


def _check_member_metadata(member, path):
    if member.mode < 0 or member.mode & ~MODE_MASK:
        _archive_invalid(f"archive member has unsupported permission bits: {path}")
    if member.uid != 0 or member.gid != 0 or member.uname != "" or member.gname != "":
        _archive_invalid(f"archive member owner metadata is not zeroed: {path}")
    if getattr(member, "sparse", None) is not None or any(
        key.startswith("GNU.sparse") for key in getattr(member, "pax_headers", {})
    ):
        _archive_invalid(f"sparse archive members are not supported: {path}")
    if member.islnk():
        _archive_invalid(f"hard links are not supported: {path}")


def _open_stage_dir(stage_fd, relative):
    current = os.dup(stage_fd)
    if relative in ("", "."):
        return current
    try:
        for component in relative.split("/"):
            next_fd = os.open(component, _DIRECTORY_FLAGS, dir_fd=current)
            os.close(current)
            current = next_fd
        return current
    except BaseException:
        os.close(current)
        raise


def _parent_and_name(stage_fd, relative):
    if relative == ".":
        return os.dup(stage_fd), "."
    parent, _, name = relative.rpartition("/")
    return _open_stage_dir(stage_fd, parent or "."), name


def _write_file_member(archive, member, stage_fd, relative, stage_path, progress=None):
    parent_fd, name = _parent_and_name(stage_fd, relative)
    descriptor = None
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        try:
            descriptor = os.open(name, flags, 0o600, dir_fd=parent_fd)
            os.fchmod(descriptor, 0o600)
        except OSError as exc:
            _stage_os_error(exc, stage_path)
        try:
            stream = archive.extractfile(member)
        except (tarfile.TarError, EOFError, _StreamReadError, OSError) as exc:
            _archive_invalid(f"cannot read archived file: {relative}", exc)
        if stream is None:
            _archive_invalid(f"cannot read archived file: {relative}")
        digest = hashlib.sha256()
        count = 0
        with stream, os.fdopen(descriptor, "wb") as output:
            descriptor = None
            while count < member.size:
                try:
                    block = stream.read(min(CHUNK_SIZE, member.size - count))
                except (tarfile.TarError, EOFError, _StreamReadError, OSError) as exc:
                    _archive_invalid(f"could not read archived file data: {relative}", exc)
                if not block:
                    _archive_invalid(f"truncated archived file data: {relative}")
                _write_stage_block(output, block, stage_path)
                digest.update(block)
                count += len(block)
                if progress is not None:
                    progress(count)
        return {"path": relative, "type": "file", "mode": member.mode, "size": count, "sha256": digest.hexdigest()}
    finally:
        if descriptor is not None:
            os.close(descriptor)
        os.close(parent_fd)


def _set_file_mode(stage_fd, relative, mode, stage_path):
    parent_fd, name = _parent_and_name(stage_fd, relative)
    try:
        try:
            descriptor = os.open(name, _READ_FLAGS, dir_fd=parent_fd)
        except OSError as exc:
            _stage_os_error(exc, stage_path)
        try:
            try:
                os.fchmod(descriptor, mode)
            except OSError as exc:
                _stage_os_error(exc, stage_path)
        finally:
            os.close(descriptor)
    finally:
        os.close(parent_fd)


def _create_symlink(stage_fd, relative, target, stage_path):
    parent_fd, name = _parent_and_name(stage_fd, relative)
    try:
        try:
            os.symlink(target, name, dir_fd=parent_fd)
        except OSError as exc:
            _stage_os_error(exc, stage_path)
    finally:
        os.close(parent_fd)


def _make_directory(stage_fd, relative, stage_path):
    parent_fd, name = _parent_and_name(stage_fd, relative)
    try:
        try:
            os.mkdir(name, 0o700, dir_fd=parent_fd)
            os.chmod(name, 0o700, dir_fd=parent_fd, follow_symlinks=False)
            descriptor = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
        except OSError as exc:
            _stage_os_error(exc, stage_path)
        try:
            try:
                os.fchmod(descriptor, 0o700)
            except OSError as exc:
                _stage_os_error(exc, stage_path)
        finally:
            os.close(descriptor)
    finally:
        os.close(parent_fd)


def _set_directory_mode(stage_fd, relative, mode, stage_path):
    if relative == ".":
        try:
            os.fchmod(stage_fd, mode)
        except OSError as exc:
            _stage_os_error(exc, stage_path)
        return
    parent_fd, name = _parent_and_name(stage_fd, relative)
    try:
        try:
            descriptor = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
        except OSError as exc:
            _stage_os_error(exc, stage_path)
        try:
            try:
                os.fchmod(descriptor, mode)
            except OSError as exc:
                _stage_os_error(exc, stage_path)
        finally:
            os.close(descriptor)
    finally:
        os.close(parent_fd)


def unpack(inp, stage, checkpoint=_noop_checkpoint, progress=None, bytes_total=None):
    """Read one PAX stream and extract a verified tree into a private stage."""
    stage_path = os.fspath(stage)
    try:
        os.mkdir(stage_path, 0o700)
    except FileExistsError as exc:
        raise OpError("bad_request", f"stage path already exists: {stage_path}") from exc
    except OSError as exc:
        _stage_os_error(exc, stage_path)
    try:
        os.chmod(stage_path, 0o700, follow_symlinks=False)
        stage_fd = os.open(stage_path, _DIRECTORY_FLAGS)
    except OSError as exc:
        _stage_os_error(exc, stage_path)
    reader = None
    try:
        with _input_stream(inp, wrap_open_errors=True) as source:
            reader = _HashingReader(source, wrap_read_errors=True)
            extracted = []
            directories = []
            directory_set = set()
            directory_modes = {}
            files = []
            symlinks = []
            seen = set()
            previous_key = None
            root_seen = False
            manifest_seen = False
            manifest_document = None
            payload_bytes = 0
            file_count = 0
            checkpoint_done = False
            try:
                archive = tarfile.open(
                    fileobj=reader, mode="r|", format=tarfile.PAX_FORMAT, encoding="utf-8", errors="strict"
                )
                try:
                    for member in archive:
                        if manifest_seen:
                            _archive_invalid(f"member follows the manifest: {member.name}")
                        name = member.name
                        if name == MANIFEST_NAME:
                            if not root_seen:
                                _archive_invalid(f"manifest appeared before payload root: {name}")
                            _check_member_metadata(member, name)
                            if (
                                not member.isreg()
                                or member.size < 0
                                or member.size > MAX_MANIFEST_BYTES
                                or member.mode != 0o600
                            ):
                                _archive_invalid(f"manifest member is not a bounded mode-0600 regular file: {name}")
                            reader.set_trailer_offset(member.offset_data + ((member.size + 511) // 512) * 512)
                            stream = archive.extractfile(member)
                            if stream is None:
                                _archive_invalid(f"cannot read manifest member: {name}")
                            try:
                                raw_manifest = stream.read(MAX_MANIFEST_BYTES + 1)
                            finally:
                                stream.close()
                            if len(raw_manifest) != member.size:
                                _archive_invalid(f"manifest member is truncated: {name}")
                            try:
                                manifest_document = parse_manifest(raw_manifest)
                            except OpError as exc:
                                _archive_invalid(f"invalid manifest member {name}: {exc.message}", exc)
                            if raw_manifest != canonical_json(manifest_document):
                                _archive_invalid(f"manifest member is not canonical JSON: {name}")
                            manifest_seen = True
                            continue

                        relative = _member_path(member)
                        if relative == ".":
                            if root_seen or extracted:
                                _archive_invalid(f"payload root is duplicated or out of order: {PAYLOAD_ROOT}")
                            if not member.isdir() or member.size != 0:
                                _archive_invalid(f"payload root is not a directory: {PAYLOAD_ROOT}")
                            root_seen = True
                            path_key = ()
                        else:
                            if not root_seen:
                                _archive_invalid(f"payload member precedes its root: {relative}")
                            path_key = canonical_path_key(relative)
                        if relative in seen:
                            _archive_invalid(f"duplicate archive member path: {relative}")
                        if previous_key is not None and path_key <= previous_key:
                            _archive_invalid(f"archive members are not in canonical order at {relative}")
                        previous_key = path_key
                        seen.add(relative)
                        _check_member_metadata(member, relative)

                        if relative != ".":
                            parent = relative.rpartition("/")[0] or "."
                            if parent not in directory_set:
                                _archive_invalid(f"archive member has a missing or non-directory parent: {relative}")

                        staged_file = False
                        if member.isdir():
                            if member.size != 0:
                                _archive_invalid(f"directory member has data: {relative}")
                            if relative == ".":
                                mode = member.mode
                            else:
                                _make_directory(stage_fd, relative, stage_path)
                                mode = member.mode
                            entry = {"path": relative, "type": "directory", "mode": mode}
                            directories.append(relative)
                            directory_set.add(relative)
                            directory_modes[relative] = member.mode
                        elif member.isreg():
                            if member.size < 0:
                                _archive_invalid(f"regular member has invalid size: {relative}")
                            if relative == ".":
                                _archive_invalid(f"single-file tar archives are not supported: {relative}")
                            if progress is None:
                                entry = _write_file_member(archive, member, stage_fd, relative, stage_path)
                            else:
                                entry = _write_file_member(
                                    archive,
                                    member,
                                    stage_fd,
                                    relative,
                                    stage_path,
                                    progress=lambda done, base=payload_bytes: progress(base + done, bytes_total),
                                )
                            files.append((relative, entry["mode"]))
                            payload_bytes += entry["size"]
                            file_count += 1
                            staged_file = True
                        elif member.issym():
                            if member.size != 0:
                                _archive_invalid(f"symlink member has data: {relative}")
                            if member.mode != 0o777:
                                _archive_invalid(f"symlink member mode is not canonical at {relative}")
                            if "\0" in member.linkname:
                                _archive_invalid(f"symlink target contains NUL at {relative}")
                            try:
                                member.linkname.encode("utf-8", errors="strict")
                            except UnicodeEncodeError as exc:
                                raise OpError(
                                    "archive_invalid", f"symlink target is not valid UTF-8 at {relative}"
                                ) from exc
                            entry = {"path": relative, "type": "symlink", "target": member.linkname}
                            symlinks.append((relative, member.linkname))
                        else:
                            _archive_invalid(f"unexpected archive member type at {relative}")
                        extracted.append(entry)
                        if staged_file and not checkpoint_done:
                            checkpoint("ep.unpack_partial")
                            checkpoint_done = True
                    # TarFile stops at the first end marker; drain the same stream to hash and validate its tail.
                    while archive.fileobj.read(CHUNK_SIZE):
                        pass
                finally:
                    archive.close()
            except OpError:
                raise
            except (tarfile.TarError, EOFError, _StreamReadError) as exc:
                _archive_invalid(f"malformed or truncated archive near {MANIFEST_NAME}: archive", exc)

        if not root_seen:
            _archive_invalid(f"archive is missing payload root: {PAYLOAD_ROOT}")
        if not manifest_seen:
            _archive_invalid(f"archive is missing its final manifest member: {MANIFEST_NAME}")
        if reader.trailer_offset is None or reader.trailer_bytes < 1024 or reader.nonzero_trailer:
            _archive_invalid(f"archive end blocks are missing or contain trailing data after {MANIFEST_NAME}")
        if manifest_document["entries"] != extracted:
            _verification_mismatch(f"archive entries do not match the manifest at {MANIFEST_NAME}")

        for relative, target in symlinks:
            _create_symlink(stage_fd, relative, target, stage_path)
        for relative, mode in files:
            _set_file_mode(stage_fd, relative, mode, stage_path)
        # Directory permissions are applied deepest first, with the copied root last.
        directories.sort(key=lambda path: (-len(path.split("/")) if path != "." else 0, canonical_path_key(path)))
        for relative in directories:
            _set_directory_mode(stage_fd, relative, directory_modes[relative], stage_path)

        return {
            "manifest": manifest_document,
            "manifest_sha256": manifest_sha256(manifest_document),
            "archive_sha256": reader.digest.hexdigest(),
            "bytes": payload_bytes,
            "files": file_count,
        }
    except _StreamReadError as exc:
        _archive_invalid(f"could not read archive stream near {MANIFEST_NAME}: {exc}", exc)
    finally:
        os.close(stage_fd)


def receive_file(
    inp, dest_path, expected=None, checkpoint=_noop_checkpoint, mode=None, progress=None, bytes_total=None
):
    """Write one streamed file exclusively, optionally comparing a sender entry."""
    path = os.fspath(dest_path)
    name = os.path.basename(path)
    if not name or name in (".", ".."):
        raise OpError("bad_request", f"invalid destination path for single file: {path}")
    if os.path.lexists(path):
        raise OpError("bad_request", f"single-file destination already exists: {path}")
    if expected is None:
        if isinstance(mode, bool) or not isinstance(mode, int) or mode < 0 or mode > MODE_MASK:
            raise OpError("bad_request", "single-file mode must be a masked permission mode")
        expected_entry = None
    elif (
        not isinstance(expected, dict)
        or expected.get("path") != "."
        or expected.get("type") != "file"
        or isinstance(expected.get("mode"), bool)
        or not isinstance(expected.get("mode"), int)
        or expected["mode"] < 0
        or expected["mode"] > MODE_MASK
        or isinstance(expected.get("size"), bool)
        or not isinstance(expected.get("size"), int)
        or expected["size"] < 0
        or not isinstance(expected.get("sha256"), str)
        or len(expected["sha256"]) != 64
        or any(char not in "0123456789abcdef" for char in expected["sha256"])
    ):
        raise OpError("verification_mismatch", "invalid expected single-file entry at .")
    else:
        expected_entry = dict(expected)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        descriptor = os.open(path, flags, 0o600)
    except FileExistsError as exc:
        raise OpError("bad_request", f"single-file destination already exists: {path}") from exc
    except OSError as exc:
        _stage_os_error(exc, path)
    reader = None
    try:
        with _input_stream(inp, wrap_open_errors=True) as source:
            reader = _HashingReader(
                source,
                wrap_read_errors=True,
            )
            with os.fdopen(descriptor, "wb") as output:
                descriptor = None
                try:
                    os.fchmod(output.fileno(), 0o600)
                except OSError as exc:
                    _stage_os_error(exc, path)
                checkpoint_done = False
                while True:
                    try:
                        block = reader.read(CHUNK_SIZE)
                    except (_StreamReadError, TypeError) as exc:
                        _archive_invalid(f"could not read received file stream at {path}: {exc}", exc)
                    if not block:
                        break
                    _write_stage_block(output, block, path)
                    if progress is not None:
                        progress(reader.size, bytes_total)
                    if not checkpoint_done:
                        checkpoint("ep.file_partial")
                        checkpoint_done = True
                actual_mode = expected_entry["mode"] if expected_entry is not None else mode
                entry = {
                    "path": ".",
                    "type": "file",
                    "mode": actual_mode,
                    "size": reader.size,
                    "sha256": reader.digest.hexdigest(),
                }
                if expected_entry is not None and (
                    reader.size != expected_entry["size"] or entry["sha256"] != expected_entry["sha256"]
                ):
                    _verification_mismatch(f"received file size or SHA-256 does not match at {path}")
                try:
                    os.fchmod(output.fileno(), actual_mode)
                except OSError as exc:
                    _stage_os_error(exc, path)
                document = {"schema": 1, "entries": [entry]}
            return {
                "manifest": document,
                "manifest_sha256": manifest_sha256(document),
                "archive_sha256": reader.digest.hexdigest(),
                "bytes": reader.size,
                "files": 1,
            }
    except _StreamReadError as exc:
        _archive_invalid(f"could not read received file stream at {path}: {exc}", exc)
    finally:
        if descriptor is not None:
            os.close(descriptor)
