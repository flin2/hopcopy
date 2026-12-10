# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import pwd
import select
import signal
import subprocess
import sys
import time
from pathlib import Path

from hopcopy.follow import attempt_is_busy
from hopcopy.records import attempt_dir, attempt_lock
from support.launcher import ROOT, run_tool
from support.sites import stand_in_home, tool_env, write_site
from support.trees import make_tree


def test_busy_probe_opens_existing_lock_for_writing_without_creating_it(tmp_path, monkeypatch):
    lock = tmp_path / "lock"
    flags_used = []
    original_open = os.open

    def record_open(path, flags, *args, **kwargs):
        if path == lock:
            flags_used.append(flags)
        return original_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", record_open)
    assert not attempt_is_busy(tmp_path)
    assert not lock.exists()
    lock.write_bytes(b"")
    assert not attempt_is_busy(tmp_path)
    assert len(flags_used) == 2
    assert all(flags & os.O_ACCMODE == os.O_RDWR for flags in flags_used)
    assert all(not flags & os.O_CREAT for flags in flags_used)


def _setup(tmp_path):
    env = tool_env(tmp_path)
    user = pwd.getpwuid(os.getuid()).pw_name
    local_home = Path(env["HOME"])
    remote_home = stand_in_home(tmp_path, "cluster1-home")
    local_work = local_home / "work"
    remote_work = remote_home / "work"
    local_work.mkdir()
    remote_work.mkdir()
    (remote_home / "incoming").mkdir()
    route = {"direct": "small", "direct_max_bytes": 1_073_741_824}
    write_site(
        env,
        "workstation",
        user=user,
        alias="local",
        tables={"work": {"parents": [str(local_work)]}, "route": route},
    )
    write_site(
        env,
        "cluster1",
        user=user,
        tables={"work": {"parents": [str(remote_work)]}, "route": route},
    )
    (Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "config.toml").write_text(
        '[alias]\nworkstation = "local"\n', encoding="utf-8"
    )
    source = make_tree(local_home / "source")
    state = Path(env["XDG_STATE_HOME"]) / "hopcopy"
    transports = {
        "cluster1": {"kind": "local-process", "python": sys.executable, "home": str(remote_home), "cwd": "/"},
        "workstation": {"kind": "local-process", "python": sys.executable, "home": str(local_home), "cwd": "/"},
    }
    transport_path = Path(env["HOME"]) / "transports.json"
    transport_path.write_text(json.dumps(transports), encoding="utf-8")
    environment = dict(env)
    environment.update(
        HOPCOPY_TEST_TRANSPORTS=str(transport_path),
        PYTHONPATH=os.pathsep.join((str(ROOT / "src"), str(ROOT / "tests"))),
    )
    return env, environment, source, remote_home, state, transports


def _envelope(process):
    return json.loads(process.stdout.splitlines()[-1])


def _start(environment, *args, test=None):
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
        text=True,
        bufsize=1,
    )


def _next_line(process, timeout=5):
    ready, _, _ = select.select([process.stdout], [], [], timeout)
    assert ready, "follow did not produce the expected output in time"
    line = process.stdout.readline()
    assert line, "follow ended before the expected output"
    return line


def test_follow_stream_matches_settled_copy(tmp_path):
    env, _environment, source, remote_home, state, transports = _setup(tmp_path)
    copied = run_tool(
        ["copy", str(source), f"cluster1:{remote_home / 'incoming' / 'copy'}", "--json"], env=env, transports=transports
    )
    assert copied.returncode == 0, copied.stderr
    copy_envelope = _envelope(copied)
    attempt = copy_envelope["result"]["attempt"]

    followed = run_tool(["follow", attempt, "--json"], env=env, transports=transports)

    assert followed.returncode == 0, followed.stderr
    lines = followed.stdout.splitlines(keepends=True)
    progress_path = attempt_dir(attempt, state) / "progress.jsonl"
    assert lines[:-1] == progress_path.read_text(encoding="utf-8").splitlines(keepends=True)
    assert json.loads(lines[-1]) == copy_envelope


def test_follow_open_checkpoint_and_unknown_attempt(tmp_path):
    env, _environment, source, remote_home, state, transports = _setup(tmp_path)
    stopped = run_tool(
        [
            "copy",
            str(source),
            f"cluster1:{remote_home / 'incoming' / 'open'}",
            "--request-id",
            "follow-open",
            "--json",
        ],
        env=env,
        transports=transports,
        test="checkpoint=ctl.transferred_saved",
    )
    assert stopped.returncode == 86
    event_lines = stopped.stdout.splitlines(keepends=True)
    attempt = json.loads(event_lines[0])["attempt"]

    replayed = run_tool(
        [
            "copy",
            str(source),
            f"cluster1:{remote_home / 'incoming' / 'open'}",
            "--request-id",
            "follow-open",
            "--json",
        ],
        env=env,
        transports=transports,
    )
    assert replayed.returncode == 6
    followed = run_tool(["follow", attempt, "--json"], env=env, transports=transports)
    assert followed.returncode == 6
    assert followed.stdout.splitlines(keepends=True)[:-1] == event_lines
    envelope = _envelope(followed)
    assert envelope == _envelope(replayed)
    assert envelope["error"]["code"] == "attempt_open"
    assert envelope["error"]["fix"] == f"hopcopy resume {attempt}"

    missing = run_tool(["follow", "20261206T120000Z-00000000", "--json"], env=env, transports=transports)
    assert missing.returncode == 2
    assert _envelope(missing)["error"]["code"] == "attempt_not_found"
    assert "event" not in missing.stdout


def test_follow_holds_partial_progress_line_until_complete(tmp_path):
    env, environment, source, remote_home, state, transports = _setup(tmp_path)
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{remote_home / 'incoming' / 'partial'}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.attempt_saved",
    )
    assert stopped.returncode == 86
    attempt = next((state / "attempts").iterdir()).name
    directory = attempt_dir(attempt, state)
    lock = attempt_lock(directory)
    lock.__enter__()
    follow_process = _start(environment, "follow", attempt, "--json")
    try:
        initial = _next_line(follow_process)
        assert json.loads(initial)["event"] == "phase"
        event = {
            "schema": 1,
            "event": "transfer",
            "attempt": attempt,
            "phase": "created",
            "bytes_done": 7,
            "bytes_total": 14,
            "time": "2026-12-06T00:00:00Z",
        }
        raw = json.dumps(event, separators=(",", ":"))
        with (directory / "progress.jsonl").open("ab") as output:
            output.write(raw[:20].encode("utf-8"))
            output.flush()
        ready, _, _ = select.select([follow_process.stdout], [], [], 0.25)
        assert not ready, "partial progress line was printed before its newline"
        with (directory / "progress.jsonl").open("ab") as output:
            output.write((raw[20:] + "\n").encode("utf-8"))
            output.flush()
        assert json.loads(_next_line(follow_process)) == event
    finally:
        lock.__exit__(None, None, None)
    stdout, stderr = follow_process.communicate(timeout=5)
    assert follow_process.returncode == 6, stderr
    assert json.loads(stdout.splitlines()[-1])["error"]["code"] == "attempt_open"


def test_follow_rereads_a_discarded_partial_line_and_skips_bad_lines(tmp_path):
    env, environment, source, remote_home, state, transports = _setup(tmp_path)
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{remote_home / 'incoming' / 'torn'}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.attempt_saved",
    )
    assert stopped.returncode == 86
    initial = stopped.stdout
    attempt = json.loads(initial)["attempt"]
    directory = attempt_dir(attempt, state)
    progress = directory / "progress.jsonl"
    event = {
        "schema": 1,
        "event": "transfer",
        "attempt": attempt,
        "phase": "created",
        "bytes_done": 7,
        "bytes_total": 14,
        "time": "2026-12-06T00:00:00Z",
    }
    replacement = json.dumps(event) + "\n"
    follow_process = None
    try:
        with attempt_lock(directory):
            with progress.open("ab") as output:
                output.write(b'{"schema":1,"event":"transfer","attempt":"')
            follow_process = _start(environment, "follow", attempt, "--json")
            # By the time follow prints the first line, it has read the partial suffix too.
            assert _next_line(follow_process) == initial
            with progress.open("r+b") as output:
                output.seek(len(initial.encode("utf-8")))
                output.truncate()
                output.write(replacement.encode("utf-8"))
                output.write(b'{"broken":}\n[]\n{"value":"\xff"}\n{"value":NaN}\n')
        stdout, stderr = follow_process.communicate(timeout=5)
    finally:
        if follow_process is not None and follow_process.poll() is None:
            follow_process.kill()
            follow_process.communicate()

    lines = stdout.splitlines(keepends=True)
    assert [json.loads(line) for line in lines[:-1]] == [event]
    assert lines[:-1] == [replacement]
    assert follow_process.returncode == 6, stderr
    assert json.loads(lines[-1])["error"]["code"] == "attempt_open"


def test_follow_interrupt_leaves_attempt_unchanged(tmp_path):
    env, environment, source, remote_home, state, transports = _setup(tmp_path)
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{remote_home / 'incoming' / 'interrupt'}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.attempt_saved",
    )
    assert stopped.returncode == 86
    attempt = next((state / "attempts").iterdir()).name
    directory = attempt_dir(attempt, state)
    record_before = (directory / "record.json").read_bytes()
    progress_before = (directory / "progress.jsonl").read_bytes()
    with attempt_lock(directory):
        follow_process = _start(environment, "follow", attempt, "--json")
        _next_line(follow_process)
        follow_process.send_signal(signal.SIGINT)
        stdout, stderr = follow_process.communicate(timeout=5)

    assert follow_process.returncode == 130, stderr
    assert json.loads(stdout.splitlines()[-1])["error"]["code"] == "interrupted"
    assert (directory / "record.json").read_bytes() == record_before
    assert (directory / "progress.jsonl").read_bytes() == progress_before


def test_follow_reports_byte_progress_before_slow_copy_ends(tmp_path):
    _env, environment, source, remote_home, _state, _transports = _setup(tmp_path)
    large_source = source / "large.bin"
    with large_source.open("wb") as output:
        output.truncate(32 * 1024 * 1024)
    copy_process = _start(
        environment,
        "copy",
        str(large_source),
        f"cluster1:{remote_home / 'incoming' / 'large'}",
        "--json",
        test="sender_sleep=1",
    )
    follow_process = None
    try:
        deadline = time.monotonic() + 10
        while copy_process.poll() is None and time.monotonic() < deadline:
            attempt_dirs = list((_state / "attempts").glob("*/record.json"))
            if attempt_dirs:
                attempt = attempt_dirs[0].parent.name
                if (attempt_dirs[0].parent / "progress.jsonl").exists():
                    break
            time.sleep(0.01)
        else:
            raise AssertionError("copy did not create a progress file")
        follow_process = _start(environment, "follow", attempt, "--json")
        saw_bytes_before_copy_end = False
        observed_lines = []
        deadline = time.monotonic() + 15
        while follow_process.poll() is None and time.monotonic() < deadline:
            line = (
                _next_line(follow_process, timeout=0.2)
                if select.select([follow_process.stdout], [], [], 0.2)[0]
                else None
            )
            if line is None:
                continue
            observed_lines.append(line)
            value = json.loads(line)
            if "event" in value and value["bytes_done"] is not None:
                saw_bytes_before_copy_end = copy_process.poll() is None
                break
        assert saw_bytes_before_copy_end, "follow did not stream byte progress before copy ended"
        copy_stdout, copy_stderr = copy_process.communicate(timeout=15)
        assert copy_process.returncode == 0, copy_stderr
        follow_stdout, follow_stderr = follow_process.communicate(timeout=15)
        assert follow_process.returncode == 0, follow_stderr
        copy_envelope = json.loads(copy_stdout.splitlines()[-1])
        follow_lines = observed_lines + follow_stdout.splitlines(keepends=True)
        path = _state / "attempts" / attempt / "progress.jsonl"
        assert follow_lines[:-1] == path.read_text(encoding="utf-8").splitlines(keepends=True)
        assert json.loads(follow_lines[-1]) == copy_envelope
    finally:
        if follow_process is not None and follow_process.poll() is None:
            follow_process.kill()
            follow_process.wait()
        if copy_process.poll() is None:
            copy_process.kill()
            copy_process.wait()
