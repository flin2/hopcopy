# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Build and validate the compact receipt kept by a HopCopy caller."""

import re
from copy import deepcopy

from .endpoint.manifest import MODE_MASK, canonical_json, canonical_path_key, manifest_sha256, parse_manifest
from .endpoint.publish import _published_manifest

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_RECEIPT_KEYS = {
    "schema",
    "attempt",
    "origin",
    "source",
    "destination",
    "manifest_sha256",
    "file_count",
    "byte_count",
    "verified_at",
    "read_only",
}


def _require(condition, message):
    if not condition:
        raise ValueError(message)


def _validate_endpoint(value, field):
    _require(
        isinstance(value, dict) and set(value) == {"site", "path", "account", "host"},
        f"{field} must contain site, path, account and host",
    )
    for key, item in value.items():
        _require(isinstance(item, str) and item != "", f"{field}.{key} must be a nonempty string")


def _validate_files(files):
    _require(isinstance(files, list), "files must be a list")
    previous = None
    seen = set()
    normalized = []
    for item in files:
        _require(isinstance(item, dict), "each files entry must be an object")
        entry_type = item.get("type")
        if entry_type == "file":
            expected_keys = {"path", "type", "mode", "size", "sha256"}
        elif entry_type == "directory":
            expected_keys = {"path", "type", "mode"}
        elif entry_type == "symlink":
            expected_keys = {"path", "type", "target"}
        else:
            raise ValueError("files entry type must be file, directory or symlink")
        _require(set(item) == expected_keys, "files entry has unexpected or missing fields")
        path = item["path"]
        _require(isinstance(path, str) and path, "files entry path must be a nonempty string")
        _require(
            path == "."
            or (not path.startswith("/") and not path.endswith("/") and "//" not in path and "\x00" not in path),
            "files entry path is not canonical",
        )
        if path != ".":
            _require(all(part not in ("", ".", "..") for part in path.split("/")), "files entry path is not canonical")
        _require(path not in seen, f"duplicate files entry: {path}")
        seen.add(path)
        key = canonical_path_key(path)
        _require(previous is None or key > previous, "files entries are not in canonical order")
        previous = key
        if entry_type in ("file", "directory"):
            mode = item.get("mode")
            _require(type(mode) is int and 0 <= mode <= MODE_MASK, f"invalid mode at {path}")
        if entry_type == "file":
            _require(type(item.get("size")) is int and item["size"] >= 0, f"invalid size at {path}")
            _require(
                isinstance(item.get("sha256"), str) and _SHA256_RE.fullmatch(item["sha256"]) is not None,
                f"invalid SHA-256 at {path}",
            )
        if entry_type == "symlink":
            _require(
                isinstance(item.get("target"), str) and "\x00" not in item["target"],
                f"invalid symlink target at {path}",
            )
        normalized.append(dict(item))
    _require(bool(normalized) and normalized[0]["path"] == ".", "files must include the root entry at path .")
    return normalized


def build_compact_receipt(
    attempt,
    origin,
    source,
    destination,
    manifest,
    verified_at,
    read_only=False,
    include_files=False,
):
    """Build the frozen receipt from a manifest in its published form."""
    _require(type(read_only) is bool, "read_only must be a boolean")
    if isinstance(manifest, (bytes, bytearray, memoryview)):
        document = parse_manifest(manifest)
    else:
        _require(isinstance(manifest, dict), "manifest must be a document or bytes")
        try:
            document = parse_manifest(canonical_json(manifest))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid manifest: {exc}") from exc
    published = _published_manifest(document, bool(read_only))
    file_entries = [entry for entry in published["entries"] if entry["type"] == "file"]
    receipt = {
        "schema": 1,
        "attempt": attempt,
        "origin": deepcopy(origin),
        "source": deepcopy(source),
        "destination": deepcopy(destination),
        "manifest_sha256": manifest_sha256(published),
        "file_count": len(file_entries),
        "byte_count": sum(entry["size"] for entry in file_entries),
        "verified_at": verified_at,
        "read_only": bool(read_only),
    }
    if include_files:
        return validate_compact_receipt({"receipt": receipt, "files": published["entries"]})
    return validate_compact_receipt(receipt)


def _validate_receipt_fields(doc):
    _require(isinstance(doc, dict), "compact receipt must be an object")
    _require(
        set(doc) == _RECEIPT_KEYS,
        "compact receipt has unexpected or missing fields",
    )
    _require(type(doc["schema"]) is int and doc["schema"] == 1, "unsupported compact receipt schema")
    _require(isinstance(doc["attempt"], str) and doc["attempt"] != "", "attempt must be a nonempty string")
    origin = doc["origin"]
    _require(
        isinstance(origin, dict) and set(origin) == {"workstation", "actor"},
        "origin must contain workstation and actor",
    )
    _require(
        isinstance(origin["workstation"], str) and origin["workstation"] != "",
        "origin.workstation must be nonempty text",
    )
    actor = origin["actor"]
    actor_keys = {"kind", "login", "host", "tool", "session", "model"}
    _require(isinstance(actor, dict) and set(actor) == actor_keys, "origin.actor must be a caller record")
    for key, value in actor.items():
        if key in {"tool", "session", "model"}:
            _require(value is None or (isinstance(value, str) and value != ""), f"origin.actor.{key} is invalid")
        else:
            _require(isinstance(value, str) and value != "", f"origin.actor.{key} must be nonempty text")
    _validate_endpoint(doc["source"], "source")
    _validate_endpoint(doc["destination"], "destination")
    digest = doc["manifest_sha256"]
    _require(
        isinstance(digest, str) and _SHA256_RE.fullmatch(digest) is not None,
        "manifest_sha256 must be a lowercase SHA-256 digest",
    )
    _require(type(doc["file_count"]) is int and doc["file_count"] >= 0, "file_count must be a nonnegative integer")
    _require(type(doc["byte_count"]) is int and doc["byte_count"] >= 0, "byte_count must be a nonnegative integer")
    _require(
        isinstance(doc["verified_at"], str) and doc["verified_at"] != "",
        "verified_at must be a nonempty timestamp",
    )
    _require(type(doc["read_only"]) is bool, "read_only must be a boolean")
    return deepcopy(doc)


def _validate_sibling_files(files, receipt):
    normalized = _validate_files(files)
    _require(
        sum(entry["type"] == "file" for entry in normalized) == receipt["file_count"],
        "files file count does not match file_count",
    )
    _require(
        sum(entry.get("size", 0) for entry in normalized if entry["type"] == "file") == receipt["byte_count"],
        "files byte count does not match byte_count",
    )
    manifest = {"schema": 1, "entries": normalized}
    try:
        parsed = parse_manifest(canonical_json(manifest))
    except Exception as exc:
        raise ValueError(f"invalid files manifest: {exc}") from exc
    _require(manifest_sha256(parsed) == receipt["manifest_sha256"], "files do not match manifest_sha256")
    if receipt["read_only"]:
        _require(
            all(entry.get("mode", 0) & 0o222 == 0 for entry in parsed["entries"]),
            "read-only files contain write permission bits",
        )
    return normalized


def validate_compact_receipt(doc):
    """Validate a compact receipt or its result wrapper with sibling files."""
    _require(isinstance(doc, dict), "compact receipt must be an object")
    if set(doc) == {"receipt", "files"}:
        receipt = _validate_receipt_fields(doc["receipt"])
        files = _validate_sibling_files(doc["files"], receipt)
        return {"receipt": receipt, "files": files}
    return _validate_receipt_fields(doc)
