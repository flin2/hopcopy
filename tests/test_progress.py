# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import errno
import io
import json
import os
import pty
import pwd
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import suppress
from pathlib import Path

import pytest

import hopcopy.endpoint as endpoint_package
from hopcopy.common.session import Session, endpoint_modules
from hopcopy.common.transport import InProcessTransport, LocalProcessTransport, SSHTransport
from hopcopy.endpoint import archive, workdir
from support.launcher import ROOT, run_tool
from support.relay import StandInRelay
from support.sites import stand_in_home, tool_env, write_site
from support.sshd import PrivateSSHServer
from support.trees import make_tree

TESTOPS = Path(__file__).parent / "endpoint" / "testops.py"


def _direct_setup(tmp_path):
    env = tool_env(tmp_path)
    user = pwd.getpwuid(os.getuid()).pw_name
    local_home = Path(env["HOME"])
    remote_home = stand_in_home(tmp_path, "cluster1-home")
    local_work = local_home / "work"
    remote_work = remote_home / "work"
    local_work.mkdir()
    remote_work.mkdir()
    (remote_home / "incoming").mkdir()
    write_site(env, "workstation", user=user, alias="local", tables={"work": {"parents": [str(local_work)]}})
    write_site(env, "cluster1", user=user, tables={"work": {"parents": [str(remote_work)]}})
    (Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "config.toml").write_text(
        '[alias]\nworkstation = "local"\n', encoding="utf-8"
    )
    source = make_tree(local_home / "source")
    state = Path(env["XDG_STATE_HOME"]) / "hopcopy"
    transports = {"cluster1": {"kind": "local-process", "python": sys.executable, "home": str(remote_home)}}
    return env, source, remote_home, state, transports


def _events(proc):
    lines = proc.stdout.splitlines()
    return [json.loads(line) for line in lines[:-1]], json.loads(lines[-1])


def _launcher_environment(env, transports):
    environment = dict(env)
    map_path = Path(env["HOME"]) / "transports.json"
    map_path.write_text(json.dumps(transports), encoding="utf-8")
    environment["HOPCOPY_TEST_TRANSPORTS"] = str(map_path)
    environment["PYTHONPATH"] = os.pathsep.join((str(ROOT / "src"), str(ROOT / "tests")))
    return environment


def _enable_relay(env, remote_home, transports, standin, *, binary=None, args=()):
    standin.config.chmod(0o600)
    facts = {
        "rclone": str(binary or standin.binary),
        "config": str(standin.config),
        "remote": "standin",
        "root": os.path.relpath(standin.backing, "/"),
        "require_encrypted_config": False,
        "args": list(args),
        "secrets": {},
    }
    user = pwd.getpwuid(os.getuid()).pw_name
    for key, home, alias in (("workstation", Path(env["HOME"]), "local"), ("cluster1", remote_home, None)):
        synced = home / ("source" if key == "workstation" else "incoming")
        tables = {
            "work": {"parents": [str(home / "work")], "synced_roots": [str(synced)]},
            "route": {"direct": "never", "direct_max_bytes": 1},
            "relay": facts,
        }
        write_site(env, key, user=user, alias=alias, tables=tables)
        transports[key] = {"kind": "local-process", "python": sys.executable, "home": str(home), "cwd": "/"}


def _assert_progress_stream(events, attempt_path, phases):
    stored = [json.loads(line) for line in (attempt_path / "progress.jsonl").read_text(encoding="utf-8").splitlines()]
    assert events == stored
    assert [event["phase"] for event in events if event["event"] == "phase"] == phases
    for step in {event["event"] for event in events if event["event"] != "phase"}:
        values = [event for event in events if event["event"] == step]
        assert [event["bytes_done"] for event in values] == sorted(event["bytes_done"] for event in values)
        assert values[-1]["bytes_done"] == values[-1]["bytes_total"]
        assert sum(event["bytes_done"] == event["bytes_total"] for event in values) == 1


def _run_current_process(args, env, transports, monkeypatch):
    from support.launcher import main_with_test_hooks

    for key, value in env.items():
        monkeypatch.setenv(key, value)
    map_path = Path(env["HOME"]) / "transports.json"
    map_path.write_text(json.dumps(transports), encoding="utf-8")
    monkeypatch.setenv("HOPCOPY_TEST_TRANSPORTS", str(map_path))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join((str(ROOT / "src"), str(ROOT / "tests"))))
    return main_with_test_hooks(args)


@pytest.mark.parametrize(
    "route",
    [pytest.param("direct"), pytest.param("relay", marks=pytest.mark.rclone)],
)
def test_copy_json_events_and_attempt_progress_file(tmp_path, route):
    env, source, remote_home, state, transports = _direct_setup(tmp_path)
    target = remote_home / "incoming" / "copy"
    if route == "relay":
        _enable_relay(env, remote_home, transports, StandInRelay(tmp_path / "standin", "plain"))
    proc = run_tool(
        ["copy", str(source), f"cluster1:{target}", "--yes-large", "--json"], env=env, transports=transports
    )
    assert proc.returncode == 0, proc.stderr
    events, envelope = _events(proc)
    attempt = envelope["result"]["attempt"]
    phases = (
        ["created"] + (["packed"] if route == "relay" else []) + ["transferred", "verified", "published", "cleaned"]
    )
    _assert_progress_stream(events, state / "attempts" / attempt, phases)
    assert proc.stderr == ""


@pytest.mark.rclone
def test_relay_ignores_zero_total_and_reports_one_measured_final_per_step(tmp_path):
    env, source, remote_home, _state, transports = _direct_setup(tmp_path)
    payload = source / "file"
    payload.write_bytes(b"relay payload")
    target = remote_home / "incoming" / "file"
    standin = StandInRelay(tmp_path / "standin", "plain")
    wrapper = tmp_path / "rclone-stats"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, os, subprocess, sys\n"
        f"command = [{standin.binary!r}, *sys.argv[1:]]\n"
        "if 'copyto' in sys.argv and any(arg.endswith('/payload') for arg in sys.argv[-2:]):\n"
        "    for done, total in ((0, 0), (0, 0), (1, 1)):\n"
        "        print(json.dumps({'stats': {'bytes': done, 'totalBytes': total}}), file=sys.stderr, flush=True)\n"
        "    raise SystemExit(subprocess.call(command, stderr=subprocess.DEVNULL))\n"
        "os.execv(command[0], command)\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    _enable_relay(env, remote_home, transports, standin, binary=wrapper)
    proc = run_tool(["copy", str(payload), f"cluster1:{target}", "--json"], env=env, transports=transports)
    assert proc.returncode == 0, proc.stderr
    events, _ = _events(proc)

    for step in ("upload", "download"):
        samples = [(event["bytes_done"], event["bytes_total"]) for event in events if event["event"] == step]
        assert samples == [(payload.stat().st_size, payload.stat().st_size)]


def _running_pids(pids):
    status = subprocess.run(
        ["ps", "-p", ",".join(map(str, pids)), "-o", "pid=,stat="], capture_output=True, text=True, check=False
    )
    return {
        int(pid) for pid, state in (line.split() for line in status.stdout.splitlines()) if not state.startswith("Z")
    }


@pytest.mark.rclone
def test_killing_controller_during_relay_upload_releases_endpoint_and_resume_publishes(tmp_path):
    env, source, remote_home, state, transports = _direct_setup(tmp_path)
    payload = source / "file"
    with payload.open("wb") as stream:
        stream.truncate(4 * 1024 * 1024)
    target = remote_home / "incoming" / "interrupted"
    standin = StandInRelay(tmp_path / "standin", "plain")
    pids_file = tmp_path / "upload-pids"
    wrapper = tmp_path / "rclone-verbose-upload"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import os, subprocess, sys\n"
        "from pathlib import Path\n"
        f"command = [{standin.binary!r}, *sys.argv[1:]]\n"
        "if 'copyto' not in sys.argv or not sys.argv[-2].startswith('/') or not sys.argv[-1].endswith('/payload'):\n"
        "    os.execv(command[0], command)\n"
        "with subprocess.Popen(command, stderr=subprocess.PIPE) as rclone:\n"
        f"    Path({str(pids_file)!r}).write_text(f'{{os.getppid()}} {{os.getpid()}} {{rclone.pid}}')\n"
        "    for line in rclone.stderr:\n"
        "        sys.stderr.buffer.write(b' ' * 65536 + line)\n"
        "        sys.stderr.buffer.flush()\n"
        "    raise SystemExit(rclone.wait())\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    # Amplify rclone's logs so an abandoned stderr pipe fills even on a short transfer.
    _enable_relay(env, remote_home, transports, standin, binary=wrapper, args=["--bwlimit", "1M"])
    environment = _launcher_environment(env, transports)
    with subprocess.Popen(
        [sys.executable, "-m", "support.launcher", "copy", str(payload), f"cluster1:{target}", "--json"],
        cwd=ROOT / "tests",
        env=environment,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as controller:
        pids = []
        try:
            deadline = time.monotonic() + 15
            while controller.poll() is None and time.monotonic() < deadline:
                progress_paths = list((state / "attempts").glob("*/progress.jsonl"))
                if progress_paths:
                    lines = progress_paths[0].read_text(encoding="utf-8").split("\n")[:-1]
                    samples = (json.loads(line) for line in lines)
                    if any(sample["event"] == "upload" and 0 < sample["bytes_done"] for sample in samples):
                        break
                time.sleep(0.02)
            else:
                pytest.fail("copy did not begin uploading")
            launcher, wrapper_pid, rclone = map(int, pids_file.read_text(encoding="utf-8").split())
            pids = [launcher, wrapper_pid, rclone]
            endpoint = int(subprocess.check_output(["ps", "-p", str(launcher), "-o", "ppid="], text=True))
            pids.insert(0, endpoint)
            assert _running_pids(pids) == set(pids), "upload ended before controller was killed"
            controller.kill()
            assert controller.wait(timeout=5) == -signal.SIGKILL

            deadline = time.monotonic() + 12
            running = _running_pids(pids)
            while running and time.monotonic() < deadline:
                time.sleep(0.05)
                running = _running_pids(pids)
            assert not running, f"endpoint or rclone kept running after the controller died: {running}"
        finally:
            if controller.poll() is None:
                controller.kill()
            if pids:
                for pid in _running_pids(pids):
                    with suppress(ProcessLookupError):
                        os.kill(pid, signal.SIGKILL)

    attempt = progress_paths[0].parent.name
    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
    assert resumed.returncode == 0, resumed.stderr or resumed.stdout
    assert target.read_bytes() == payload.read_bytes()


def test_resume_appends_events_but_prints_only_its_own(tmp_path):
    env, source, remote_home, state, transports = _direct_setup(tmp_path)
    target = remote_home / "incoming" / "copy"
    first = run_tool(
        ["copy", str(source), f"cluster1:{target}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.transferred_saved",
    )
    assert first.returncode == 86
    first_events = [json.loads(line) for line in first.stdout.splitlines()]
    attempt = first_events[0]["attempt"]
    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
    assert resumed.returncode == 0, resumed.stderr
    resume_events, envelope = _events(resumed)
    path = state / "attempts" / attempt / "progress.jsonl"
    stored = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert stored == first_events + resume_events
    assert resume_events != stored
    assert envelope["result"]["attempt"] == attempt


def test_resume_engine_record_with_unknown_byte_total(tmp_path):
    env, _source, remote_home, state, transports = _direct_setup(tmp_path)
    source = Path(env["HOME"]) / "small-file"
    source.write_bytes(b"four")
    target = remote_home / "incoming" / "small-file"
    first = run_tool(
        ["copy", str(source), f"cluster1:{target}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.attempt_saved",
    )
    assert first.returncode == 86
    attempt = json.loads(first.stdout.splitlines()[0])["attempt"]
    record_path = state / "attempts" / attempt / "record.json"
    record = json.loads(record_path.read_text(encoding="utf-8"))
    record["sizes"]["bytes"] = None
    record_path.write_text(json.dumps(record) + "\n", encoding="utf-8")

    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)

    assert resumed.returncode == 0, resumed.stderr
    events, envelope = _events(resumed)
    transfer = [event for event in events if event["event"] == "transfer"]
    assert any(event["bytes_total"] is None for event in transfer)
    assert transfer[-1]["bytes_done"] == transfer[-1]["bytes_total"] == 4
    assert envelope["result"]["phase"] == "cleaned"
    stored = [
        json.loads(line)
        for line in (state / "attempts" / attempt / "progress.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    stored_transfer = [event for event in stored if event["event"] == "transfer"]
    assert stored_transfer[-1]["bytes_done"] == stored_transfer[-1]["bytes_total"] == 4
    assert target.read_bytes() == b"four"


def test_grown_source_progress_ends_at_measured_size_once(tmp_path):
    env, _source, remote_home, _state, transports = _direct_setup(tmp_path)
    source = Path(env["HOME"]) / "growing-file"
    source.write_bytes(b"four")
    target = remote_home / "incoming" / "growing-file"
    first = run_tool(
        ["copy", str(source), f"cluster1:{target}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.attempt_saved",
    )
    assert first.returncode == 86
    attempt = json.loads(first.stdout.splitlines()[0])["attempt"]
    source.write_bytes(b"123456789")

    resumed = run_tool(["resume", attempt, "--json"], env=env, transports=transports)

    assert resumed.returncode == 0, resumed.stderr
    events, _envelope = _events(resumed)
    transfer = [event for event in events if event["event"] == "transfer"]
    assert [event["bytes_done"] for event in transfer] == sorted(event["bytes_done"] for event in transfer)
    assert transfer[-1]["bytes_done"] == transfer[-1]["bytes_total"] == 9
    assert sum(event["bytes_done"] == event["bytes_total"] for event in transfer) == 1


def test_progress_writer_discards_torn_suffix(tmp_path):
    from hopcopy.progress import ProgressSink

    attempt = "20261206T120000Z-0123abcd"
    attempt_path = tmp_path / "attempts" / attempt
    attempt_path.mkdir(parents=True)
    progress_path = attempt_path / "progress.jsonl"
    earlier = {"event": "phase", "phase": "created"}
    progress_path.write_bytes((json.dumps(earlier) + '\n{"partial":').encode())
    sink = ProgressSink(attempt, tmp_path, False, io.StringIO(), "created")

    sink.emit("phase", "cleaned", None, None)

    rows = [json.loads(line) for line in progress_path.read_text(encoding="utf-8").splitlines()]
    assert [row["event"] for row in rows] == ["phase", "phase"]
    assert rows[-1]["phase"] == "cleaned"


def test_progress_file_failure_does_not_change_copy_envelope(tmp_path, monkeypatch, capsys):
    env, source, remote_home, state, transports = _direct_setup(tmp_path)
    target = remote_home / "incoming" / "file-failure"
    original_open = Path.open

    def fail_progress_open(path, *args, **kwargs):
        if path.name == "progress.jsonl":
            raise OSError("injected progress file failure")
        return original_open(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", fail_progress_open)
        status = _run_current_process(["copy", str(source), f"cluster1:{target}", "--json"], env, transports, patch)
    captured = capsys.readouterr()
    lines = captured.out.splitlines()
    envelope = json.loads(lines[-1])
    attempt = envelope["result"]["attempt"]
    record = json.loads((state / "attempts" / attempt / "record.json").read_text(encoding="utf-8"))

    assert status == 0
    assert envelope["ok"] is True
    assert record["phase"] == "cleaned"
    assert target.is_dir()
    assert len(lines) > 1


def test_closed_progress_stdout_does_not_stop_copy(tmp_path):
    env, source, remote_home, state, transports = _direct_setup(tmp_path)
    target = remote_home / "incoming" / "closed-stdout"
    environment = _launcher_environment(env, transports)
    read_fd, write_fd = os.pipe()
    os.close(read_fd)
    process = subprocess.Popen(
        [sys.executable, "-m", "support.launcher", "copy", str(source), f"cluster1:{target}", "--json"],
        cwd=ROOT / "tests",
        env=environment,
        stdout=write_fd,
        stderr=subprocess.PIPE,
        text=True,
    )
    os.close(write_fd)
    _stdout, stderr = process.communicate(timeout=60)
    attempts = list((state / "attempts").iterdir())
    record = json.loads((attempts[0] / "record.json").read_text(encoding="utf-8"))

    assert process.returncode in (0, 120), stderr
    assert record["phase"] == "cleaned"
    assert target.is_dir()
    events = [json.loads(line) for line in (attempts[0] / "progress.jsonl").read_text(encoding="utf-8").splitlines()]
    assert events[-1]["phase"] == "cleaned"


def test_progress_stderr_failure_does_not_prevent_file_events(tmp_path):
    from hopcopy.progress import ProgressSink

    class FailedTerminal:
        def isatty(self):
            return True

        def write(self, _value):
            raise OSError("terminal closed")

        def flush(self):
            raise OSError("terminal closed")

    attempt = "20261206T120000Z-0123abcd"
    (tmp_path / "attempts" / attempt).mkdir(parents=True)
    sink = ProgressSink(attempt, tmp_path, False, FailedTerminal(), "created")

    sink.emit("transfer", "created", 1, 2)
    sink.finish()

    event = json.loads((tmp_path / "attempts" / attempt / "progress.jsonl").read_text().strip())
    assert event["bytes_done"] == 1


def test_receive_file_progress_counts_only_successful_writes(tmp_path, monkeypatch):
    payload = b"x" * 65536
    stage = tmp_path / "stage-file"
    events = []

    def limited_write(output, block, _path):
        output.write(block[:4096])
        raise OSError(errno.EFBIG, "file size limit reached")

    monkeypatch.setattr(archive, "_write_stage_block", limited_write)
    with pytest.raises(OSError):
        archive.receive_file(
            io.BytesIO(payload),
            stage,
            mode=0o600,
            checkpoint=lambda _name: None,
            progress=lambda done, total: events.append((done, total)),
            bytes_total=len(payload),
        )

    assert stage.stat().st_size == 4096
    assert all(done < len(payload) for done, _total in events)


def test_already_present_saves_phase_event(tmp_path):
    env, source, remote_home, state, transports = _direct_setup(tmp_path)
    target = remote_home / "incoming" / "same"
    shutil.copytree(source, target, symlinks=True)

    proc = run_tool(
        ["copy", str(source), f"cluster1:{target}", "--if-exists", "same", "--json"],
        env=env,
        transports=transports,
    )

    assert proc.returncode == 0, proc.stderr
    events, envelope = _events(proc)
    assert envelope["result"]["outcome"] == "already_present"
    assert [event["event"] for event in events] == ["phase"]
    assert events[0]["phase"] == "created"
    stored = (state / "attempts" / envelope["result"]["attempt"] / "progress.jsonl").read_text()
    assert len(stored.splitlines()) == 1


def test_cleanup_published_saves_phase_to_file_without_printing_events(tmp_path):
    env, source, remote_home, state, transports = _direct_setup(tmp_path)
    target = remote_home / "incoming" / "cleanup-phase"
    first = run_tool(
        ["copy", str(source), f"cluster1:{target}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.published_saved",
    )
    assert first.returncode == 86
    attempt = json.loads(first.stdout.splitlines()[0])["attempt"]

    cleaned = run_tool(["cleanup", attempt, "--json"], env=env, transports=transports)

    assert cleaned.returncode == 0, cleaned.stderr
    assert len(cleaned.stdout.splitlines()) == 1
    envelope = json.loads(cleaned.stdout)
    assert envelope["result"]["cleanup"] == "done"
    record = json.loads((state / "attempts" / attempt / "record.json").read_text(encoding="utf-8"))
    assert record["phase"] == "cleaned"
    events = [
        json.loads(line)
        for line in (state / "attempts" / attempt / "progress.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert events[-1]["event"] == "phase"
    assert events[-1]["phase"] == "cleaned"


def _test_session(transport, *, package, modules, ops=("testops",)):
    return Session.open(
        transport,
        user=pwd.getpwuid(os.getuid()).pw_name,
        hostnames=["*"],
        package=package,
        modules=modules,
        ops=list(ops),
    )


def test_directory_pack_limits_frames_and_preserves_first_and_final_samples(tmp_path):
    source = tmp_path / "directory"
    source.mkdir()
    size = 4 * 1024 * 1024
    with (source / "file").open("wb") as stream:
        stream.truncate(size)
    work = workdir.work_create(str(tmp_path / "work"), "20261206T120000Z-0123abcd", "sender")
    transport = LocalProcessTransport(sys.executable, home=tmp_path, cwd=tmp_path)
    with _test_session(
        transport, package=endpoint_package.__name__, modules=endpoint_modules(endpoint_package), ops=("ops",)
    ) as session:
        received = []
        session.request(
            "pack_payload",
            {"path": str(source), "shape": "directory", "selection": None, "work_dir": work, "bytes_total": size},
            progress=lambda *sample: received.append(sample),
            timeout=10,
        )
    assert received[0] == ("pack", 0, size)
    assert received[-1] == ("pack", size, size)
    assert len(received) <= 45


@pytest.mark.parametrize("kind", ["in-process", "local-process"])
def test_progress_frames_deliver_in_order_and_are_optional(kind, tmp_path):
    source = TESTOPS.read_text(encoding="utf-8")
    if kind == "in-process":
        transport = InProcessTransport()
        package = "endpoint"
        modules = {}
    elif kind == "local-process":
        transport = LocalProcessTransport(sys.executable, home=tmp_path, cwd=tmp_path)
        package = endpoint_package.__name__
        modules = endpoint_modules(endpoint_package) | {"testops": source}
    with _test_session(transport, package=package, modules=modules) as session:
        received = []
        assert session.request("report_progress", progress=lambda *value: received.append(value)) == {"complete": True}
        assert received[0] == ("transfer", 0, 10)
        assert received[-1] == ("transfer", 10, 10)
        if kind == "in-process":
            assert received[1:-1] == [("transfer", 5, 10)]
        assert session.request("report_progress") == {"complete": True}


def test_progress_callback_exception_does_not_fail_session(tmp_path):
    source = TESTOPS.read_text(encoding="utf-8")
    transport = LocalProcessTransport(sys.executable, home=tmp_path, cwd=tmp_path)
    modules = endpoint_modules(endpoint_package) | {"testops": source}
    with _test_session(transport, package=endpoint_package.__name__, modules=modules) as session:

        def fail_callback(*_value):
            raise RuntimeError("progress callback failed")

        assert session.request("report_progress", progress=fail_callback) == {"complete": True}
        assert session.request("report_progress") == {"complete": True}


@pytest.mark.sshd
def test_progress_frames_work_over_private_ssh(tmp_path):
    source = TESTOPS.read_text(encoding="utf-8")
    with PrivateSSHServer(tmp_path / "sshd") as server:
        transport = SSHTransport(
            server.alias,
            ssh_config=server.ssh_config,
            fresh_login=True,
            login_shell=False,
            python=sys.executable,
        )
        modules = endpoint_modules(endpoint_package) | {"testops": source}
        with _test_session(transport, package=endpoint_package.__name__, modules=modules) as session:
            received = []
            assert session.request("report_progress", progress=lambda *value: received.append(value), timeout=20)
            assert received[0] == ("transfer", 0, 10)
            assert received[-1] == ("transfer", 10, 10)
            assert session.request("report_progress", timeout=20) == {"complete": True}


def test_live_progress_uses_terminal_stderr(tmp_path):
    env, source, remote_home, _state, transports = _direct_setup(tmp_path)
    transports_path = Path(env["HOME"]) / "transports.json"
    transports_path.write_text(json.dumps(transports), encoding="utf-8")
    env["HOPCOPY_TEST_TRANSPORTS"] = str(transports_path)
    env["PYTHONPATH"] = os.pathsep.join((str(ROOT / "src"), str(ROOT / "tests")))
    master, slave = pty.openpty()
    try:
        process = subprocess.Popen(
            [sys.executable, "-m", "support.launcher", "copy", str(source), f"cluster1:{remote_home}/incoming/live"],
            cwd=ROOT / "tests",
            env=env,
            stdout=subprocess.PIPE,
            stderr=slave,
        )
        os.close(slave)
        # Read the terminal while the child runs: macOS may drop unread output once the last slave descriptor closes.
        chunks = []

        def drain():
            while True:
                try:
                    block = os.read(master, 65536)
                except OSError:
                    return
                if not block:
                    return
                chunks.append(block)

        reader = threading.Thread(target=drain, daemon=True)
        reader.start()
        stdout, _ = process.communicate(timeout=60)
        reader.join(timeout=10)
        stderr = b"".join(chunks).decode("utf-8", "replace")
        assert process.returncode == 0, stdout.decode("utf-8", "replace")
        assert "HopCopy transfer:" in stderr
        assert "\x1b[2K" in stderr
    finally:
        os.close(master)
