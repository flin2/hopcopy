# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import re
from pathlib import Path

import pytest

from hopcopy.common.output import ToolError
from hopcopy.endpoint.checkpoint_names import ALL
from hopcopy.records import (
    append_journal,
    attempt_dir,
    attempt_lock,
    build_record,
    finish_request_attempt,
    finish_request_refused,
    is_attempt_id,
    load_record,
    new_attempt_id,
    record_path,
    reserve_request,
    save_record,
    scan_attempts,
    write_attempt_file,
)
from support.sites import tool_env


@pytest.fixture
def isolated_environment(tmp_path, monkeypatch):
    env = tool_env(tmp_path)
    for name in ("HOME", "XDG_CONFIG_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(name, env[name])
    return env


def _record(attempt=None):
    identity = {"account": "alice", "hostnames": ["cluster1.example"], "host_seen": "cluster1.example"}
    return build_record(
        attempt=attempt,
        created_at="2026-01-02T03:04:05Z",
        workstation="workstation.example",
        actor={
            "kind": "script",
            "login": "alice",
            "host": "workstation.example",
            "tool": None,
            "session": None,
            "model": None,
        },
        request_id="request-one",
        project="demo",
        run="run-17",
        source={"site": "cluster1", "path": "data/input", "identity": identity},
        destination={"site": "local", "path": "output/input", "identity": identity},
        shape="directory",
        selection=None,
        options={"if_exists": "refuse", "read_only": False, "yes_large": False, "direct": False, "reason": None},
        policy={
            "source": {"direct": "small"},
            "destination": {"direct": "small"},
            "route": {"direct": "small", "direct_max_bytes": 1048576, "fallback": "evidence"},
            "confirm_above_bytes": 1000,
        },
        route={"current": "direct", "reason": "small payload", "history": []},
    )


def _journal_entry(attempt):
    return {
        "schema": 1,
        "at": "2026-01-02T03:04:05Z",
        "attempt": attempt,
        "request_id": "request-one",
        "outcome": "failed",
        "exit": 4,
        "error": {"code": "unreachable", "message": "endpoint unavailable"},
        "source": {"site": "cluster1", "path": "data/input"},
        "destination": {"site": "local", "path": "output/input"},
        "route": "direct",
        "project": "demo",
        "run": "run-17",
        "actor": {"kind": "script", "login": "alice"},
        "workstation": "workstation.example",
    }


def test_attempt_id_uses_utc_timestamp_and_eight_hex_digits(isolated_environment):
    attempt = new_attempt_id()
    assert re.fullmatch(r"\d{8}T\d{6}Z-[0-9a-f]{8}", attempt)
    assert is_attempt_id(attempt)
    assert not is_attempt_id("20260102T030405Z-abc")
    assert not is_attempt_id("20260230T030405Z-0123abcd")
    assert not is_attempt_id("../20260102T030405Z-0123abcd")


def test_record_round_trips_through_atomic_save(isolated_environment):
    record = _record()
    path = save_record(record)
    assert path == record_path(record["attempt"])
    assert load_record(record["attempt"]) == record
    assert path.parent.stat().st_mode & 0o777 == 0o700


def test_attempt_file_is_written_atomically_in_private_attempt_directory(isolated_environment):
    attempt = new_attempt_id()

    path = write_attempt_file(attempt, "receipt.json", b'{"schema":1}\n')

    assert path == attempt_dir(attempt) / "receipt.json"
    assert path.read_bytes() == b'{"schema":1}\n'
    assert path.stat().st_mode & 0o777 == 0o600
    assert path.parent.stat().st_mode & 0o777 == 0o700
    assert sorted(item.name for item in path.parent.iterdir()) == ["receipt.json"]


@pytest.mark.parametrize("name", ["../record.json", "record.json", "", "."])
def test_attempt_file_rejects_unsafe_names(isolated_environment, name):
    with pytest.raises(ValueError, match="safe basename"):
        write_attempt_file(new_attempt_id(), name, b"data")


def test_record_with_null_request_id_round_trips(isolated_environment):
    record = _record()
    record["request_id"] = None
    path = save_record(record)
    assert load_record(path) == record


def test_unknown_record_schema_is_refused(isolated_environment):
    record = _record()
    path = save_record(record)
    value = json.loads(path.read_text(encoding="utf-8"))
    value["schema"] = 2
    path.write_text(json.dumps(value), encoding="utf-8")
    with pytest.raises(ToolError) as caught:
        load_record(record["attempt"])
    assert (caught.value.code, caught.value.exit_class) == ("record_unsupported", "refused")


def test_scan_names_a_corrupt_record(isolated_environment):
    record = _record()
    path = save_record(record)
    path.write_text("{broken", encoding="utf-8")
    records, unreadable = scan_attempts()
    assert records == []
    assert unreadable == [record["attempt"]]


def test_second_attempt_lock_holder_gets_busy(isolated_environment):
    record = _record()
    save_record(record)
    directory = attempt_dir(record["attempt"])
    with attempt_lock(directory):
        with pytest.raises(ToolError) as caught:
            with attempt_lock(directory):
                pass
    assert (caught.value.code, caught.value.exit_class) == ("busy", "refused")
    assert caught.value.fix == f"hopcopy show {record['attempt']}"


def test_request_id_maps_to_one_outcome(isolated_environment):
    reserved_attempt = new_attempt_id()
    first, created = reserve_request("request/with:punctuation", reserved_attempt)
    second, created_again = reserve_request("request/with:punctuation", new_attempt_id())
    assert created is True
    assert created_again is False
    assert second == first

    envelope = {"schema": 1, "ok": False, "result": None, "error": {"code": "destination_exists"}}
    refused = finish_request_refused("request/with:punctuation", envelope, 3)
    assert refused["state"] == "refused"
    assert refused["refusal"] == {"envelope": envelope, "exit": 3}
    assert reserve_request("request/with:punctuation", new_attempt_id())[0] == refused

    finished = finish_request_attempt("request/with:punctuation", reserved_attempt)
    assert finished["state"] == "attempt"
    assert finished["refusal"] is None
    assert reserve_request("request/with:punctuation", new_attempt_id())[0] == finished


def test_explicit_record_uses_its_directory_for_lock_state_and_journal(isolated_environment, tmp_path):
    record = _record()
    path = save_record(record)
    loaded = load_record(path)
    assert loaded == record

    with attempt_lock(path.parent):
        with pytest.raises(ToolError, match="locked"):
            with attempt_lock(path.parent):
                pass

    state_root = Path(isolated_environment["XDG_STATE_HOME"]) / "hopcopy"
    alternate_root = tmp_path / "alternate-state"
    append_journal(_journal_entry(record["attempt"]), state_dir=state_root)
    journal = state_root / "journal.jsonl"
    assert json.loads(journal.read_text(encoding="utf-8").splitlines()[0]) == _journal_entry(record["attempt"])
    assert not alternate_root.exists()


def test_checkpoint_names_match_public_document(isolated_environment):
    document = Path(__file__).parents[1] / "docs" / "checkpoints.md"
    names = re.findall(r"^\| `((?:ctl|ep)\.[^`]+)` \|", document.read_text(encoding="utf-8"), re.MULTILINE)
    assert names == list(ALL)
    assert len(names) == 32
