# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO
from pathlib import Path

from hopcopy.cli import main
from hopcopy.common import config
from hopcopy.history import apply, plan
from hopcopy.records import attempt_dir, attempt_lock, build_record, save_record


def _record(index, *, status="closed", cleanup="none", publication_state="not_published", age_days=12):
    updated = datetime.now(UTC).replace(microsecond=0) - timedelta(days=age_days)
    timestamp = updated.strftime("%Y-%m-%dT%H:%M:%SZ")
    attempt_time = updated.strftime("%Y%m%dT%H%M%SZ")
    return build_record(
        attempt=f"{attempt_time}-{index:08x}",
        created_at=timestamp,
        status=status,
        phase="cleaned" if status != "open" else "created",
        cleanup=cleanup,
        publication={"method": None, "state": publication_state, "destination": None, "receipt": None},
        source={
            "site": "workstation",
            "path": "/source",
            "identity": {"account": "alice", "hostnames": [], "host_seen": "source.example"},
        },
        destination={
            "site": "cluster1",
            "path": "/destination",
            "identity": {"account": "alice", "hostnames": [], "host_seen": "destination.example"},
        },
        shape="file",
        options={"if_exists": "refuse", "read_only": False, "yes_large": False, "direct": False, "reason": None},
        policy={
            "source": {},
            "destination": {},
            "route": {"direct": "small", "direct_max_bytes": 1024, "fallback": "evidence"},
            "confirm_above_bytes": None,
        },
        route={"current": "direct", "reason": "test", "history": []},
        actor={"kind": "person", "login": "alice", "host": "workstation", "tool": None, "session": None, "model": None},
    )


def _save(state, index, **kwargs):
    record = _record(index, **kwargs)
    save_record(record, state)
    # save_record stamps updated_at; retain a known old age for the fixture.
    record["updated_at"] = record["created_at"]
    (attempt_dir(record["attempt"], state) / "record.json").write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    (attempt_dir(record["attempt"], state) / "lock").write_bytes(b"lock\n")
    return record


def _setup(tmp_path, monkeypatch, *, log_days=7):
    state = tmp_path / "state"
    monkeypatch.setattr(config, "state_dir", lambda _env=None: state)
    config_home = tmp_path / "config"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    if log_days is not None:
        config_dir = config_home / "hopcopy"
        config_dir.mkdir(parents=True)
        (config_dir / "config.toml").write_text(f"[history]\nlog_days = {log_days}\n", encoding="utf-8")
    return state


def _snapshot(root):
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file() and not path.is_symlink()
    }


def _add_logs(state, record, *, log=b"log\n", progress=b"progress\n", detached=None):
    directory = attempt_dir(record["attempt"], state)
    if log is not None:
        (directory / "log.jsonl").write_bytes(log)
    if progress is not None:
        (directory / "progress.jsonl").write_bytes(progress)
    if detached is not None:
        (directory / "detached.log").write_bytes(detached)


def test_plan_and_apply_remove_only_old_settled_logs(tmp_path, monkeypatch):
    state = _setup(tmp_path, monkeypatch)
    expired = _save(state, 1)
    _add_logs(state, expired, detached=b"detached\n")
    directory = attempt_dir(expired["attempt"], state)
    for name, content in (
        ("receipt.json", b"receipt"),
        ("manifest.json", b"manifest"),
        ("lock", b"lock"),
        ("other", b"other"),
    ):
        (directory / name).write_bytes(content)
    abandoned = _save(state, 6, status="abandoned", age_days=9)
    _add_logs(state, abandoned, log=None, progress=b"abandoned progress\n")
    recent = _save(state, 2, age_days=2)
    _add_logs(state, recent)
    opened = _save(state, 3, status="open")
    _add_logs(state, opened)
    uncertain = _save(state, 4, publication_state="uncertain")
    _add_logs(state, uncertain)
    cleanup = _save(state, 5, cleanup="pending")
    _add_logs(state, cleanup)
    (state / "journal.jsonl").parent.mkdir(parents=True, exist_ok=True)
    (state / "journal.jsonl").write_bytes(b"journal\n")
    before = _snapshot(state)

    preview = plan()
    assert [item["attempt"] for item in preview["items"]] == [expired["attempt"], abandoned["attempt"]]
    assert preview["items"][0]["files"] == [
        {"name": "log.jsonl", "bytes": len(b"log\n")},
        {"name": "progress.jsonl", "bytes": len(b"progress\n")},
        {"name": "detached.log", "bytes": len(b"detached\n")},
    ]
    assert preview["items"][1]["files"] == [{"name": "progress.jsonl", "bytes": len(b"abandoned progress\n")}]
    assert preview["total_bytes"] == len(b"log\nprogress\ndetached\nabandoned progress\n")

    result = apply()
    assert result["removed"] == [
        {
            "attempt": expired["attempt"],
            "files": ["log.jsonl", "progress.jsonl", "detached.log"],
            "bytes": len(b"log\nprogress\ndetached\n"),
        },
        {"attempt": abandoned["attempt"], "files": ["progress.jsonl"], "bytes": len(b"abandoned progress\n")},
    ]
    assert {item["reason"] for item in result["skipped"]} == {"too_recent", "open", "uncertain", "cleanup_pending"}
    after = _snapshot(state)
    assert {
        key: value
        for key, value in before.items()
        if key
        not in {
            f"attempts/{expired['attempt']}/log.jsonl",
            f"attempts/{expired['attempt']}/progress.jsonl",
            f"attempts/{expired['attempt']}/detached.log",
            f"attempts/{abandoned['attempt']}/progress.jsonl",
        }
    } == after
    assert not (directory / "log.jsonl").exists()
    assert not (directory / "progress.jsonl").exists()
    assert apply()["removed"] == []


def test_plan_skips_a_busy_attempt_without_creating_files(tmp_path, monkeypatch):
    state = _setup(tmp_path, monkeypatch)
    record = _save(state, 1)
    _add_logs(state, record)
    directory = attempt_dir(record["attempt"], state)

    with attempt_lock(directory):
        before = _snapshot(state)
        preview = plan()
        assert preview["items"] == []
        assert preview["total_bytes"] == 0
        assert _snapshot(state) == before

    preview = plan()
    assert [item["attempt"] for item in preview["items"]] == [record["attempt"]]
    assert preview["total_bytes"] == len(b"log\nprogress\n")

    (directory / "lock").unlink()
    before = _snapshot(state)
    assert plan() == preview
    assert _snapshot(state) == before


def test_apply_skips_busy_and_rechecks_record_after_plan(tmp_path, monkeypatch):
    state = _setup(tmp_path, monkeypatch)
    busy = _save(state, 1)
    _add_logs(state, busy)
    reopening = _save(state, 2)
    _add_logs(state, reopening)
    assert len(plan()["items"]) == 2

    reopening_dir = attempt_dir(reopening["attempt"], state)
    original_lock = attempt_lock

    class ReopenBeforeLock:
        def __enter__(self):
            document = json.loads((reopening_dir / "record.json").read_text(encoding="utf-8"))
            document["status"] = "open"
            document["phase"] = "created"
            (reopening_dir / "record.json").write_text(json.dumps(document), encoding="utf-8")
            self.lock = original_lock(reopening_dir)
            self.lock.__enter__()

        def __exit__(self, kind, value, traceback):
            return self.lock.__exit__(kind, value, traceback)

    # Keep the real busy lock held while apply tries it, and reopen the other record after scanning.
    import hopcopy.history as history

    def controlled_lock(directory):
        if Path(directory).name == busy["attempt"]:
            return original_lock(directory)
        return ReopenBeforeLock()

    monkeypatch.setattr(history, "attempt_lock", controlled_lock)
    with original_lock(attempt_dir(busy["attempt"], state)):
        result = apply()
    assert result["removed"] == []
    assert {item["attempt"]: item["reason"] for item in result["skipped"]} == {
        busy["attempt"]: "busy",
        reopening["attempt"]: "open",
    }


def test_apply_reports_open_without_trying_its_held_lock(tmp_path, monkeypatch):
    state = _setup(tmp_path, monkeypatch)
    opened = _save(state, 1, status="open")
    _add_logs(state, opened)

    import hopcopy.history as history

    original_lock = attempt_lock
    attempted = []

    def observed_lock(directory):
        if Path(directory).name == opened["attempt"]:
            attempted.append(opened["attempt"])
        return original_lock(directory)

    monkeypatch.setattr(history, "attempt_lock", observed_lock)
    with original_lock(attempt_dir(opened["attempt"], state)):
        result = apply()

    assert result["skipped"] == [{"attempt": opened["attempt"], "reason": "open"}]
    assert attempted == []


def test_missing_retention_and_unreadable_records_are_reported(tmp_path, monkeypatch):
    state = _setup(tmp_path, monkeypatch, log_days=None)
    record = _save(state, 1)
    _add_logs(state, record)
    unreadable = "20260101T000000Z-deadbeef"
    bad_directory = state / "attempts" / unreadable
    bad_directory.mkdir(parents=True)
    (bad_directory / "record.json").write_text("not json", encoding="utf-8")

    preview = plan()
    result = apply()
    assert preview["log_days"] is None
    assert preview["items"] == []
    assert "not configured" in preview["reason"]
    assert result["removed"] == []
    assert "not configured" in result["reason"]
    assert unreadable in preview["unreadable"]
    assert unreadable in result["unreadable"]
    assert (attempt_dir(record["attempt"], state) / "log.jsonl").exists()

    output = StringIO()
    with redirect_stdout(output):
        assert main(["history", "plan", "--json"]) == 0
    assert "not configured" in json.loads(output.getvalue())["result"]["reason"]


def test_apply_does_not_follow_or_remove_symlink_logs(tmp_path, monkeypatch):
    state = _setup(tmp_path, monkeypatch)
    record = _save(state, 1)
    outside = tmp_path / "outside.jsonl"
    outside.write_bytes(b"external log contents")
    symlink = attempt_dir(record["attempt"], state) / "log.jsonl"
    symlink.symlink_to(outside)

    assert plan()["items"] == []
    result = apply()
    assert result["removed"] == []
    assert result["skipped"] == [{"attempt": record["attempt"], "reason": "unsafe_file"}]
    assert symlink.is_symlink()
    assert outside.read_bytes() == b"external log contents"
