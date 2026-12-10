# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""End-to-end checks for the sight stage gate."""

from __future__ import annotations

import hashlib
import json
import os
import pwd
import select
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from hopcopy.records import attempt_dir
from support.launcher import ROOT, run_tool
from support.relay import StandInRelay
from support.sites import stand_in_home, tool_env, write_site

GIB = 1024**3


def _setup(tmp_path: Path, *, relay: StandInRelay | None = None, relay_args: list[str] | None = None):
    env = tool_env(tmp_path)
    user = pwd.getpwuid(os.getuid()).pw_name
    homes = {
        "workstation": Path(env["HOME"]),
        "cluster1": stand_in_home(tmp_path, "cluster1-home"),
    }
    for home in homes.values():
        (home / "work").mkdir(parents=True, exist_ok=True)
        (home / "incoming").mkdir(parents=True, exist_ok=True)
        (home / "outgoing").mkdir(parents=True, exist_ok=True)

    route = (
        {"direct": "never", "direct_max_bytes": 1, "fallback": "evidence"}
        if relay is not None
        else {"direct": "small", "direct_max_bytes": 64 * 1024 * 1024, "fallback": "evidence"}
    )
    relay_table = None
    if relay is not None:
        relay_table = {
            "rclone": str(_rooted_rclone(tmp_path, relay)),
            "config": str(relay.config),
            "remote": "standin",
            "root": os.path.relpath(relay.backing, "/"),
            "require_encrypted_config": False,
            "args": list(relay_args or []),
            "secrets": {},
        }

    for key, home in homes.items():
        tables = {"work": {"parents": [str(home / "work")], "synced_roots": []}, "route": route}
        if relay_table is not None:
            tables["relay"] = relay_table
        write_site(env, key, user=user, alias="local" if key == "workstation" else None, tables=tables)

    config = Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "config.toml"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('[alias]\nworkstation = "local"\n', encoding="utf-8")
    state = Path(env["XDG_STATE_HOME"]) / "hopcopy"
    transports = {
        key: {"kind": "local-process", "python": sys.executable, "home": str(home), "cwd": "/"}
        for key, home in homes.items()
    }
    environment = dict(env)
    transport_path = Path(env["HOME"]) / "transports.json"
    transport_path.write_text(json.dumps(transports), encoding="utf-8")
    environment.update(
        HOPCOPY_TEST_TRANSPORTS=str(transport_path),
        PYTHONPATH=os.pathsep.join((str(ROOT / "src"), str(ROOT / "tests"))),
    )
    return env, environment, homes, state, transports


def _rooted_rclone(root: Path, relay: StandInRelay) -> Path:
    wrapper = root / "rclone-from-root"
    wrapper.write_text(f'#!/bin/sh\ncd /\nexec {shlex.quote(relay.binary)} "$@"\n', encoding="utf-8")
    wrapper.chmod(0o700)
    return wrapper


def _start(environment: dict[str, str], *args: str, test: str | None = None) -> subprocess.Popen[bytes]:
    child_env = dict(environment)
    if test is None:
        child_env.pop("HOPCOPY_TEST", None)
    else:
        child_env["HOPCOPY_TEST"] = test
    return subprocess.Popen(
        [sys.executable, "-m", "support.launcher", *args],
        cwd=ROOT / "tests",
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        bufsize=0,
    )


def _envelope(completed: subprocess.CompletedProcess[str]) -> dict:
    return json.loads(completed.stdout.splitlines()[-1])


def _attempts(state: Path) -> list[str]:
    return sorted(path.name for path in (state / "attempts").iterdir() if path.is_dir())


def _selected_manifest(source: Path, selection: list[str]) -> dict:
    """Compute expected selected entries from the source tree and selection rules."""
    selected: set[str] = set()
    for raw in selection:
        path = source / raw
        if path.is_dir() and not path.is_symlink():
            selected.update(child.relative_to(source).as_posix() for child in path.rglob("*"))
        else:
            selected.add(raw)

    included = {"."}
    for relative in selected:
        included.add(relative)
        parent = Path(relative).parent
        while parent != Path("."):
            included.add(parent.as_posix())
            parent = parent.parent

    entries = []
    for relative in sorted(included, key=lambda item: tuple(part.encode("utf-8") for part in item.split("/"))):
        path = source if relative == "." else source / relative
        info = path.lstat()
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISDIR(info.st_mode):
            entry = {"path": relative, "type": "directory", "mode": mode}
        else:
            content = path.read_bytes()
            entry = {
                "path": relative,
                "type": "file",
                "mode": mode,
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
        entries.append(entry)
    return {"schema": 1, "entries": entries}


def _make_many_files(root: Path) -> Path:
    root.mkdir()
    root.chmod(0o750)
    for group in range(12):
        directory = root / f"group-{group:02d}"
        directory.mkdir()
        directory.chmod(0o710 if group % 2 == 0 else 0o750)
        for branch in ("branch-a", "branch-b"):
            nested = directory / branch
            nested.mkdir()
            nested.chmod(0o750 if branch == "branch-a" else 0o700)
            for index in range(6):
                item = nested / f"item-{index:02d}.dat"
                item.write_bytes(f"group={group}; branch={branch}; item={index}\n".encode())
                item.chmod(0o600 if index % 2 == 0 else 0o640)
    return root


def test_selected_pull_to_new_directory_has_exact_receipt_and_verifies(tmp_path):
    env, _environment, homes, state, transports = _setup(tmp_path)
    remote_home = homes["cluster1"]
    source = _make_many_files(remote_home / "outgoing" / "selected-source")
    local_home = homes["workstation"]
    destination = local_home / "incoming" / "selected-copy"
    assert not destination.exists()

    selection = ["group-00"]
    selection.append("group-00/branch-a/item-00.dat")
    selection.extend(
        f"group-{group:02d}/branch-{branch}/item-{index:02d}.dat"
        for group in range(1, 9)
        for branch in ("a", "b")
        for index in range(3)
    )
    assert len(selection) == 50
    assert sum(1 for path in source.rglob("*") if path.is_file()) >= 120
    selection_file = tmp_path / "selection.txt"
    selection_file.write_text("\n".join(selection) + "\n", encoding="utf-8")
    expected = _selected_manifest(source, selection)

    copied = run_tool(
        [
            "copy",
            f"cluster1:{source}",
            str(destination),
            "--files-from",
            str(selection_file),
            "--json",
        ],
        env=env,
        transports=transports,
    )
    assert copied.returncode == 0, copied.stderr + copied.stdout
    copy_result = _envelope(copied)["result"]
    attempt = copy_result["attempt"]
    assert copy_result["outcome"] == "published"

    actual_paths = {"."} | {path.relative_to(destination).as_posix() for path in destination.rglob("*")}
    expected_paths = {entry["path"] for entry in expected["entries"]}
    assert actual_paths == expected_paths
    assert stat.S_IMODE(destination.stat().st_mode) == expected["entries"][0]["mode"]
    for entry in expected["entries"]:
        if entry["path"] == ".":
            continue
        path = destination / entry["path"]
        assert stat.S_IMODE(path.lstat().st_mode) == entry["mode"]
        if entry["type"] == "file":
            assert hashlib.sha256(path.read_bytes()).hexdigest() == entry["sha256"]

    receipt = run_tool(["receipt", attempt, "--files", "--json"], env=env)
    assert receipt.returncode == 0, receipt.stderr + receipt.stdout
    receipt_envelope = _envelope(receipt)
    assert receipt_envelope["result"]["files"] == expected["entries"]
    saved_receipt = tmp_path / "saved-receipt.json"
    saved_receipt.write_text(receipt.stdout, encoding="utf-8")
    verified = run_tool(["verify", str(destination), "--receipt", str(saved_receipt), "--json"], env=env)
    assert verified.returncode == 0, verified.stderr + verified.stdout
    assert _envelope(verified)["result"]["match"] is True


def test_project_attention_lists_only_its_open_attempts_and_updates_after_resume(tmp_path):
    env, _environment, homes, state, transports = _setup(tmp_path)
    local_home = homes["workstation"]
    remote_home = homes["cluster1"]
    local_source = local_home / "outgoing" / "source-push.txt"
    remote_source = remote_home / "outgoing" / "source-pull.txt"
    foreign_source = local_home / "outgoing" / "source-other.txt"
    local_source.write_text("push source\n", encoding="utf-8")
    remote_source.write_text("pull source\n", encoding="utf-8")
    foreign_source.write_text("other project source\n", encoding="utf-8")

    cases = [
        (str(local_source), f"cluster1:{remote_home / 'incoming' / 'project-push'}", "P"),
        (f"cluster1:{remote_source}", str(local_home / "incoming" / "project-pull"), "P"),
        (str(foreign_source), f"cluster1:{remote_home / 'incoming' / 'other-project'}", "Q"),
    ]
    for index, (source, destination, project) in enumerate(cases):
        stopped = run_tool(
            ["copy", source, destination, "--project", project, "--request-id", f"sight-list-{index}", "--json"],
            env=env,
            transports=transports,
            test="checkpoint=ctl.attempt_saved",
        )
        assert stopped.returncode == 86, stopped.stderr + stopped.stdout

    attempt_ids = _attempts(state)
    assert len(attempt_ids) == 3
    project_attempts = sorted(
        identifier
        for identifier in attempt_ids
        if json.loads((attempt_dir(identifier, state) / "record.json").read_text(encoding="utf-8"))["project"] == "P"
    )
    assert len(project_attempts) == 2
    stopped_phases = {
        identifier: json.loads((attempt_dir(identifier, state) / "record.json").read_text(encoding="utf-8"))["phase"]
        for identifier in project_attempts
    }
    listing = run_tool(["ls", "--project", "P", "--needs-attention", "--json"], env=env)
    assert listing.returncode == 0, listing.stderr + listing.stdout
    items = _envelope(listing)["result"]["items"]
    assert {item["attempt"] for item in items} == set(project_attempts)
    assert all(item["needs_attention"] for item in items)
    assert all(item["status"] == "open" for item in items)
    assert {item["attempt"]: item["phase"] for item in items} == stopped_phases

    resumed_attempt = project_attempts[0]
    resumed = run_tool(["resume", resumed_attempt, "--json"], env=env, transports=transports)
    assert resumed.returncode == 0, resumed.stderr + resumed.stdout
    listing_after_resume = run_tool(["ls", "--project", "P", "--needs-attention", "--json"], env=env)
    assert listing_after_resume.returncode == 0, listing_after_resume.stderr + listing_after_resume.stdout
    remaining = _envelope(listing_after_resume)["result"]["items"]
    assert [item["attempt"] for item in remaining] == [project_attempts[1]]
    assert remaining[0]["needs_attention"] is True
    assert remaining[0]["status"] == "open"
    assert remaining[0]["phase"] == stopped_phases[project_attempts[1]]


def _allocated_bytes(root: Path) -> int:
    total = 0
    for directory, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            try:
                total += (Path(directory) / name).lstat().st_blocks * 512
            except FileNotFoundError:
                continue
    return total


def _sample_peak_disk(root: Path, stop: threading.Event, peak: list[int]) -> None:
    while not stop.is_set():
        peak[0] = max(peak[0], _allocated_bytes(root))
        stop.wait(0.25)
    peak[0] = max(peak[0], _allocated_bytes(root))


def _read_ready_lines(process: subprocess.Popen[bytes], pending: bytes) -> tuple[bytes, list[bytes]]:
    assert process.stdout is not None
    chunk = os.read(process.stdout.fileno(), 65536)
    pending += chunk
    complete = pending.split(b"\n")
    return complete.pop(), [line + b"\n" for line in complete]


def _descendant_pids(root_pid: int) -> list[int]:
    result = subprocess.run(["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        return []
    children: dict[int, list[int]] = {}
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) == 2:
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    descendants = []
    pending = [root_pid]
    while pending:
        parent = pending.pop()
        for child in children.get(parent, []):
            descendants.append(child)
            pending.append(child)
    return descendants


def _stop_process_tree(process: subprocess.Popen[bytes] | None) -> None:
    if process is None:
        return
    descendants = _descendant_pids(process.pid) if process.poll() is None else []
    for pid in reversed(descendants):
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        for pid in reversed(descendants):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process.poll() is None:
            process.kill()
        process.wait(timeout=3)


@pytest.mark.rclone
@pytest.mark.timeout(600)
def test_large_relay_copy_is_followed_live_from_second_process(tmp_path, capsys):
    stop_sampling = threading.Event()
    peak = [0]
    sampler = None
    copy_process = None
    follow_process = None
    try:
        if shutil.which("rclone") is None:
            pytest.skip("requires rclone")
        relay = StandInRelay(tmp_path / "standin-relay", "plain")
        relay.config.chmod(0o600)
        env, environment, homes, state, _transports = _setup(tmp_path, relay=relay, relay_args=["--bwlimit", "128M"])
        remote_home = homes["cluster1"]
        source = remote_home / "outgoing" / "relay-payload.bin"
        with source.open("wb") as output:
            output.truncate(2 * GIB)
        destination = Path(env["HOME"]) / "incoming" / "two-gib.bin"

        sampler = threading.Thread(target=_sample_peak_disk, args=(tmp_path, stop_sampling, peak), daemon=True)
        sampler.start()
        copy_started = time.monotonic()
        copy_process = _start(
            environment,
            "copy",
            f"cluster1:{source}",
            str(destination),
            "--yes-large",
            "--json",
        )
        deadline = time.monotonic() + 30
        attempt = None
        while time.monotonic() < deadline and copy_process.poll() is None:
            candidates = list((state / "attempts").glob("*/record.json"))
            if candidates:
                candidate = candidates[0].parent
                if (candidate / "progress.jsonl").exists():
                    attempt = candidate.name
                    break
            time.sleep(0.02)
        assert attempt is not None, "copy did not create its attempt progress file"

        follow_process = _start(environment, "follow", attempt, "--json")
        pending = b""
        followed_lines: list[bytes] = []
        live_byte_events: list[dict] = []
        deadline = time.monotonic() + 210
        while follow_process.poll() is None and time.monotonic() < deadline:
            assert follow_process.stdout is not None
            ready, _, _ = select.select([follow_process.stdout], [], [], 0.2)
            if not ready:
                continue
            pending, lines = _read_ready_lines(follow_process, pending)
            for line in lines:
                followed_lines.append(line)
                event = json.loads(line)
                if (
                    copy_process.poll() is None
                    and event.get("event") in {"upload", "download"}
                    and isinstance(event.get("bytes_done"), int)
                ):
                    live_byte_events.append(event)
        assert follow_process.poll() is not None, "follow did not finish after the copy settled"
        if pending:
            followed_lines.append(pending)
        follow_tail, follow_stderr = follow_process.communicate(timeout=10)
        if follow_tail:
            followed_lines.extend(line + b"\n" for line in follow_tail.splitlines())
        assert follow_process.returncode == 0, follow_stderr.decode(errors="replace")

        copy_stdout, copy_stderr = copy_process.communicate(timeout=10)
        copy_wall_seconds = time.monotonic() - copy_started
        assert copy_process.returncode == 0, copy_stderr.decode(errors="replace") + copy_stdout.decode(errors="replace")
        copy_lines = copy_stdout.decode("utf-8").splitlines(keepends=True)
        copy_envelope = json.loads(copy_lines[-1])
        assert copy_envelope["ok"] is True
        assert follow_process.returncode == 0
        follow_text_lines = [line.decode("utf-8") for line in followed_lines]
        assert json.loads(follow_text_lines[-1]) == copy_envelope
        progress_path = attempt_dir(attempt, state) / "progress.jsonl"
        progress_lines = progress_path.read_text(encoding="utf-8").splitlines(keepends=True)
        assert follow_text_lines[:-1] == progress_lines

        byte_values = [event["bytes_done"] for event in live_byte_events]
        assert len(byte_values) >= 10, f"only {len(byte_values)} upload/download progress events arrived live"
        for step in ("upload", "download"):
            values = [event["bytes_done"] for event in live_byte_events if event["event"] == step]
            # Samples arrive at most once a second and repeat while a transfer pauses, so they never fall
            # and grow overall rather than rising at every sample.
            assert all(left <= right for left, right in zip(values, values[1:], strict=False)), (
                f"{step} byte counts fell: {values}"
            )
            assert len(values) < 2 or values[0] < values[-1], f"{step} byte counts did not grow: {values}"
        progress_events = [json.loads(line) for line in progress_lines]
        relay_totals = {
            step: max(event["bytes_total"] for event in progress_events if event["event"] == step)
            for step in ("upload", "download")
        }
        assert all(2 * GIB <= total < 2 * GIB + 1024 * 1024 for total in relay_totals.values()), (
            f"relay totals outside 2 GiB to 2 GiB + 1 MiB: {relay_totals}"
        )

        assert destination.stat().st_size == 2 * GIB
        stop_sampling.set()
        sampler.join(timeout=5)
        assert peak[0] <= 12 * GIB, f"allocated test disk use peaked at {peak[0]} bytes"
        with capsys.disabled():
            print(
                f"sight gate relay: copy wall time {copy_wall_seconds:.2f}s; "
                f"{len(live_byte_events)} upload/download byte events while copy ran; "
                f"peak allocated disk use {peak[0]} bytes"
            )
    finally:
        stop_sampling.set()
        _stop_process_tree(follow_process)
        _stop_process_tree(copy_process)
        if sampler is not None:
            sampler.join(timeout=5)
        shutil.rmtree(tmp_path, ignore_errors=True)


def test_history_expiry_keeps_receipt_and_clears_destination_ownership(tmp_path):
    env, _environment, homes, state, transports = _setup(tmp_path)
    config = Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "config.toml"
    config.write_text('[alias]\nworkstation = "local"\n\n[history]\nlog_days = 1\n', encoding="utf-8")
    local_home = homes["workstation"]
    remote_home = homes["cluster1"]
    source = remote_home / "outgoing" / "history-source.txt"
    source.write_text("history preserves receipt\n", encoding="utf-8")
    destination = local_home / "incoming" / "history-copy.txt"
    copied = run_tool(["copy", f"cluster1:{source}", str(destination), "--json"], env=env, transports=transports)
    assert copied.returncode == 0, copied.stderr + copied.stdout
    attempt = _envelope(copied)["result"]["attempt"]

    record_path = attempt_dir(attempt, state) / "record.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    old = (datetime.now(UTC).replace(microsecond=0) - timedelta(days=12)).strftime("%Y-%m-%dT%H:%M:%SZ")
    record["updated_at"] = old
    record_path.write_text(json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    expired = run_tool(["history", "apply", "--json"], env=env)
    assert expired.returncode == 0, expired.stderr + expired.stdout
    history_result = _envelope(expired)["result"]
    removed = {name for item in history_result["removed"] if item["attempt"] == attempt for name in item["files"]}
    assert "progress.jsonl" in removed

    receipt = run_tool(["receipt", attempt, "--files", "--json"], env=env)
    assert receipt.returncode == 0, receipt.stderr + receipt.stdout
    assert _envelope(receipt)["result"]["receipt"]["attempt"] == attempt
    assert _envelope(receipt)["result"]["files"]

    owns = run_tool(["owns", str(destination), "--json"], env=env)
    assert owns.returncode == 0, owns.stderr + owns.stdout
    assert _envelope(owns)["result"]["owned"] is False
