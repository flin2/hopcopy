# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import errno
import json
import os
import pwd
import shutil
import stat
import sys
from pathlib import Path

import pytest

from hopcopy.common.output import ToolError
from hopcopy.common.sites import Site
from hopcopy.endpoint import archive, manifest
from hopcopy.plan import choose_route, governing_route_policy, replay_request
from hopcopy.records import attempt_dir, attempt_lock, reserved_attempt_lock
from support.launcher import run_tool
from support.sites import stand_in_home, tool_env, write_site
from support.trees import make_tree, snapshot


def _site(key, *, direct="small", limit=1_048_576, fallback="evidence", relay=False):
    tables = {"route": {"direct": direct, "direct_max_bytes": limit, "fallback": fallback}}
    if relay:
        tables["relay"] = {"rclone": "rclone", "config": "$HOME/rclone.conf", "remote": "standin", "root": "relay"}
    return Site(key, Path("/site"), {"hostnames": ["*"]}, {}, tables, {})


class TestSmallRouteTests:
    def test_default_size_limit_compares_bytes(self):
        source = _site("workstation", relay=True)
        destination = _site("cluster1", relay=True)
        assert choose_route(source, destination, 1_048_576, False, None, local_site_key="workstation")[:2] == (
            "direct",
            "small_payload",
        )
        assert choose_route(source, destination, 1_048_577, False, None, local_site_key="workstation")[:2] == (
            "relay",
            "large_payload",
        )

    def test_route_table_policy_rows(self):
        workstation = _site("workstation", relay=True)
        allowed = _site("cluster1", direct="allowed", limit=8, relay=True)
        small = _site("cluster1", direct="small", limit=8)
        never = _site("cluster1", direct="never", limit=8, relay=True)
        second = _site("cluster2", direct="small", limit=4, relay=True)

        assert choose_route(workstation, small, 8, False, None, local_site_key="workstation")[:2] == (
            "direct",
            "small_payload",
        )
        assert choose_route(workstation, small, 9, False, None, local_site_key="workstation")[:2] == (
            "direct",
            "no_relay",
        )
        assert choose_route(  # direct is allowed by site policy and the caller supplies the reason
            workstation, allowed, 9, True, "operator approved", local_site_key="workstation"
        ) == ("direct", "direct_requested", "operator approved")
        assert choose_route(allowed, second, 5, False, None)[:2] == ("relay", "large_payload")
        assert choose_route(allowed, second, 4, False, None)[:2] == ("direct", "small_payload")
        assert choose_route(workstation, never, 4, False, None, local_site_key="workstation")[:2] == (
            "relay",
            "direct_never",
        )
        with pytest.raises(ToolError) as caught:
            choose_route(
                workstation, _site("cluster3", direct="never", limit=8), 9, False, None, local_site_key="workstation"
            )
        assert caught.value.code == "route_not_allowed"

    def test_frozen_route_policy_uses_the_route_governors(self):
        workstation = _site("workstation", direct="allowed", limit=99, fallback="never", relay=True)
        site = _site("cluster1", direct="never", limit=8, fallback="evidence", relay=True)
        other = _site("cluster2", direct="small", limit=4, fallback="never", relay=True)

        assert governing_route_policy(workstation, site, local_site_key="workstation") == {
            "direct": "never",
            "direct_max_bytes": 8,
            "fallback": "evidence",
        }
        assert governing_route_policy(site, other) == {
            "direct": "never",
            "direct_max_bytes": 4,
            "fallback": "never",
        }


def _setup(
    tmp_path,
    *,
    confirm=20 * 1024 * 1024 * 1024,
    direct="small",
    direct_max=1_048_576,
    remote_user=None,
    remote_parents=None,
):
    env = tool_env(tmp_path)
    current_user = pwd.getpwuid(os.getuid()).pw_name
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
        user=current_user,
        alias="local",
        tables={"work": {"parents": [str(local_work)]}, "route": {"direct": direct, "direct_max_bytes": direct_max}},
    )
    write_site(
        env,
        "cluster1",
        user=current_user if remote_user is None else remote_user,
        tables={
            "work": {"parents": [str(remote_work)] if remote_parents is None else remote_parents},
            "route": {"direct": direct, "direct_max_bytes": direct_max},
        },
    )
    config_file = Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "config.toml"
    config_file.write_text(f'confirm_above_bytes = {confirm}\n\n[alias]\nworkstation = "local"\n', encoding="utf-8")
    source = make_tree(local_home / "source")
    state = Path(env["XDG_STATE_HOME"]) / "hopcopy"
    state.mkdir(parents=True)
    transport = {"cluster1": {"kind": "local-process", "python": sys.executable, "home": str(remote_home)}}
    return env, source, remote_home, state, transport


def _json_result(proc):
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    return json.loads(lines[-1])


def test_plan_refuses_destination_parent_without_write_access(tmp_path):
    env, source, remote_home, state, transports = _setup(tmp_path)
    parent = remote_home / "incoming"
    parent.chmod(0o500)
    try:
        if os.access(parent, os.W_OK):
            pytest.skip("the current account can write a directory without write bits")
        planned = run_tool(
            ["copy", str(source), f"cluster1:{parent}/copy", "--plan", "--json"], env=env, transports=transports
        )
        assert planned.returncode == 3, planned.stdout
        error = _json_result(planned)["error"]
        assert error["code"] == "destination_not_writable"
        assert str(parent) in error["fix"]
        assert not list(state.glob("attempts/*"))
    finally:
        parent.chmod(0o700)


def test_plan_refuses_source_under_unsearchable_directory(tmp_path):
    env, _source, remote_home, state, transports = _setup(tmp_path)
    directory = remote_home / "private"
    directory.mkdir()
    source = directory / "source"
    source.write_bytes(b"source")
    directory.chmod(0o600)
    try:
        if os.access(directory, os.X_OK):
            pytest.skip("the current account can search a directory without execute bits")
        planned = run_tool(
            ["copy", f"cluster1:{source}", str(Path(env["HOME"]) / "copy"), "--plan", "--json"],
            env=env,
            transports=transports,
        )
        assert planned.returncode == 3, planned.stdout
        error = _json_result(planned)["error"]
        assert error["code"] == "unsupported_source"
        assert str(source) in error["message"]
        assert os.strerror(errno.EACCES) in error["message"]
        assert not list(state.glob("attempts/*"))
    finally:
        directory.chmod(0o700)


class TestPlanTests:
    def test_argument_refusal_is_journaled_before_sessions(self, tmp_path):
        env, source, remote_home, state, transports = _setup(tmp_path)

        proc = run_tool(
            ["copy", str(source), f"cluster1:{remote_home}/incoming/copied", "--direct", "--json"],
            env=env,
            transports=transports,
        )

        assert proc.returncode == 2
        assert _json_result(proc)["error"]["code"] == "usage"
        assert len((state / "journal.jsonl").read_text(encoding="utf-8").splitlines()) == 1
        assert not list(state.glob("attempts/*"))

    def test_plan_changes_nothing(self, tmp_path):
        env, source, remote_home, state, transports = _setup(tmp_path)
        before_source = snapshot(source)
        before_destination = snapshot(remote_home / "incoming")
        before_state = snapshot(state)

        proc = run_tool(
            ["copy", str(source), f"cluster1:{remote_home}/incoming/copied", "--plan", "--json"],
            env=env,
            transports=transports,
        )

        assert proc.returncode == 0, proc.stderr
        result = _json_result(proc)["result"]
        assert result["outcome"] == "planned"
        assert result["route"] == "direct"
        assert result["route_reason"] == "small_payload"
        assert result["plan"]["shape"] == "directory"
        assert snapshot(source) == before_source
        assert snapshot(remote_home / "incoming") == before_destination
        assert snapshot(state) == before_state

    def test_replay_published_request_backfills_missing_journal_outcome(self, tmp_path):
        env, source, remote_home, state, transports = _setup(tmp_path)
        request_id = "replay-journal"
        destination = remote_home / "incoming" / "copied"
        copied = run_tool(
            ["copy", str(source), f"cluster1:{destination}", "--request-id", request_id, "--json"],
            env=env,
            transports=transports,
        )
        assert copied.returncode == 0, copied.stderr
        attempt = _json_result(copied)["result"]["attempt"]

        journal_path = state / "journal.jsonl"
        journal_path.unlink()
        with reserved_attempt_lock(request_id, state):
            replayed = replay_request(request_id, state)

        assert replayed["attempt"] == attempt
        entries = [json.loads(line) for line in journal_path.read_text(encoding="utf-8").splitlines()]
        assert [(entry["attempt"], entry["outcome"]) for entry in entries] == [(attempt, "published")]

    def test_replay_published_request_returns_result_while_attempt_locked(self, tmp_path):
        env, source, remote_home, state, transports = _setup(tmp_path)
        request_id = "replay-locked"
        destination = remote_home / "incoming" / "copied"
        copied = run_tool(
            ["copy", str(source), f"cluster1:{destination}", "--request-id", request_id, "--json"],
            env=env,
            transports=transports,
        )
        assert copied.returncode == 0, copied.stderr
        attempt = _json_result(copied)["result"]["attempt"]

        with reserved_attempt_lock(request_id, state):
            with attempt_lock(attempt_dir(attempt, state)):
                replayed = replay_request(request_id, state)

        assert replayed["attempt"] == attempt
        assert replayed["outcome"] == "published"

    def test_pull_and_site_to_site_each_plan(self, tmp_path):
        env, source, remote_home, _state, transports = _setup(tmp_path)
        local_incoming = Path(env["HOME"]) / "incoming"
        local_incoming.mkdir()
        remote_source = make_tree(remote_home / "outgoing")
        pull = run_tool(
            ["copy", f"cluster1:{remote_source}", str(local_incoming / "pulled"), "--plan", "--json"],
            env=env,
            transports=transports,
        )
        assert pull.returncode == 0, pull.stderr
        pull_result = _json_result(pull)["result"]
        assert pull_result["route"] == "direct"
        assert pull_result["route_reason"] == "small_payload"

        second_home = stand_in_home(tmp_path, "cluster2-home")
        (second_home / "work").mkdir()
        (second_home / "incoming").mkdir()
        write_site(
            env,
            "cluster2",
            user=pwd.getpwuid(os.getuid()).pw_name,
            tables={"work": {"parents": [str(second_home / "work")]}, "route": {"direct": "small"}},
        )
        transports["cluster2"] = {"kind": "local-process", "python": sys.executable, "home": str(second_home)}
        site_to_site = run_tool(
            [
                "copy",
                f"cluster1:{remote_source}",
                f"cluster2:{second_home}/incoming/copied",
                "--plan",
                "--json",
            ],
            env=env,
            transports=transports,
        )
        assert site_to_site.returncode == 0, site_to_site.stderr
        site_result = _json_result(site_to_site)["result"]
        assert site_result["route"] == "direct"
        assert site_result["route_reason"] == "small_payload"

    def test_site_to_site_small_payload_uses_relay_when_direct_is_never(self, tmp_path):
        env, _local_source, first_home, _state, transports = _setup(tmp_path)
        current_user = pwd.getpwuid(os.getuid()).pw_name
        first_work = first_home / "work"
        first_source = make_tree(first_home / "outgoing")
        relay_table = {
            "rclone": "rclone",
            "config": "$HOME/rclone.conf",
            "remote": "standin",
            "root": "relay",
        }
        write_site(
            env,
            "cluster1",
            user=current_user,
            tables={
                "work": {"parents": [str(first_work)]},
                "route": {"direct": "small"},
                "relay": relay_table,
            },
        )
        second_home = stand_in_home(tmp_path, "cluster2-home")
        (second_home / "work").mkdir()
        (second_home / "incoming").mkdir()
        write_site(
            env,
            "cluster2",
            user=current_user,
            tables={
                "work": {"parents": [str(second_home / "work")]},
                "route": {"direct": "never"},
                "relay": relay_table,
            },
        )
        transports["cluster2"] = {"kind": "local-process", "python": sys.executable, "home": str(second_home)}

        proc = run_tool(
            ["copy", f"cluster1:{first_source}", f"cluster2:{second_home}/incoming/copied", "--plan", "--json"],
            env=env,
            transports=transports,
        )

        assert proc.returncode == 0, proc.stderr
        result = _json_result(proc)["result"]
        assert result["route"] == "relay"
        assert result["route_reason"] == "direct_never"

    def test_missing_work_parent_is_created_only_without_plan(self, tmp_path):
        env, source, remote_home, state, transports = _setup(
            tmp_path, remote_parents=[str(Path(tmp_path) / "cluster1-home" / "work" / "created-at-probe")]
        )
        work_parent = Path(tmp_path) / "cluster1-home" / "work" / "created-at-probe"
        destination = f"cluster1:{remote_home}/incoming/copied"

        planned = run_tool(["copy", str(source), destination, "--plan", "--json"], env=env, transports=transports)

        assert planned.returncode == 0, planned.stderr
        assert _json_result(planned)["result"]["plan"]["publication_method"] is None
        assert not work_parent.exists()

        attempted = run_tool(["copy", str(source), destination, "--json"], env=env, transports=transports)

        assert attempted.returncode == 0, attempted.stderr
        result = _json_result(attempted)["result"]
        assert result["outcome"] == "published"
        assert snapshot(Path(remote_home) / "incoming" / "copied") == snapshot(source)
        assert stat.S_IMODE(work_parent.stat().st_mode) == 0o700
        assert not list(work_parent.glob(".hopcopy-probe-*"))
        assert len(list(state.glob("attempts/*"))) == 1

    def test_text_plan_reports_reason_and_ends(self, tmp_path):
        env, source, remote_home, _state, transports = _setup(tmp_path)

        proc = run_tool(
            ["copy", str(source), f"cluster1:{remote_home}/incoming/copied", "--plan"],
            env=env,
            transports=transports,
        )

        assert proc.returncode == 0, proc.stderr
        assert "route: direct (small_payload:" in proc.stdout
        assert "<= 1 MiB" in proc.stdout
        assert "account=" in proc.stdout and "host=" in proc.stdout

    def test_large_refusal_prints_resolved_operands_and_fix(self, tmp_path):
        env, source, remote_home, _state, transports = _setup(tmp_path, confirm=1)

        proc = run_tool(
            ["copy", str(source), f"cluster1:{remote_home}/incoming/copied"],
            env=env,
            transports=transports,
        )

        assert proc.returncode == 3
        assert "source workstation:" in proc.stderr
        assert "destination cluster1:" in proc.stderr
        assert "planned route is direct (small_payload)" in proc.stderr
        assert "--yes-large" in proc.stderr

        json_proc = run_tool(
            ["copy", str(source), f"cluster1:{remote_home}/incoming/copied", "--json"],
            env=env,
            transports=transports,
        )
        payload = _json_result(json_proc)
        assert payload["result"] is None
        assert payload["error"]["code"] == "confirmation_needed"
        assert "source workstation:" in payload["error"]["message"]
        assert "--yes-large" in payload["error"]["fix"]

    def test_explicitly_empty_selection_has_no_session_or_attempt(self, tmp_path):
        env, source, remote_home, state, transports = _setup(tmp_path)
        empty = Path(env["HOME"]) / "empty-selection.txt"
        empty.write_text("\n", encoding="utf-8")

        proc = run_tool(
            ["copy", str(source), f"cluster1:{remote_home}/incoming/copied", "--files-from", str(empty), "--json"],
            env=env,
            transports=transports,
        )

        assert proc.returncode == 0, proc.stderr
        assert _json_result(proc)["result"]["outcome"] == "nothing_selected"
        assert not list(state.glob("attempts/*"))
        journal = state / "journal.jsonl"
        assert len(journal.read_text(encoding="utf-8").splitlines()) == 1

    def test_existing_destination_refusal_is_journaled_without_attempt(self, tmp_path):
        env, source, remote_home, state, transports = _setup(tmp_path)
        destination = remote_home / "incoming" / "present"
        destination.mkdir()

        proc = run_tool(
            ["copy", str(source), f"cluster1:{destination}", "--json"],
            env=env,
            transports=transports,
        )

        assert proc.returncode == 3
        assert _json_result(proc)["error"]["code"] == "destination_exists"
        assert len((state / "journal.jsonl").read_text(encoding="utf-8").splitlines()) == 1
        assert not list(state.glob("attempts/*"))

    @pytest.mark.parametrize(
        ("options", "test_switch", "expected"),
        [
            ({"confirm": 1}, None, "confirmation_needed"),
            ({"direct": "never"}, None, "route_not_allowed"),
            ({"remote_parents": []}, None, "no_work_place"),
            ({}, "free_bytes=0", "no_space"),
            ({"remote_user": "different-account"}, None, "identity_mismatch"),
        ],
    )
    def test_refusals_are_journaled_without_attempt(self, tmp_path, options, test_switch, expected):
        env, source, remote_home, state, transports = _setup(tmp_path, **options)
        proc = run_tool(
            ["copy", str(source), f"cluster1:{remote_home}/incoming/copied", "--json"],
            env=env,
            transports=transports,
            test=test_switch,
        )

        assert proc.returncode == 3, proc.stderr
        assert _json_result(proc)["error"]["code"] == expected
        assert len((state / "journal.jsonl").read_text(encoding="utf-8").splitlines()) == 1
        assert not list(state.glob("attempts/*"))

    @pytest.mark.parametrize("read_only", [False, True])
    def test_identical_destination_saves_closed_attempt_and_receipt(self, tmp_path, read_only):
        env, source, remote_home, state, transports = _setup(tmp_path)
        destination = remote_home / "incoming" / "existing"
        shutil.copytree(source, destination, symlinks=True)
        if read_only:
            for directory, dirs, files in os.walk(destination, topdown=False):
                for name in files:
                    path = Path(directory) / name
                    if not path.is_symlink():
                        path.chmod(path.stat().st_mode & ~0o222)
                for name in dirs:
                    path = Path(directory) / name
                    if not path.is_symlink():
                        path.chmod(path.stat().st_mode & ~0o222)
            destination.chmod(destination.stat().st_mode & ~0o222)

        args = ["copy", str(source), f"cluster1:{destination}", "--if-exists", "same", "--json"]
        if read_only:
            args.append("--read-only")
        proc = run_tool(args, env=env, transports=transports)

        assert proc.returncode == 0, proc.stderr
        result = _json_result(proc)["result"]
        assert result["outcome"] == "already_present"
        saved = attempt_dir(result["attempt"], state)
        receipt = json.loads((saved / "receipt.json").read_text(encoding="utf-8"))
        source_manifest = archive.build_manifest(str(source))["manifest"]
        if read_only:
            for entry in source_manifest["entries"]:
                if "mode" in entry:
                    entry["mode"] &= ~0o222
        assert receipt["manifest_sha256"] == manifest.manifest_sha256(source_manifest)
        record = json.loads((saved / "record.json").read_text(encoding="utf-8"))
        assert record["status"] == "closed"
        assert record["outcome"] == "already_present"
        assert record["policy"]["route"] == {
            "direct": "small",
            "direct_max_bytes": 1_048_576,
            "fallback": "evidence",
        }
        assert receipt["origin"]["actor"] == record["actor"]
