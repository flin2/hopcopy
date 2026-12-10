# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Canonical manifest and selection handling for endpoint transfers."""

import hashlib
import json
import re

from .server import OpError

SCHEMA = 1
MAX_MANIFEST_BYTES = 64 * 1024 * 1024
MODE_MASK = 0o777
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def canonical_path_key(path):
    """Return the frozen UTF-8 component key for a manifest path."""
    if path == ".":
        return ()
    return tuple(component.encode("utf-8") for component in path.split("/"))


def canonical_json(document):
    """Encode a document using HopCopy's frozen JSON representation."""
    return (json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")


def manifest_sha256(document):
    """Return the digest of a document's canonical JSON bytes."""
    return hashlib.sha256(canonical_json(document)).hexdigest()


def _invalid(message):
    raise OpError("archive_invalid", message)


def _selection_invalid(message):
    raise OpError("selection_invalid", message)


def _valid_component(component, context):
    if not component or component in (".", "..") or "\0" in component:
        _selection_invalid(f"invalid path component in {context}: {component!r}")
    if "/" in component:
        _selection_invalid(f"invalid path component in {context}: {component!r}")
    try:
        component.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        _selection_invalid(f"path component is not valid UTF-8 in {context}: {component!r}")


def _canonical_path(path, context="manifest path"):
    if not isinstance(path, str) or not path:
        _invalid(f"{context} must be a non-empty string: {path!r}")
    if path == ".":
        return path
    if path.startswith("/") or path.endswith("/") or "\0" in path:
        _invalid(f"non-canonical {context}: {path!r}")
    components = path.split("/")
    for component in components:
        if not component or component in (".", ".."):
            _invalid(f"non-canonical {context}: {path!r}")
        try:
            component.encode("utf-8", errors="strict")
        except UnicodeEncodeError:
            _invalid(f"{context} is not valid UTF-8: {path!r}")
    return path


def _duplicate_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            _invalid(f"duplicate JSON object key in manifest: {key!r}")
        result[key] = value
    return result


def _reject_constant(value):
    _invalid(f"invalid JSON constant in manifest: {value}")


def _is_integer(value):
    return isinstance(value, int) and not isinstance(value, bool)


def parse_manifest(raw):
    """Parse and strictly validate one frozen manifest document."""
    if not isinstance(raw, (bytes, bytearray, memoryview)):
        _invalid("manifest input must be bytes: manifest")
    if len(raw) > MAX_MANIFEST_BYTES:
        _invalid(f"manifest exceeds {MAX_MANIFEST_BYTES} bytes: manifest")
    raw = bytes(raw)
    try:
        text = raw.decode("utf-8", errors="strict")
        document = json.loads(text, object_pairs_hook=_duplicate_keys, parse_constant=_reject_constant)
    except OpError:
        raise
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, RecursionError) as exc:
        _invalid(f"invalid UTF-8 JSON manifest: {exc}")

    if not isinstance(document, dict) or set(document) != {"schema", "entries"}:
        _invalid("manifest must contain only schema and entries: manifest")
    if not _is_integer(document.get("schema")) or document["schema"] != SCHEMA:
        _invalid("unsupported manifest schema at manifest")
    raw_entries = document.get("entries")
    if not isinstance(raw_entries, list):
        _invalid("manifest entries must be a list: manifest")

    entries = []
    seen = set()
    previous_key = None
    for raw_entry in raw_entries:
        if not isinstance(raw_entry, dict):
            _invalid("manifest entry must be an object: manifest")
        path = _canonical_path(raw_entry.get("path"))
        if path in seen:
            _invalid(f"duplicate manifest path: {path}")
        seen.add(path)
        key = canonical_path_key(path)
        if previous_key is not None and key <= previous_key:
            _invalid(f"manifest entries are not in canonical order at {path}")
        previous_key = key

        entry_type = raw_entry.get("type")
        if entry_type == "file":
            expected_keys = {"path", "type", "mode", "size", "sha256"}
        elif entry_type == "directory":
            expected_keys = {"path", "type", "mode"}
        elif entry_type == "symlink":
            expected_keys = {"path", "type", "target"}
        else:
            _invalid(f"unsupported manifest entry type at {path}: {entry_type!r}")
        if set(raw_entry) != expected_keys:
            _invalid(f"unexpected or missing keys in manifest entry at {path}")

        entry = {"path": path, "type": entry_type}
        if entry_type in ("file", "directory"):
            mode = raw_entry.get("mode")
            if not _is_integer(mode) or mode < 0 or mode > MODE_MASK:
                _invalid(f"invalid permission mode at {path}")
            entry["mode"] = mode
        if entry_type == "file":
            size = raw_entry.get("size")
            digest = raw_entry.get("sha256")
            if not _is_integer(size) or size < 0:
                _invalid(f"invalid file size at {path}")
            if not isinstance(digest, str) or _SHA256_RE.fullmatch(digest) is None:
                _invalid(f"invalid SHA-256 digest at {path}")
            entry["size"] = size
            entry["sha256"] = digest
        elif entry_type == "symlink":
            target = raw_entry.get("target")
            if not isinstance(target, str) or "\0" in target:
                _invalid(f"invalid symlink target at {path}")
            try:
                target.encode("utf-8", errors="strict")
            except UnicodeEncodeError:
                _invalid(f"symlink target is not valid UTF-8 at {path}")
            entry["target"] = target
        entries.append(entry)

    by_path = {entry["path"]: entry for entry in entries}
    root = by_path.get(".")
    if root is None:
        _invalid("manifest root entry is missing: .")
    if len(entries) == 1:
        if root["type"] not in ("file", "directory"):
            _invalid("a single-entry manifest root must be a file or directory at .")
    elif root["type"] != "directory":
        _invalid("manifest root must be a directory when it has children: .")

    for entry in entries:
        if entry["path"] == ".":
            continue
        components = entry["path"].split("/")
        for index in range(1, len(components)):
            parent_path = "/".join(components[:index])
            parent = by_path.get(parent_path)
            if parent is None or parent["type"] != "directory":
                _invalid("manifest path has a missing or non-directory parent at {}".format(entry["path"]))
    return {"schema": SCHEMA, "entries": entries}


def _normalise_one_selection(raw):
    if not isinstance(raw, str):
        _selection_invalid(f"selection entry must be a string: {raw!r}")
    if not raw:
        _selection_invalid(f"selection entry is empty: {raw!r}")
    if raw.startswith("/") or "\0" in raw:
        _selection_invalid(f"selection entry must be a relative path: {raw!r}")

    value = raw
    while value.startswith("./"):
        value = value[2:]
    # The source tool treated a trailing slash as a directory marker and removed it.
    value = value.rstrip("/")
    if not value or value == ".":
        _selection_invalid(f"selection entry must name a path below the source: {raw!r}")
    components = value.split("/")
    for component in components:
        _valid_component(component, f"selection entry {raw!r}")
    return value


def _normalise_selection_details(paths):
    if paths is None:
        return None, None
    if not isinstance(paths, (list, tuple)):
        _selection_invalid("selection must be a list of relative paths")
    all_paths = sorted({_normalise_one_selection(raw) for raw in paths}, key=canonical_path_key)
    all_path_set = set(all_paths)
    chosen = []
    for path in all_paths:
        components = path.split("/")
        if any("/".join(components[:index]) in all_path_set for index in range(1, len(components))):
            continue
        chosen.append(path)
    return chosen, all_paths


def normalise_selection(paths):
    """Validate, de-duplicate and reduce selections to their lexical union."""
    chosen, _all_paths = _normalise_selection_details(paths)
    return [] if chosen is None else chosen
