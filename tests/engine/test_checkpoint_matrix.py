# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""End-to-end recovery matrix for every frozen engine checkpoint."""

from __future__ import annotations

import copy
import json
import os
import pwd
import re
import shlex
import shutil
import sys
from pathlib import Path

import pytest

from hopcopy.endpoint.archive import build_manifest
from hopcopy.endpoint.checkpoint_names import ALL
from support.launcher import ROOT, run_tool
from support.relay import StandInRelay
from support.sites import stand_in_home, tool_env, write_site
from support.trees import make_tree, snapshot

CHECKPOINT_RULES = (
    ("ctl.request_saved", "both", "both", "--request-id"),
    ("ctl.attempt_saved", "both", "both", ""),
    ("ctl.credentials_saved", "R", "both", ""),
    ("ctl.work_recorded", "both", "both", ""),
    ("ctl.work_created", "both", "both", ""),
    ("ep.pack_partial", "both", "dir", ""),
    ("ctl.packed_done", "R", "dir", ""),
    ("ctl.packed_saved", "R", "both", ""),
    ("ctl.check_recorded", "R", "both", "nonce or first pair"),
    ("ctl.check_done", "R", "both", "nonce or first pair"),
    ("ctl.upload_recorded", "R", "both", ""),
    ("ep.upload_partial", "R", "both", ""),
    ("ctl.upload_done", "R", "both", ""),
    ("ep.download_partial", "R", "both", ""),
    ("ep.unpack_partial", "both", "dir", ""),
    ("ep.file_partial", "D", "file", ""),
    ("ctl.transfer_done", "both", "both", ""),
    ("ctl.transferred_saved", "both", "both", ""),
    ("ctl.verified_done", "both", "both", ""),
    ("ctl.verified_saved", "both", "both", ""),
    ("ep.intent_written", "both", "both", ""),
    ("ep.reserved", "both", "dir", "reservation method"),
    ("ep.reservation_recorded", "both", "dir", "reservation method"),
    ("ep.parked", "both", "file", "park-link method"),
    ("ep.published_unreceipted", "both", "both", ""),
    ("ep.receipt_written", "both", "both", ""),
    ("ctl.published_done", "both", "both", ""),
    ("ctl.published_saved", "both", "both", ""),
    ("ctl.relay_deleted", "R", "both", ""),
    ("ep.tombstoned", "both", "both", ""),
    ("ep.marker_last", "both", "both", ""),
    ("ctl.cleaned_done", "both", "both", ""),
    ("ctl.cleaned_saved", "both", "both", ""),
)
DIRECTIONS = ("push", "pull", "site-to-site")
ROUTES = ("direct", "relay")
SHAPES = ("directory", "file")
METHODS = ("rename", "reserve")
FALLBACK_METHODS = {"directory": "plain_rename", "file": "park_link"}
FALLBACK_CHECKPOINTS = {
    "ep.intent_written",
    "ep.parked",
    "ep.published_unreceipted",
    "ep.receipt_written",
    "ctl.published_done",
}
EARLY_CHECKPOINTS = {"ctl.request_saved", "ctl.attempt_saved", "ctl.credentials_saved"}


def _readme_checkpoint_rows() -> list[tuple[str, str, str, str]]:
    text = (ROOT / "docs" / "checkpoints.md").read_text(encoding="utf-8")
    rows = []
    for line in text.splitlines():
        if not line.startswith("| `"):
            continue
        columns = [item.strip() for item in line.strip("|").split("|")]
        rows.append((columns[0].strip("`"), columns[2], columns[3], columns[4].strip("`")))
    return rows


def _cells() -> list[tuple[str, str, str, str, str]]:
    cells = []
    fallbacks = []
    route_names = {"D": "direct", "R": "relay", "both": "both"}
    shape_names = {"dir": "directory", "file": "file", "both": "both"}
    for name, route_rule, shape_rule, condition in CHECKPOINT_RULES:
        applicable_routes = ROUTES if route_names[route_rule] == "both" else (route_names[route_rule],)
        applicable_shapes = SHAPES if shape_names[shape_rule] == "both" else (shape_names[shape_rule],)
        if name in FALLBACK_CHECKPOINTS:
            for route in applicable_routes:
                direction = "pull" if route == "direct" else "push"
                for shape in applicable_shapes:
                    fallbacks.append((name, direction, route, shape, FALLBACK_METHODS[shape]))
        if condition == "park-link method":
            continue
        for direction in DIRECTIONS:
            for route in applicable_routes:
                if name in EARLY_CHECKPOINTS:
                    cells.append((name, direction, route, "directory", "rename"))
                    continue
                for shape in applicable_shapes:
                    methods = ("reserve",) if condition == "reservation method" else METHODS
                    if shape == "file":
                        methods = ("rename",)
                    for method in methods:
                        cells.append((name, direction, route, shape, method))
    return cells + fallbacks


CELLS = _cells()


def _setup(tmp_path: Path, direction: str, route: str, shape: str, checkpoint: str, standin: StandInRelay | None):
    env = tool_env(tmp_path)
    user = pwd.getpwuid(os.getuid()).pw_name
    workstation = Path(env["HOME"])
    homes = {
        "workstation": workstation,
        "cluster1": stand_in_home(tmp_path, "cluster1-home"),
        "cluster2": stand_in_home(tmp_path, "cluster2-home"),
    }
    for home in homes.values():
        (home / "work").mkdir(exist_ok=True)
        (home / "incoming").mkdir(exist_ok=True)

    relay = None
    if route == "relay":
        rclone = _rooted_rclone(tmp_path, standin)
        relay_args = ["--bwlimit", "512k"] if checkpoint in {"ep.upload_partial", "ep.download_partial"} else []
        relay = {
            "rclone": str(rclone),
            "config": str(standin.config),
            "remote": "standin",
            "root": os.path.relpath(standin.backing, "/"),
            "require_encrypted_config": False,
            "args": relay_args,
            "secrets": {},
        }
    route_table = {"direct": "small", "direct_max_bytes": 64 * 1024 * 1024, "fallback": "evidence"}
    if route == "relay":
        route_table = {"direct": "never", "direct_max_bytes": 1, "fallback": "evidence"}

    for site_key, home in homes.items():
        tables = {"work": {"parents": [str(home / "work")], "synced_roots": []}, "route": route_table}
        if route == "relay":
            tables["relay"] = relay
        write_site(
            env,
            site_key,
            user=user,
            alias="local" if site_key == "workstation" else None,
            tables=tables,
        )
    config = Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "config.toml"
    config.write_text('[alias]\nworkstation = "local"\n', encoding="utf-8")

    source_site = "workstation" if direction == "push" else "cluster1"
    destination_site = "workstation" if direction == "pull" else "cluster1" if direction == "push" else "cluster2"
    source_root = homes[source_site] / "outgoing"
    if shape == "directory":
        source = make_tree(source_root)
        if checkpoint in {
            "ep.pack_partial",
            "ep.upload_partial",
            "ep.download_partial",
            "ep.unpack_partial",
        }:
            (source / "large.bin").write_bytes(b"x" * (2 * 1024 * 1024))
    else:
        source_root.mkdir()
        source = source_root / "payload.bin"
        size = (
            2 * 1024 * 1024 if checkpoint in {"ep.file_partial", "ep.upload_partial", "ep.download_partial"} else 1024
        )
        source.write_bytes(b"x" * size)

    destination = homes[destination_site] / "incoming" / "copied"
    transports = {
        key: {"kind": "local-process", "python": sys.executable, "home": str(home), "cwd": "/"}
        for key, home in homes.items()
    }
    return env, homes, source_site, destination_site, source, destination, transports


def _rooted_rclone(root: Path, standin: StandInRelay) -> Path:
    """Run rclone from / so the same safe relative root works over local and SSH."""
    wrapper = root / "rclone-from-root"
    wrapper.write_text(f'#!/bin/sh\ncd /\nexec {shlex.quote(standin.binary)} "$@"\n', encoding="utf-8")
    wrapper.chmod(0o700)
    return wrapper


def _object_snapshot(path: Path) -> dict[str, tuple[str, int | None, bytes | str | None]]:
    info = path.lstat()
    if path.is_dir():
        return {".": ("directory", info.st_mode & 0o777, None), **snapshot(path)}
    if path.is_symlink():
        return {".": ("symlink", None, os.readlink(path))}
    return {".": ("file", info.st_mode & 0o777, path.read_bytes())}


def _published_manifest(source: Path, read_only: bool) -> dict:
    document = copy.deepcopy(build_manifest(source)["manifest"])
    if read_only:
        for entry in document["entries"]:
            if "mode" in entry:
                entry["mode"] &= ~0o222
    return document


def _assert_no_work_artifacts(homes: dict[str, Path], attempt: str) -> None:
    for home in homes.values():
        for path in home.rglob("*"):
            assert path.name not in {".hopcopy-owner", ".removing", "stage"}, path
            assert path.name != f".hopcopy-{attempt}.park", path
            assert not path.name.startswith(attempt + "."), path


def _assert_completed(
    env, homes, source, destination, source_before, manifest, attempt, relay_root=None, *, method=None
):
    assert _object_snapshot(source) == source_before
    assert _object_snapshot(destination) == _expected_snapshot_from_source(source, manifest)

    receipt = run_tool(["receipt", attempt, "--files", "--json"], env=env)
    assert receipt.returncode == 0, receipt.stderr
    receipt_result = json.loads(receipt.stdout.splitlines()[-1])["result"]
    assert receipt_result["files"] == manifest["entries"]

    state = Path(env["XDG_STATE_HOME"]) / "hopcopy"
    attempt_dirs = list((state / "attempts").iterdir())
    assert len(attempt_dirs) == 1
    assert attempt_dirs[0].name == attempt
    record = json.loads((attempt_dirs[0] / "record.json").read_text(encoding="utf-8"))
    assert record["phase"] == "cleaned"
    if method in FALLBACK_METHODS.values():
        assert record["publication"]["method"] == method
    journal = [json.loads(line) for line in (state / "journal.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(journal) == 1 and journal[0]["attempt"] == attempt
    _assert_no_work_artifacts(homes, attempt)
    if relay_root is not None:
        assert list(relay_root.iterdir()) == []


def _expected_snapshot_from_source(source: Path, manifest: dict):
    entries = {}
    for entry in manifest["entries"]:
        path = entry["path"]
        source_path = source if path == "." else source / path
        if entry["type"] == "directory":
            entries[path] = ("directory", entry["mode"], None)
        elif entry["type"] == "symlink":
            entries[path] = ("symlink", None, entry["target"])
        else:
            entries[path] = ("file", entry["mode"], source_path.read_bytes())
    return entries


def _copy_args(
    source_site: str, destination_site: str, source: Path, destination: Path, request_id: str, read_only: bool
):
    source_arg = str(source) if source_site == "workstation" else f"{source_site}:{source}"
    destination_arg = str(destination) if destination_site == "workstation" else f"{destination_site}:{destination}"
    args = ["copy", source_arg, destination_arg, "--request-id", request_id]
    if read_only:
        args.append("--read-only")
    return args


@pytest.fixture(scope="session")
def standin_relay(tmp_path_factory):
    if shutil.which("rclone") is None:
        return None
    root = tmp_path_factory.mktemp("checkpoint-relay")
    relay = StandInRelay(root, "plain")
    relay.config.chmod(0o600)
    return relay


@pytest.mark.parametrize(
    "cell",
    [
        pytest.param(
            cell,
            id="/".join(cell),
            marks=pytest.mark.rclone if cell[2] == "relay" else (),
        )
        for cell in CELLS
    ],
)
def test_checkpoint_matrix_cell(tmp_path, standin_relay, cell):
    name, direction, route, shape, method = cell
    env, homes, source_site, destination_site, source, destination, transports = _setup(
        tmp_path, direction, route, shape, name, standin_relay
    )
    request_id = "checkpoint-" + "-".join(cell).replace(".", "-")
    read_only = CELLS.index(cell) % 4 == 0
    args = _copy_args(source_site, destination_site, source, destination, request_id, read_only)
    switch = [f"checkpoint={name}"]
    if method != "rename":
        switch.append(f"publish_method={method}")
    fs_switch = "fs=no_cross_link" if method in FALLBACK_METHODS.values() else None
    if fs_switch is not None:
        switch.append(fs_switch)
    if route == "relay":
        switch.append("nonce_min_bytes=0")
    source_before = _object_snapshot(source)
    manifest = _published_manifest(source, read_only)

    killed = run_tool([*args, "--json"], env=env, transports=transports, test=",".join(switch))
    assert killed.returncode == 86, (cell, killed.stdout, killed.stderr)
    destination_before_retry = _object_snapshot(destination) if destination.exists() else None

    retry = run_tool([*args, "--json"], env=env, transports=transports)
    envelope = json.loads(retry.stdout.splitlines()[-1])
    if name == "ctl.request_saved":
        # No attempt record existed at the kill; the retry continues planning and starts it.
        assert retry.returncode == 0, (cell, retry.stdout, retry.stderr)
        assert envelope["result"]["outcome"] == "published", (cell, envelope)
        attempt = envelope["result"]["attempt"]
    elif name == "ctl.cleaned_saved":
        # The record is already closed and published, so replay completes its journal outcome.
        assert retry.returncode == 0, (cell, retry.stdout, retry.stderr)
        assert envelope["result"]["outcome"] == "published", (cell, envelope)
        attempt = envelope["result"]["attempt"]
        journal = Path(env["XDG_STATE_HOME"]) / "hopcopy" / "journal.jsonl"
        entries = [json.loads(line) for line in journal.read_text(encoding="utf-8").splitlines()]
        assert [(entry["attempt"], entry["outcome"]) for entry in entries] == [(attempt, "published")], cell
    else:
        assert retry.returncode == 6, (cell, retry.stdout, retry.stderr)
        assert envelope["error"]["code"] == "attempt_open", (cell, envelope)
        attempt = envelope["result"]["attempt"]
        if destination_before_retry is None:
            assert not destination.exists(), cell
        else:
            assert _object_snapshot(destination) == destination_before_retry, cell

    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports, test=fs_switch)
    assert resumed.returncode == 0, (cell, resumed.stdout, resumed.stderr)
    third = run_tool([*args, "--json"], env=env, transports=transports)
    assert third.returncode == 0, (cell, third.stdout, third.stderr)
    assert json.loads(third.stdout.splitlines()[-1])["result"]["attempt"] == attempt
    assert _object_snapshot(destination) == _expected_snapshot_from_source(source, manifest), cell
    _assert_completed(
        env,
        homes,
        source,
        destination,
        source_before,
        manifest,
        attempt,
        standin_relay.backing if route == "relay" else None,
        method=method,
    )


def test_checkpoint_table_matches_docs_and_frozen_names():
    assert tuple(row[0] for row in CHECKPOINT_RULES) == ALL
    assert _readme_checkpoint_rows() == list(CHECKPOINT_RULES)
    sources = "\n".join(path.read_text(encoding="utf-8") for path in (ROOT / "src" / "hopcopy").rglob("*.py"))
    called = set(re.findall(r"(?:checkpoint|endpoint_checkpoint)\(\s*['\"]((?:ctl|ep)\.[^'\"]+)", sources))
    assert called <= set(ALL), sorted(called - set(ALL))


def test_matrix_covers_every_checkpoint_and_reservation_route_pair():
    reached = {cell[0] for cell in CELLS}
    assert reached == set(ALL)
    reserved = {(direction, route) for name, direction, route, _shape, method in CELLS if name == "ep.reserved"}
    assert reserved == {(direction, route) for direction in DIRECTIONS for route in ROUTES}
