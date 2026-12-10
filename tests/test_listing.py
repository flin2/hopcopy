# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
from contextlib import redirect_stdout
from datetime import UTC, datetime, timedelta
from io import StringIO

import pytest

from hopcopy.cli import main
from hopcopy.common import config
from hopcopy.common.output import ToolError, render_result
from hopcopy.reads import ls
from hopcopy.records import build_record, save_record


def _record(
    index,
    *,
    created_at,
    project="demo",
    source_site="workstation",
    destination_site="cluster1",
    size=0,
    status="closed",
    cleanup="none",
    publication_state="not_published",
):
    attempt_time = datetime.strptime(created_at, "%Y-%m-%dT%H:%M:%SZ").strftime("%Y%m%dT%H%M%SZ")
    return build_record(
        attempt=f"{attempt_time}-{index:08x}",
        created_at=created_at,
        project=project,
        source={
            "site": source_site,
            "path": "/source",
            "identity": {"account": "alice", "hostnames": [], "host_seen": "source.example"},
        },
        destination={
            "site": destination_site,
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
        status=status,
        phase="created" if status == "open" else "cleaned",
        cleanup=cleanup,
        publication={"method": None, "state": publication_state, "destination": None, "receipt": None},
        sizes={"bytes": size, "files": 1},
    )


def _save(state_dir, index, **kwargs):
    record = _record(index, **kwargs)
    save_record(record, state_dir)
    return record


def _items(result):
    return [item["attempt"] for item in result["items"]]


def _run_cli(*arguments):
    output = StringIO()
    with redirect_stdout(output):
        exit_code = main(["ls", *arguments, "--json"])
    assert exit_code == 0
    return json.loads(output.getvalue())["result"]


def test_default_lists_recent_and_attention_once_in_newest_order(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setattr(config, "state_dir", lambda: state)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    records = []
    for index in range(1, 23):
        records.append(
            _save(
                state,
                index,
                created_at=(base + timedelta(minutes=index)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                status="open" if index == 1 else "closed",
            )
        )

    result = ls()
    attempts = _items(result)
    expected = [
        record["attempt"]
        for record in sorted(records, key=lambda item: (item["created_at"], item["attempt"]), reverse=True)
        if record["status"] == "open"
        or record in sorted(records, key=lambda item: (item["created_at"], item["attempt"]), reverse=True)[:20]
    ]
    assert attempts == expected
    assert len(attempts) == len(set(attempts)) == 21
    assert result["cursor"] is None
    assert _items(ls(needs_attention=True)) == [records[0]["attempt"]]


def test_filters_alone_and_combined(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setattr(config, "state_dir", lambda: state)
    records = [
        _save(state, 1, created_at="2026-01-01T00:00:00Z", size=1024, status="open"),
        _save(state, 2, created_at="2026-01-02T00:00:00Z", size=500, source_site="cluster2"),
        _save(
            state,
            3,
            created_at="2026-01-03T00:00:00Z",
            project="other",
            source_site="cluster2",
            destination_site="cluster3",
            size=2048,
            publication_state="uncertain",
        ),
        _save(state, 4, created_at="2026-01-04T00:00:00Z", size=None, source_site="cluster3"),
    ]
    by_index = {index: record["attempt"] for index, record in enumerate(records, 1)}

    assert set(_items(ls(project="demo"))) == {by_index[1], by_index[2], by_index[4]}
    assert set(_items(ls(site="cluster2"))) == {by_index[2], by_index[3]}
    assert _items(ls(needs_attention=True)) == [by_index[3], by_index[1]]
    assert set(_items(ls(since="2026-01-03"))) == {by_index[3], by_index[4]}
    assert set(_items(ls(since="2026-01-03T02:00:00+02:00"))) == {by_index[3], by_index[4]}
    assert set(_items(ls(since="2026-01-03T00:00+0000"))) == {by_index[3], by_index[4]}
    assert set(_items(ls(min_size="1K"))) == {by_index[1], by_index[3]}
    assert _items(
        ls(
            project="demo",
            site="cluster1",
            needs_attention=True,
            since="2026-01-01",
            min_size="1K",
        )
    ) == [by_index[1]]


def test_project_attention_cli_returns_the_next_page(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setattr(config, "state_dir", lambda: state)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    expected = []
    for index in range(1, 102):
        record = _save(
            state,
            index,
            created_at=(base + timedelta(minutes=index)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            status="open",
        )
        expected.append(record["attempt"])
    _save(state, 1001, created_at="2026-02-01T00:00:00Z", project="other", status="open")
    _save(state, 1002, created_at="2026-02-02T00:00:00Z", status="closed")

    first = _run_cli("--project", "demo", "--needs-attention")
    assert len(first["items"]) == 100
    assert first["cursor"]
    second = _run_cli("--project", "demo", "--needs-attention", "--cursor", first["cursor"])
    collected = _items(first) + _items(second)
    assert set(collected) == set(expected)
    assert len(collected) == len(expected)
    assert second["cursor"] is None


@pytest.mark.parametrize("value", ["yesterday", "2026-13-01", "2026-01-01 00:00:00", "2026-01-01T00Z"])
def test_invalid_since_is_usage(tmp_path, monkeypatch, value):
    monkeypatch.setattr(config, "state_dir", lambda: tmp_path / "state")
    with pytest.raises(ToolError) as caught:
        ls(since=value)
    assert caught.value.code == "usage"


@pytest.mark.parametrize("value", ["-1", "1.5K", "1 KB", "1P", "K", "1k"])
def test_invalid_min_size_is_usage(tmp_path, monkeypatch, value):
    monkeypatch.setattr(config, "state_dir", lambda: tmp_path / "state")
    with pytest.raises(ToolError) as caught:
        ls(min_size=value)
    assert caught.value.code == "usage"


def test_all_pages_are_stable_when_new_attempts_arrive(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setattr(config, "state_dir", lambda: state)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    originals = [
        _save(
            state,
            index,
            created_at=(base + timedelta(minutes=index)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
        for index in range(1, 251)
    ]

    first = ls(all_attempts=True)
    assert len(first["items"]) == 100
    assert first["cursor"]
    late = [_save(state, 1000 + index, created_at=f"2026-03-01T00:0{index}:00Z") for index in range(1, 4)]
    second = ls(all_attempts=True, cursor=first["cursor"])
    third = ls(all_attempts=True, cursor=second["cursor"])

    pages = [first, second, third]
    assert [len(page["items"]) for page in pages] == [100, 100, 50]
    assert third["cursor"] is None
    collected = [attempt for page in pages for attempt in _items(page)]
    expected = [
        record["attempt"]
        for record in sorted(originals, key=lambda item: (item["created_at"], item["attempt"]), reverse=True)
    ]
    assert collected == expected
    assert not set(_items(second)) & {record["attempt"] for record in late}


def test_cursor_rejects_changed_filters_and_bad_tokens(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setattr(config, "state_dir", lambda: state)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    for index in range(1, 103):
        _save(state, index, created_at=(base + timedelta(minutes=index)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    cursor = ls(all_attempts=True)["cursor"]

    with pytest.raises(ToolError, match="different filters") as caught:
        ls(all_attempts=True, project="demo", cursor=cursor)
    assert caught.value.code == "usage"
    assert "without --cursor" in caught.value.fix
    with pytest.raises(ToolError, match="cannot be decoded") as caught:
        ls(cursor="not-a-cursor")
    assert caught.value.code == "usage"
    assert "without --cursor" in caught.value.fix


def test_unreadable_records_are_named_on_every_page_and_in_human_output(tmp_path, monkeypatch):
    state = tmp_path / "state"
    monkeypatch.setattr(config, "state_dir", lambda: state)
    base = datetime(2026, 1, 1, tzinfo=UTC)
    for index in range(1, 103):
        _save(state, index, created_at=(base + timedelta(minutes=index)).strftime("%Y-%m-%dT%H:%M:%SZ"))
    unreadable = "20260101T000000Z-deadbeef"
    bad_dir = state / "attempts" / unreadable
    bad_dir.mkdir(parents=True)
    (bad_dir / "record.json").write_text("not json", encoding="utf-8")

    first = ls(all_attempts=True)
    second = ls(all_attempts=True, cursor=first["cursor"])
    assert unreadable in first["unreadable"]
    assert unreadable in second["unreadable"]
    assert unreadable in render_result(second)
