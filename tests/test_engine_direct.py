# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import pwd
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hopcopy import engine, plan
from hopcopy.cli import build_parser
from hopcopy.common.output import ToolError
from hopcopy.common.transport import LocalProcessTransport
from support.launcher import ROOT, run_tool
from support.sites import stand_in_home, tool_env, write_site
from support.trees import make_tree, snapshot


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
    write_site(
        env,
        "workstation",
        user=user,
        alias="local",
        tables={"work": {"parents": [str(local_work)]}, "route": {"direct": "small"}},
    )
    write_site(
        env,
        "cluster1",
        user=user,
        tables={"work": {"parents": [str(remote_work)]}, "route": {"direct": "small"}},
    )
    config = Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "config.toml"
    config.write_text('[alias]\nworkstation = "local"\n', encoding="utf-8")
    source = make_tree(local_home / "source")
    state = Path(env["XDG_STATE_HOME"]) / "hopcopy"
    transport = {"cluster1": {"kind": "local-process", "python": sys.executable, "home": str(remote_home)}}
    return env, source, remote_home, remote_work, state, transport


def _result(proc):
    assert proc.stdout.strip(), proc.stderr
    return json.loads(proc.stdout.splitlines()[-1])


@pytest.mark.parametrize("shape", ["directory", "selection", "file", "empty_file"])
def test_direct_push_publishes_verified_copy_and_cleans_work(tmp_path, shape):
    env, source, remote_home, remote_work, state, transports = _setup(tmp_path)
    destination = remote_home / "incoming" / "copied"
    if shape == "selection":
        expected = snapshot(source)
        args = ["--only", "nested/space name.txt", "--only", "empty dir"]
    elif shape in ("file", "empty_file"):
        source = source / ("empty file" if shape == "empty_file" else "private.txt")
        expected = {"copied": snapshot(source.parent)[source.name]}
        args = []
    else:
        expected = snapshot(source)
        args = []

    proc = run_tool(
        ["copy", str(source), f"cluster1:{destination}", *args, "--json"],
        env=env,
        transports=transports,
    )

    assert proc.returncode == 0, proc.stderr
    result = _result(proc)["result"]
    assert result["outcome"] == "published"
    assert result["route"] == "direct"
    assert result["route_reason"] == "small_payload"
    if shape == "selection":
        actual = snapshot(destination)
        assert set(actual) == {"nested", "nested/space name.txt", "empty dir"}
    elif shape in ("file", "empty_file"):
        assert snapshot(destination.parent)[destination.name] == expected["copied"]
    else:
        assert snapshot(destination) == expected
    attempt = result["attempt"]
    attempt_path = state / "attempts" / attempt
    assert json.loads((attempt_path / "receipt.json").read_text(encoding="utf-8"))["attempt"] == attempt
    assert json.loads((attempt_path / "manifest.json").read_text(encoding="utf-8"))["schema"] == 1
    assert not list(remote_work.glob(attempt + ".*"))
    assert not list((Path(env["HOME"]) / "work").glob(attempt + ".*"))
    assert len((state / "journal.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_repeated_request_id_returns_original_attempt_without_creating_a_second(tmp_path):
    env, source, remote_home, remote_work, state, transports = _setup(tmp_path)
    target = f"cluster1:{remote_home}/incoming/copy"
    first = run_tool(
        ["copy", str(source), target, "--request-id", "caller-1", "--json"], env=env, transports=transports
    )
    second = run_tool(
        ["copy", str(source), target, "--request-id", "caller-1", "--json"], env=env, transports=transports
    )

    assert first.returncode == second.returncode == 0, (first.stderr, second.stderr)
    first_result = _result(first)["result"]
    second_result = _result(second)["result"]
    assert second_result["attempt"] == first_result["attempt"]
    assert len(list((state / "attempts").iterdir())) == 1
    assert not list(remote_work.glob(first_result["attempt"] + ".*"))
    assert len((state / "journal.jsonl").read_text(encoding="utf-8").splitlines()) == 1


@pytest.mark.parametrize("first_outcome", ["published", "refused"])
def test_overlapping_request_plans_use_one_outcome(tmp_path, monkeypatch, first_outcome):
    env, source, remote_home, _work, state, _transports = _setup(tmp_path)
    for key in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(key, env[key])
    open_session = plan.open_endpoint_session

    def open_stand_in(site, config):
        if site.key == "cluster1":
            return open_session(site, config, transport=LocalProcessTransport(sys.executable, home=str(remote_home)))
        return open_session(site, config)

    monkeypatch.setattr(plan, "open_endpoint_session", open_stand_in)
    parser = build_parser()
    first, second = [remote_home / "incoming" / name for name in ("first", "second")]
    args = ["copy", str(source)]
    first_plan = plan.build_plan(parser.parse_args([*args, f"cluster1:{first}", "--request-id", "overlap"]))
    second_plan = None
    transfers = []
    channel_copy = engine._channel_copy

    def count_transfer(*args):
        transfers.append(True)
        return channel_copy(*args)

    monkeypatch.setattr(engine, "_channel_copy", count_transfer)
    try:
        second_args = parser.parse_args([*args, f"cluster1:{second}", "--request-id", "overlap"])
        if first_outcome == "refused":
            second.mkdir()
            with pytest.raises(ToolError) as original:
                plan.build_plan(second_args)
            with pytest.raises(ToolError) as replay:
                engine.run_copy(first_plan)
            assert original.value.code == replay.value.code == "destination_exists"
            assert original.value.message == replay.value.message
            assert not first.exists()
            assert not list(second.iterdir())
            assert not transfers
        else:
            second_plan = plan.build_plan(second_args)
            assert first_plan.attempt_id == second_plan.attempt_id
            original_result = engine.run_copy(first_plan)
            replay_result = engine.run_copy(second_plan)
            assert replay_result == original_result
            assert snapshot(first) == snapshot(source)
            assert not second.exists()
            assert len(transfers) == 1
    finally:
        first_plan.close()
        if second_plan is not None:
            second_plan.close()
    journal = [json.loads(line) for line in (state / "journal.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [entry["outcome"] for entry in journal] == [first_outcome]


@pytest.mark.parametrize("refused", [False, True])
def test_final_request_replays_with_emptied_or_missing_selection_file(tmp_path, refused):
    env, source, remote_home, _work, state, transports = _setup(tmp_path)
    selection = tmp_path / "files"
    selection.write_text("private.txt\n", encoding="utf-8")
    destination = remote_home / "incoming" / "copy"
    if refused:
        destination.mkdir()
    args = ["copy", str(source), f"cluster1:{destination}", "--request-id", "selection", "--files-from", str(selection)]
    original = run_tool([*args, "--json"], env=env, transports=transports)
    assert original.returncode == (3 if refused else 0), original.stderr
    selection.write_text("", encoding="utf-8")
    changed = run_tool([*args, "--json"], env=env, transports=transports)
    selection.unlink()
    missing = run_tool([*args, "--json"], env=env, transports=transports)

    assert changed.returncode == missing.returncode == original.returncode
    assert _result(changed) == _result(missing) == _result(original)
    assert len((state / "journal.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_read_only_publication_removes_write_bits(tmp_path):
    env, source, remote_home, _remote_work, _state, transports = _setup(tmp_path)
    destination = remote_home / "incoming" / "readonly"
    proc = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--read-only", "--json"], env=env, transports=transports
    )
    assert proc.returncode == 0, proc.stderr
    assert all(not (Path(destination) / relative).stat().st_mode & 0o222 for relative in (".", "private.txt"))


def test_direct_pull_and_site_to_site_use_receiver_work_directory(tmp_path):
    env, _local_source, first_home, first_work, state, transports = _setup(tmp_path)
    second_home = stand_in_home(tmp_path, "cluster2-home")
    second_work = second_home / "work"
    second_work.mkdir()
    (second_home / "incoming").mkdir()
    write_site(
        env,
        "cluster2",
        user=pwd.getpwuid(os.getuid()).pw_name,
        tables={"work": {"parents": [str(second_work)]}, "route": {"direct": "small"}},
    )
    transports["cluster2"] = {"kind": "local-process", "python": sys.executable, "home": str(second_home)}
    source = make_tree(first_home / "outgoing")
    local_destination = Path(env["HOME"]) / "incoming"
    local_destination.mkdir()

    pull = run_tool(
        ["copy", f"cluster1:{source}", str(local_destination / "pulled"), "--json"], env=env, transports=transports
    )
    pull_file = run_tool(
        [
            "copy",
            f"cluster1:{source / 'private.txt'}",
            str(local_destination / "pulled-file"),
            "--json",
        ],
        env=env,
        transports=transports,
    )
    pull_empty = run_tool(
        [
            "copy",
            f"cluster1:{source / 'empty file'}",
            str(local_destination / "pulled-empty"),
            "--json",
        ],
        env=env,
        transports=transports,
    )
    remote_copy = run_tool(
        [
            "copy",
            f"cluster1:{source}",
            f"cluster2:{second_home}/incoming/copied",
            "--json",
        ],
        env=env,
        transports=transports,
    )
    remote_selection = run_tool(
        [
            "copy",
            f"cluster1:{source}",
            f"cluster2:{second_home}/incoming/selected",
            "--only",
            "nested/space name.txt",
            "--json",
        ],
        env=env,
        transports=transports,
    )

    assert pull.returncode == 0, pull.stderr
    assert pull_file.returncode == 0, pull_file.stderr
    assert pull_empty.returncode == 0, pull_empty.stderr
    assert remote_copy.returncode == 0, remote_copy.stderr
    assert remote_selection.returncode == 0, remote_selection.stderr
    assert snapshot(local_destination / "pulled") == snapshot(source)
    assert (local_destination / "pulled-file").read_bytes() == (source / "private.txt").read_bytes()
    assert (local_destination / "pulled-empty").read_bytes() == b""
    assert snapshot(second_home / "incoming" / "copied") == snapshot(source)
    assert set(snapshot(second_home / "incoming" / "selected")) == {"nested", "nested/space name.txt"}
    assert not list(first_work.glob("*.receiver"))
    assert not list(second_work.glob("*.receiver"))
    assert not list((Path(env["HOME"]) / "work").glob("*.receiver"))
    assert len((state / "journal.jsonl").read_text(encoding="utf-8").splitlines()) == 5
    for attempt in (state / "attempts").iterdir():
        assert {path.name for path in attempt.iterdir()} == {
            "lock",
            "record.json",
            "log.jsonl",
            "receipt.json",
            "manifest.json",
            "progress.jsonl",
        }


def test_refused_request_id_returns_stored_refusal(tmp_path):
    env, source, remote_home, _remote_work, state, transports = _setup(tmp_path)
    bad_source = source / "missing"
    target = f"cluster1:{remote_home}/incoming/missing"
    first = run_tool(
        ["copy", str(bad_source), target, "--request-id", "refusal-1", "--json"], env=env, transports=transports
    )
    second = run_tool(
        ["copy", str(source), target, "--request-id", "refusal-1", "--json"], env=env, transports=transports
    )

    assert first.returncode == second.returncode == 3
    assert _result(first) == _result(second)
    assert _result(first)["error"]["code"] == "unsupported_source"
    assert not list(state.glob("attempts/*"))
    assert len((state / "journal.jsonl").read_text(encoding="utf-8").splitlines()) == 1


def test_repeated_request_id_with_open_attempt_returns_resume_instruction(tmp_path):
    env, source, remote_home, remote_work, state, transports = _setup(tmp_path)
    target = f"cluster1:{remote_home}/incoming/open"
    first = run_tool(
        ["copy", str(source), target, "--request-id", "open-1", "--json"],
        env=env,
        transports=transports,
        test="corrupt_receiver=1",
    )
    first_attempt = _result(first)["result"]["attempt"]
    workdir = next(remote_work.glob(first_attempt + ".receiver"))
    before = snapshot(workdir)

    second = run_tool(["copy", str(source), target, "--request-id", "open-1", "--json"], env=env, transports=transports)

    assert first.returncode == 1
    assert second.returncode == 6
    result = _result(second)
    assert result["error"]["code"] == "attempt_open"
    assert result["result"]["attempt"] == first_attempt
    assert result["error"]["fix"] == f"hopcopy resume {first_attempt}"
    assert snapshot(workdir) == before
    assert len(list((state / "attempts").iterdir())) == 1


def test_receiver_corruption_is_a_verification_mismatch(tmp_path):
    env, source, remote_home, _remote_work, state, transports = _setup(tmp_path)
    proc = run_tool(
        ["copy", str(source), f"cluster1:{remote_home}/incoming/corrupt", "--json"],
        env=env,
        transports=transports,
        test="corrupt_receiver=1",
    )

    assert proc.returncode == 1
    envelope = _result(proc)
    assert envelope["error"]["code"] == "verification_mismatch"
    assert envelope["result"]["attempt"]
    record = json.loads((state / "attempts" / envelope["result"]["attempt"] / "record.json").read_text())
    assert record["errors"][-1]["code"] == "verification_mismatch"


def test_changed_single_file_is_classified_as_source_changed(tmp_path):
    env, source, remote_home, _remote_work, state, transports = _setup(tmp_path)
    source_file = source / "private.txt"
    proc = run_tool(
        ["copy", str(source_file), f"cluster1:{remote_home}/incoming/changed", "--json"],
        env=env,
        transports=transports,
        test="corrupt_receiver=1,change_source_after_send=1",
    )

    assert proc.returncode == 1
    envelope = _result(proc)
    assert envelope["error"]["code"] == "source_changed"
    assert envelope["result"]["attempt"]
    assert not (remote_home / "incoming" / "changed").exists()


def test_vanished_source_during_stream_is_a_source_change(tmp_path):
    env, source, remote_home, _remote_work, _state, transports = _setup(tmp_path)
    source_file = source / "private.txt"
    proc = run_tool(
        ["copy", str(source_file), f"cluster1:{remote_home}/incoming/vanished", "--json"],
        env=env,
        transports=transports,
        test="vanish_source_before_send=1",
    )

    assert proc.returncode == 1
    assert _result(proc)["error"]["code"] == "source_changed"
    assert not (remote_home / "incoming" / "vanished").exists()


@pytest.mark.parametrize(("signum", "expected_status"), [(signal.SIGINT, 130), (signal.SIGTERM, 143)])
def test_interrupt_during_transfer_saves_attempt_result_and_record(tmp_path, signum, expected_status):
    env, source, remote_home, _remote_work, state, transports = _setup(tmp_path)
    transport_path = Path(env["HOME"]) / "transports.json"
    transport_path.write_text(json.dumps(transports), encoding="utf-8")
    marker = tmp_path / "sender-sleeping"
    environment = dict(env)
    environment.update(
        HOPCOPY_TEST=f"sender_sleep=5,sender_sleep_marker={marker}",
        HOPCOPY_TEST_TRANSPORTS=str(transport_path),
        PYTHONPATH=os.pathsep.join((str(ROOT / "src"), str(ROOT / "tests"))),
    )
    process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "support.launcher",
            "copy",
            str(source),
            f"cluster1:{remote_home}/incoming/interrupted",
            "--json",
        ],
        cwd=ROOT / "tests",
        env=environment,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 10
    while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert marker.exists(), "sender did not enter its test sleep"
    process.send_signal(signum)
    stdout, stderr = process.communicate(timeout=20)

    assert process.returncode == expected_status, stderr
    response = json.loads(stdout.splitlines()[-1])
    attempt = response["result"]["attempt"]
    assert response["error"]["code"] == "interrupted"
    assert response["result"]["next"] == f"hopcopy resume {attempt}"
    record = json.loads((state / "attempts" / attempt / "record.json").read_text(encoding="utf-8"))
    assert record["errors"][-1]["code"] == "interrupted"


def test_pull_from_read_only_source_directory_does_not_write_to_source(tmp_path):
    env, _source, remote_home, _remote_work, _state, transports = _setup(tmp_path)
    sealed = remote_home / "sealed"
    sealed.mkdir()
    evidence = sealed / "evidence.csv"
    evidence.write_text("a,b\n1,2\n", encoding="utf-8")
    sealed.chmod(0o555)
    destination = Path(env["HOME"]) / "evidence.csv"
    try:
        proc = run_tool(["copy", f"cluster1:{evidence}", str(destination), "--json"], env=env, transports=transports)
        assert proc.returncode == 0, proc.stderr
        assert destination.read_text(encoding="utf-8") == "a,b\n1,2\n"
        assert sorted(path.name for path in sealed.iterdir()) == ["evidence.csv"]
        assert sealed.stat().st_mode & 0o777 == 0o555
    finally:
        sealed.chmod(0o755)


@pytest.mark.parametrize(
    ("checkpoint", "shape", "request_id"),
    [
        ("ctl.request_saved", "directory", True),
        ("ctl.attempt_saved", "directory", False),
        ("ctl.work_recorded", "directory", False),
        ("ctl.work_created", "directory", False),
        ("ep.pack_partial", "directory", False),
        ("ctl.transfer_done", "directory", False),
        ("ctl.transferred_saved", "directory", False),
        ("ep.unpack_partial", "directory", False),
        ("ep.file_partial", "file", False),
        ("ctl.verified_done", "directory", False),
        ("ctl.verified_saved", "directory", False),
        ("ctl.published_done", "directory", False),
        ("ctl.published_saved", "directory", False),
        ("ctl.cleaned_done", "directory", False),
        ("ctl.cleaned_saved", "directory", False),
    ],
)
def test_direct_checkpoints_stop_at_their_named_moment(tmp_path, checkpoint, shape, request_id):
    env, source, remote_home, _remote_work, _state, transports = _setup(tmp_path)
    if shape == "file":
        source = source / "private.txt"
    args = ["copy", str(source), f"cluster1:{remote_home}/incoming/checkpoint", "--json"]
    if request_id:
        args.extend(["--request-id", "checkpoint-request"])

    proc = run_tool(args, env=env, transports=transports, test=f"checkpoint={checkpoint}")

    assert proc.returncode == 86, (checkpoint, proc.stdout, proc.stderr)


def test_record_freezes_publication_method_and_receiver_work_directory(tmp_path):
    env, source, remote_home, remote_work, state, transports = _setup(tmp_path)
    proc = run_tool(
        ["copy", str(source), f"cluster1:{remote_home}/incoming/planned", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.work_recorded",
    )

    assert proc.returncode == 86
    record = json.loads(next((state / "attempts").glob("*/record.json")).read_text(encoding="utf-8"))
    work_dir = next(item for item in record["owned"] if item["kind"] == "work_dir")
    assert work_dir["location"].startswith(str(remote_work))
    assert record["publication"]["method"] in ("rename", "reserve")
