# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import fcntl
import json
import os
import pwd
import sys
from pathlib import Path

from support.launcher import run_tool
from support.sites import stand_in_home, tool_env, write_site
from support.trees import make_tree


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
    (Path(env["XDG_CONFIG_HOME"]) / "hopcopy" / "config.toml").write_text(
        '[alias]\nworkstation = "local"\n', encoding="utf-8"
    )
    source = make_tree(local_home / "source")
    state = Path(env["XDG_STATE_HOME"]) / "hopcopy"
    transports = {
        "cluster1": {"kind": "local-process", "python": sys.executable, "home": str(remote_home), "cwd": "/"},
        "workstation": {"kind": "local-process", "python": sys.executable, "home": str(local_home), "cwd": "/"},
    }
    return env, source, remote_home, remote_work, state, transports


def _envelope(process):
    assert process.stdout.strip(), process.stderr
    return json.loads(process.stdout.splitlines()[-1])


def _attempt(state):
    return next((state / "attempts").iterdir()).name


def _open_attempt(state):
    for directory in (state / "attempts").iterdir():
        record = json.loads((directory / "record.json").read_text(encoding="utf-8"))
        if record["status"] == "open":
            return directory.name
    raise AssertionError("no open attempt was saved")


def _assert_stuck(envelope, attempt):
    assert envelope["error"]["fix"]
    assert attempt in envelope["error"]["fix"]
    assert envelope["result"]["next"]
    assert attempt in envelope["result"]["next"]


def test_receipt_files_verify_and_already_present(tmp_path):
    env, source, remote_home, _work, _state, transports = _setup(tmp_path)
    destination = remote_home / "incoming" / "published"
    copied = run_tool(["copy", str(source), f"cluster1:{destination}", "--json"], env=env, transports=transports)
    assert copied.returncode == 0, copied.stderr
    attempt = _envelope(copied)["result"]["attempt"]

    listed = run_tool(["receipt", attempt, "--files", "--json"], env=env, transports=transports)
    assert listed.returncode == 0, listed.stderr
    files = _envelope(listed)["result"]["files"]
    saved_manifest = json.loads(
        (Path(env["XDG_STATE_HOME"]) / "hopcopy" / "attempts" / attempt / "manifest.json").read_text()
    )
    assert files == saved_manifest["entries"]
    for entry in files:
        if entry["type"] in ("file", "directory"):
            path = destination if entry["path"] == "." else destination / entry["path"]
            assert path.stat().st_mode & 0o777 == entry["mode"]

    receipt_path = tmp_path / "published.receipt.json"
    receipt_path.write_text(listed.stdout, encoding="utf-8")
    verified = run_tool(
        ["verify", f"cluster1:{destination}", "--receipt", str(receipt_path), "--json"],
        env=env,
        transports=transports,
    )
    assert verified.returncode == 0, verified.stderr
    assert _envelope(verified)["result"]["match"] is True

    manifest_path = tmp_path / "published.manifest.json"
    manifest_path.write_bytes(
        (Path(env["XDG_STATE_HOME"]) / "hopcopy" / "attempts" / attempt / "manifest.json").read_bytes()
    )
    verified_manifest = run_tool(
        ["verify", f"cluster1:{destination}", "--manifest", str(manifest_path), "--json"],
        env=env,
        transports=transports,
    )
    assert verified_manifest.returncode == 0, verified_manifest.stderr
    assert _envelope(verified_manifest)["result"]["match"] is True

    file_entry = next(entry for entry in files if entry["type"] == "file" and entry["size"] > 0)
    file_path = destination / file_entry["path"]
    contents = bytearray(file_path.read_bytes())
    contents[0] ^= 1
    file_path.write_bytes(contents)
    mismatch = run_tool(
        ["verify", f"cluster1:{destination}", "--receipt", str(receipt_path), "--json"],
        env=env,
        transports=transports,
    )
    assert mismatch.returncode == 1
    mismatch_envelope = _envelope(mismatch)
    assert mismatch_envelope["error"]["code"] == "verification_mismatch"
    assert mismatch_envelope["result"]["match"] is False
    assert {item["kind"] for item in mismatch_envelope["result"]["differences"]} == {"content"}

    # Restore the published bytes before testing the already-present path.
    (destination / file_entry["path"]).write_bytes((source / file_entry["path"]).read_bytes())
    same = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--if-exists", "same", "--json"],
        env=env,
        transports=transports,
    )
    assert same.returncode == 0, same.stderr
    same_attempt = _envelope(same)["result"]["attempt"]
    assert _envelope(same)["result"]["outcome"] == "already_present"
    same_receipt = run_tool(["receipt", same_attempt, "--files", "--json"], env=env, transports=transports)
    assert same_receipt.returncode == 0, same_receipt.stderr
    same_files = _envelope(same_receipt)["result"]["files"]
    same_manifest = json.loads(
        (Path(env["XDG_STATE_HOME"]) / "hopcopy" / "attempts" / same_attempt / "manifest.json").read_text()
    )
    assert same_files == same_manifest["entries"]
    same_receipt_path = tmp_path / "already-present.receipt.json"
    same_receipt_path.write_text(same_receipt.stdout, encoding="utf-8")
    same_verified = run_tool(
        ["verify", f"cluster1:{destination}", "--receipt", str(same_receipt_path), "--json"],
        env=env,
        transports=transports,
    )
    assert same_verified.returncode == 0, same_verified.stderr
    assert _envelope(same_verified)["result"]["match"] is True


def test_show_ls_receipt_open_and_not_found(tmp_path):
    env, source, remote_home, _work, state, transports = _setup(tmp_path)
    finished = run_tool(
        ["copy", str(source), f"cluster1:{remote_home / 'incoming' / 'done'}", "--json"],
        env=env,
        transports=transports,
    )
    assert finished.returncode == 0, finished.stderr
    done_attempt = _envelope(finished)["result"]["attempt"]
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{remote_home / 'incoming' / 'open'}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.attempt_saved",
    )
    assert stopped.returncode == 86
    open_attempt = _open_attempt(state)

    opened_receipt = run_tool(["receipt", open_attempt, "--json"], env=env, transports=transports)
    assert opened_receipt.returncode == 6
    opened_envelope = _envelope(opened_receipt)
    assert opened_envelope["error"]["code"] == "attempt_open"
    _assert_stuck(opened_envelope, open_attempt)

    shown = run_tool(["show", open_attempt, "--json"], env=env, transports=transports)
    assert shown.returncode == 0, shown.stderr
    show_result = _envelope(shown)["result"]
    assert show_result["phase"] == "created"
    assert show_result["available_actions"] == [{"action": "resume", "command": f"hopcopy resume {open_attempt}"}]
    assert show_result["next"] == f"hopcopy resume {open_attempt}"

    listing = run_tool(["ls", "--json"], env=env, transports=transports)
    assert listing.returncode == 0, listing.stderr
    items = {item["attempt"]: item for item in _envelope(listing)["result"]["items"]}
    assert done_attempt in items and open_attempt in items
    assert items[done_attempt]["needs_attention"] is False
    assert items[open_attempt]["needs_attention"] is True
    assert _envelope(listing)["result"]["cursor"] is None
    unreadable_name = "not-an-attempt"
    (state / "attempts" / unreadable_name).mkdir()
    listing_with_unreadable = run_tool(["ls", "--json"], env=env, transports=transports)
    assert listing_with_unreadable.returncode == 0, listing_with_unreadable.stderr
    assert unreadable_name in _envelope(listing_with_unreadable)["result"]["unreadable"]

    missing = run_tool(["receipt", "20261206T120000Z-00000000", "--json"], env=env, transports=transports)
    assert missing.returncode == 2
    assert _envelope(missing)["error"]["code"] == "attempt_not_found"


def test_version_reports_package_and_contract_versions(tmp_path):
    env, *_rest = _setup(tmp_path)
    process = run_tool(["version", "--json"], env=env)
    assert process.returncode == 0, process.stderr
    result = _envelope(process)["result"]
    assert isinstance(result["package_version"], str)
    assert result["contract_version"] == 1
    assert isinstance(result["conventions_version"], int)


def test_attempt_errors_include_command_with_attempt_id(tmp_path):
    # Each state is isolated so the assertions do not depend on another test or run order.
    env, source, home, work, state, transports = _setup(tmp_path / "busy")
    destination = home / "incoming" / "busy"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.transferred_saved",
    )
    assert stopped.returncode == 86
    attempt = _attempt(state)
    lock_path = state / "attempts" / attempt / "lock"
    with lock_path.open("r+") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        busy = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
        assert busy.returncode == 3
        _assert_stuck(_envelope(busy), attempt)
        fcntl.flock(stream.fileno(), fcntl.LOCK_UN)

    env, source, home, _work, state, transports = _setup(tmp_path / "session")
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{home / 'incoming' / 'session'}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.transferred_saved",
    )
    assert stopped.returncode == 86
    attempt = _attempt(state)
    unavailable = dict(transports)
    unavailable["cluster1"] = {
        "kind": "local-process",
        "python": str(tmp_path / "missing-python"),
        "home": str(home),
        "cwd": "/",
    }
    failed_session = run_tool(["resume", attempt, "--json"], env=env, transports=unavailable)
    assert failed_session.returncode == 4
    _assert_stuck(_envelope(failed_session), attempt)

    env, source, home, _work, state, transports = _setup(tmp_path / "conflict")
    destination = home / "incoming" / "conflict"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.verified_saved",
    )
    assert stopped.returncode == 86
    attempt = _attempt(state)
    destination.mkdir()
    (destination / "keep").write_text("keep", encoding="utf-8")
    conflict = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
    assert conflict.returncode == 3
    _assert_stuck(_envelope(conflict), attempt)

    env, source, home, _work, state, transports = _setup(tmp_path / "verification")
    corrupt = run_tool(
        ["copy", str(source), f"cluster1:{home / 'incoming' / 'verification'}", "--json"],
        env=env,
        transports=transports,
        test="corrupt_receiver=1",
    )
    assert corrupt.returncode == 1
    attempt = _envelope(corrupt)["result"]["attempt"]
    _assert_stuck(_envelope(corrupt), attempt)

    env, source, home, _work, state, transports = _setup(tmp_path / "uncertain")
    destination = home / "incoming" / "uncertain"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{destination}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ep.published_unreceipted",
    )
    assert stopped.returncode == 86
    attempt = _attempt(state)
    destination.rename(home / "incoming" / "moved")
    destination.mkdir()
    uncertain = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
    assert uncertain.returncode == 5
    _assert_stuck(_envelope(uncertain), attempt)

    env, source, home, work, state, transports = _setup(tmp_path / "cleanup")
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{home / 'incoming' / 'cleanup'}", "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ep.published_unreceipted",
    )
    assert stopped.returncode == 86
    attempt = _attempt(state)
    tombstone = work / f"{attempt}.receiver.removing"
    tombstone.mkdir()
    cleanup = run_tool(["resume", attempt, "--json"], env=env, transports=transports)
    assert cleanup.returncode == 6
    _assert_stuck(_envelope(cleanup), attempt)

    env, source, home, _work, state, transports = _setup(tmp_path / "open")
    request_id = "open-contract-case"
    stopped = run_tool(
        ["copy", str(source), f"cluster1:{home / 'incoming' / 'open'}", "--request-id", request_id, "--json"],
        env=env,
        transports=transports,
        test="checkpoint=ctl.attempt_saved",
    )
    assert stopped.returncode == 86
    attempt = _attempt(state)
    repeated = run_tool(
        ["copy", str(source), f"cluster1:{home / 'incoming' / 'open'}", "--request-id", request_id, "--json"],
        env=env,
        transports=transports,
    )
    assert repeated.returncode == 6
    _assert_stuck(_envelope(repeated), attempt)
