# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import shutil
import sys
import time
from pathlib import Path

import pytest

from hopcopy.common.session import Session
from hopcopy.common.transport import InProcessTransport
from hopcopy.endpoint import ops, relay, workdir
from hopcopy.endpoint.server import OpError
from support.relay import StandInRelay

ATTEMPT = "20261205T120000Z-abcdef01"
CONFIG_SECRET = "standin config password"
CRYPT_PASSWORD = "standin crypt password"
CRYPT_SALT = "standin crypt salt"


def _standin(tmp_path, monkeypatch, variant="plain"):
    if shutil.which("rclone") is None:
        pytest.skip("rclone is not installed")
    standin = StandInRelay(tmp_path, variant)
    standin.config.chmod(0o600)
    monkeypatch.chdir("/")
    root = "hopcopy-relay" if variant == "crypt" else os.path.relpath(standin.backing, "/")
    facts = {
        "rclone": standin.binary,
        "config": str(standin.config),
        "remote": "standin-crypt" if variant == "crypt" else "standin",
        "root": root,
        "require_encrypted_config": variant == "encrypted",
        "args": [],
        "secrets": {},
    }
    if variant == "encrypted":
        facts["credential"] = {"command": [str(standin.password_command)], "timeout_seconds": 4}
    elif variant == "crypt":
        facts["secrets"] = {
            "password": {"command": [str(standin.crypt_password_command)], "obscure": True},
            "password2": {"command": [str(standin.crypt_password2_command)], "obscure": True},
        }
    return standin, facts


def _work(tmp_path, role="sender"):
    return Path(workdir.work_create(str(tmp_path / "work-parent"), ATTEMPT, role))


def _pid_is_running(pid):
    try:
        state = Path(f"/proc/{pid}/stat").read_text(encoding="ascii").split()[2]
    except (OSError, IndexError):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        return True
    return state != "Z"


@pytest.mark.rclone
def test_stderr_drain_survives_progress_callback_exception(tmp_path, monkeypatch):
    _relay, facts = _standin(tmp_path, monkeypatch)
    work = _work(tmp_path)
    wrapper = tmp_path / "rclone-raising-progress"
    wrapper.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "for done in (1, 2):\n"
        "    print(json.dumps({'stats': {'bytes': done, 'totalBytes': 3}}), file=sys.stderr, flush=True)\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    facts["rclone"] = str(wrapper)
    checkpoints = []

    def fail_progress(done, _total):
        if done == 1:
            raise RuntimeError("progress callback failed")

    relay._rclone_run(
        relay.validate_relay(facts),
        str(work),
        ["copyto"],
        checkpoint=lambda done, _total: checkpoints.append(done),
        progress=fail_progress,
        timeout=5,
    )

    assert checkpoints == [1, 2]


@pytest.mark.rclone
@pytest.mark.parametrize("variant", ["plain", "encrypted", "crypt"])
def test_upload_download_and_delete_against_each_relay_variant(tmp_path, monkeypatch, variant):
    standin, facts = _standin(tmp_path, monkeypatch, variant)
    if variant == "crypt":
        assert facts["remote"] == "standin-crypt"
    work = _work(tmp_path)
    source = work / "payload.tar"
    downloaded = work / "received.tar"
    source.write_bytes(b"relay payload with a nonempty body")

    assert relay.credential_check(facts)["ok"] is True
    assert relay.upload(facts, str(work), ATTEMPT, "payload", str(source)) == {"outcome": "uploaded"}
    assert relay.stat_object(facts, str(work), ATTEMPT, "payload") == {"present": True}
    assert relay.download(facts, str(work), ATTEMPT, "payload", str(downloaded)) == {"outcome": "downloaded"}
    assert downloaded.read_bytes() == source.read_bytes()
    assert relay.delete(facts, str(work), ATTEMPT, "payload") == {"outcome": "removed", "already_gone": False}
    assert relay.stat_object(facts, str(work), ATTEMPT, "payload") == {"present": False}
    assert relay.delete(facts, str(work), ATTEMPT, "payload") == {"outcome": "removed", "already_gone": True}
    assert not list(work.glob(".credential-*"))
    if variant == "crypt":
        assert standin.crypt_backing.exists()


def test_run_quotes_profile_paths_and_scrubs_rclone_environment(tmp_path, monkeypatch):
    standin, facts = _standin(tmp_path, monkeypatch, "encrypted")
    endpoint_python = Path(tmp_path / "endpoint Python with spaces" / "python")
    endpoint_python.parent.mkdir()
    endpoint_python.symlink_to(sys.executable)
    monkeypatch.setattr(relay.sys, "executable", str(endpoint_python))
    config_dir = tmp_path / "private config with spaces and apostrophe's"
    config_dir.mkdir()
    config_path = config_dir / "rclone config.conf"
    standin.config.replace(config_path)
    facts["config"] = str(config_path)
    terminal_log = tmp_path / "credential-terminal-env.json"
    credential_wrapper = tmp_path / "credential wrapper.py"
    credential_wrapper.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "terminal = {'GPG_TTY', 'SSH_TTY', 'TTY', 'DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'TMUX'}\n"
        "Path(sys.argv[2]).write_text(json.dumps(sorted(terminal & set(os.environ))), encoding='utf-8')\n"
        "os.execv(sys.argv[1], [sys.argv[1]])\n",
        encoding="utf-8",
    )
    facts["credential"]["command"] = [
        sys.executable,
        str(credential_wrapper),
        str(standin.password_command),
        str(terminal_log),
    ]
    bin_dir = tmp_path / "rclone binary path with spaces and apostrophe's"
    bin_dir.mkdir()
    wrapper = bin_dir / "rclone wrapper"
    argv_log = tmp_path / "rclone-argv.json"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import csv, json, os, stat, sys\n"
        "from pathlib import Path\n"
        "password_command = os.environ.get('RCLONE_PASSWORD_COMMAND')\n"
        "password_parts = []\n"
        "if password_command:\n"
        "    password_parts = next(csv.reader([password_command], delimiter=' ', quotechar='\"', doublequote=True))\n"
        "password_script = password_parts[1] if len(password_parts) == 2 else None\n"
        "script_text = Path(password_script).read_text(encoding='utf-8') if password_script else ''\n"
        "script_mode = stat.S_IMODE(Path(password_script).stat().st_mode) if password_script else None\n"
        "with open(os.environ['RELAY_ARGV_LOG'], 'w', encoding='utf-8') as stream:\n"
        "    names = sorted(k for k in os.environ if k.upper().startswith('RCLONE_'))\n"
        "    json.dump({'argv': sys.argv[1:], 'rclone_names': names, 'password_command': password_command, "
        "'password_parts': password_parts, 'password_script': password_script, "
        "'script_mode': script_mode, 'script_text': script_text}, stream)\n"
        "binary = os.environ['RELAY_REAL_RCLONE']\n"
        "os.execv(binary, [binary, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    monkeypatch.setenv("RELAY_ARGV_LOG", str(argv_log))
    monkeypatch.setenv("RELAY_REAL_RCLONE", standin.binary)
    monkeypatch.setenv("RCLONE_CONFIG", "/attacker/config")
    monkeypatch.setenv("RCLONE_CONFIG_PASS", "attacker-secret")
    monkeypatch.setenv("RCLONE_CONFIG_STANDIN_TYPE", "attacker-value")
    for name in ("GPG_TTY", "SSH_TTY", "TTY", "DISPLAY", "WAYLAND_DISPLAY", "XAUTHORITY", "TMUX"):
        monkeypatch.setenv(name, "terminal-value")
    facts["rclone"] = str(wrapper)
    facts["args"] = ["--transfers", "2"]
    work = Path(workdir.work_create(str(tmp_path / "attempt work directory"), ATTEMPT, "sender"))
    source = work / "source file"
    source.write_bytes(b"quoted profile paths")

    assert relay.credential_check(facts, str(work))["ok"] is True
    assert relay.upload(facts, str(work), ATTEMPT, "payload", str(source)) == {"outcome": "uploaded"}
    record = json.loads(argv_log.read_text(encoding="utf-8"))
    assert record["argv"] == [
        "--transfers",
        "2",
        "--stats",
        "100ms",
        "--stats-log-level",
        "INFO",
        "--log-level",
        "INFO",
        "--use-json-log",
        "copyto",
        str(source),
        relay.object_path(facts, ATTEMPT, "payload"),
    ]
    assert "RCLONE_CONFIG" in record["rclone_names"]
    assert "RCLONE_PASSWORD_COMMAND" in record["rclone_names"]
    assert record["password_parts"][0] == str(endpoint_python)
    assert " " in record["password_parts"][0]
    assert " " in record["password_script"]
    assert not record["script_text"].startswith("#!")
    assert Path(record["password_script"]).name.startswith(".credential-")
    assert len(Path(record["password_script"]).name) == len(".credential-") + 16
    assert record["script_mode"] == 0o700
    assert CONFIG_SECRET not in record["script_text"]
    assert json.loads(terminal_log.read_text(encoding="utf-8")) == []
    assert not list(work.glob(".credential-*"))
    assert "RCLONE_CONFIG_PASS" not in record["rclone_names"]
    assert "RCLONE_CONFIG_STANDIN_TYPE" not in record["rclone_names"]
    assert "attacker-secret" not in argv_log.read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "argument",
    [
        "--config=/tmp/other.conf",
        "-config=/tmp/other.conf",
        "--password-command=/bin/echo",
        "--ask-password=true",
        "--config-pass=value",
    ],
)
def test_caller_cannot_override_reserved_rclone_flags(argument):
    with pytest.raises(OpError) as raised:
        relay.validate_relay(
            {"rclone": "/bin/true", "config": "/tmp/config", "remote": "relay", "root": "root", "args": [argument]}
        )
    assert raised.value.code == "config_invalid"
    assert "override" in raised.value.message


@pytest.mark.parametrize("argument", ["--config=/tmp/config", "--dump=auth", "--dump-auth"])
def test_provider_args_cannot_override_reserved_flags(argument):
    with pytest.raises(OpError) as raised:
        relay.validate_relay(
            {"rclone": "/bin/true", "config": "/tmp/config", "remote": "relay", "root": "root", "args": [argument]}
        )
    assert raised.value.code == "config_invalid"
    assert "override" in raised.value.message or "diagnostic dump" in raised.value.message


@pytest.mark.parametrize(
    "argument",
    [
        "--ftp-pass",
        "--sftp-pass",
        "--sftp-key-pem",
        "--s3-access-key-id",
        "--azureblob-key",
        "--ssh-key-file",
        "--pass=x",
        "--password2",
    ],
)
def test_credential_bearing_flag_tokens_are_rejected(argument):
    with pytest.raises(OpError) as raised:
        relay.validate_relay(
            {"rclone": "/bin/true", "config": "/tmp/config", "remote": "relay", "root": "root", "args": [argument]}
        )
    assert raised.value.code == "config_invalid"
    assert "credential-bearing flags" in raised.value.message


@pytest.mark.parametrize("command", ["config", "serve", "rc", "rcd"])
def test_run_rejects_remote_control_and_serve_commands(command):
    with pytest.raises(OpError) as raised:
        relay._validate_subcommand(command)
    assert raised.value.code == "config_invalid"
    assert command in raised.value.message


@pytest.mark.parametrize("command", ["config", "serve", "rc", "rcd"])
def test_relay_args_cannot_select_restricted_subcommands(command):
    with pytest.raises(OpError) as raised:
        relay.validate_relay(
            {"rclone": "/bin/true", "config": "/tmp/config", "remote": "relay", "root": "root", "args": [command]}
        )
    assert raised.value.code == "config_invalid"
    assert "subcommands" in raised.value.message


def test_relay_path_joins_profile_prefix_and_rejects_escape(tmp_path):
    facts = {"rclone": "/bin/true", "config": "/tmp/config", "remote": "relay-remote", "root": "relay/root"}
    assert relay.object_path(facts, ATTEMPT, "payload") == f"relay-remote:relay/root/{ATTEMPT}/payload"
    assert relay.object_path(facts, "check-" + ATTEMPT, "nonce") == f"relay-remote:relay/root/check-{ATTEMPT}/nonce"
    for root in ("../escape", "relay/../escape", "/absolute", "relay//root", "relay/./root", "a\\b"):
        with pytest.raises(OpError) as raised:
            relay.object_path({**facts, "root": root}, ATTEMPT, "payload")
        assert raised.value.code == "config_invalid"
    for prefix in ("", "../escape", "/absolute", "a//b", "bad-id", "check-bad-id"):
        with pytest.raises(OpError) as raised:
            relay.object_path(facts, prefix, "payload")
        assert raised.value.code == "config_invalid"
    with pytest.raises(OpError):
        relay.object_path(facts, ATTEMPT, "other")


@pytest.mark.rclone
def test_check_rejects_unencrypted_or_wrong_config_password(tmp_path, monkeypatch):
    standin, facts = _standin(tmp_path, monkeypatch, "encrypted")
    work = _work(tmp_path)
    standin.config.write_text("[standin]\ntype = local\n", encoding="utf-8")
    standin.config.chmod(0o600)
    with pytest.raises(OpError) as raised:
        relay.credential_check(facts, str(work))
    assert raised.value.code == "config_invalid"
    assert str(standin.config) in raised.value.message
    assert "not encrypted" in raised.value.message

    # Restore the fixture's encrypted config, then deliberately provide a wrong password.
    standin, facts = _standin(tmp_path / "wrong-password", monkeypatch, "encrypted")
    work = _work(tmp_path / "wrong-password")
    wrong_command = tmp_path / "wrong-password-command"
    wrong_command.write_text("#!/bin/sh\nprintf '%s\\n' 'wrong standin password'\n", encoding="utf-8")
    wrong_command.chmod(0o700)
    facts["credential"]["command"] = [str(wrong_command)]
    with pytest.raises(OpError) as raised:
        relay.credential_check(facts, str(work))
    assert raised.value.code == "credential_unavailable"
    assert "wrong standin password" not in raised.value.message
    assert CONFIG_SECRET not in raised.value.message


@pytest.mark.rclone
def test_relay_config_must_be_owned_private_and_regular(tmp_path, monkeypatch):
    standin, facts = _standin(tmp_path, monkeypatch)
    work = _work(tmp_path)
    standin.config.chmod(0o640)
    with pytest.raises(OpError) as raised:
        relay.credential_check(facts, str(work))
    assert raised.value.code == "config_invalid"
    assert str(standin.config) in raised.value.message
    assert "chmod 600" in raised.value.message

    standin.config.chmod(0o600)
    link = tmp_path / "config-link"
    link.symlink_to(standin.config)
    facts["config"] = str(link)
    with pytest.raises(OpError) as raised:
        relay.credential_check(facts, str(work))
    assert raised.value.code == "config_invalid"
    assert str(link) in raised.value.message
    assert "nonsymlink" in raised.value.message


@pytest.mark.rclone
@pytest.mark.parametrize("mode", ["exit", "empty"])
def test_credential_command_failure_or_empty_output_is_unavailable(tmp_path, monkeypatch, mode):
    _standin_relay, facts = _standin(tmp_path, monkeypatch)
    work = _work(tmp_path)
    command_file = tmp_path / "credential-command"
    command_file.write_text(
        "#!/bin/sh\n" + ("exit 1\n" if mode == "exit" else "exit 0\n"),
        encoding="utf-8",
    )
    command_file.chmod(0o700)
    facts["credential"] = {"command": [str(command_file)], "timeout_seconds": 2}
    with pytest.raises(OpError) as raised:
        relay.credential_check(facts, str(work))
    assert raised.value.code == "credential_unavailable"
    assert "hopcopy site unlock SITE" in raised.value.message


@pytest.mark.rclone
def test_credential_command_timeout_kills_child_process_group(tmp_path, monkeypatch):
    _standin_relay, facts = _standin(tmp_path, monkeypatch)
    work = _work(tmp_path)
    pid_file = tmp_path / "child.pid"
    command_file = tmp_path / "slow-credential.py"
    command_file.write_text(
        "import pathlib, subprocess, sys, time\n"
        "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
        "pathlib.Path(sys.argv[1]).write_text(str(child.pid), encoding='ascii')\n"
        "time.sleep(30)\n",
        encoding="utf-8",
    )
    facts["credential"] = {
        "command": [sys.executable, str(command_file), str(pid_file)],
        "timeout_seconds": 1,
    }
    started = time.monotonic()
    with pytest.raises(OpError) as raised:
        relay.credential_check(facts, str(work))
    assert time.monotonic() - started < 4
    assert raised.value.code == "credential_timeout"
    assert "observed" in raised.value.message
    assert raised.value.detail["elapsed_seconds"] >= 1
    pid = int(pid_file.read_text(encoding="ascii"))
    assert not _pid_is_running(pid), "credential command descendant remained alive after timeout"


@pytest.mark.rclone
def test_remote_name_missing_from_config_is_classified(tmp_path, monkeypatch):
    _standin_relay, facts = _standin(tmp_path, monkeypatch)
    work = _work(tmp_path)
    facts["remote"] = "missing-remote"
    with pytest.raises(OpError) as raised:
        relay.credential_check(facts, str(work))
    assert raised.value.code == "remote_missing"
    assert "hopcopy site setup SITE" in raised.value.message


def test_wrong_rclone_path_is_classified_before_config_read(tmp_path):
    config = tmp_path / "absent-config"
    facts = {
        "rclone": str(tmp_path / "missing-rclone"),
        "config": str(config),
        "remote": "standin",
        "root": "relay",
    }
    with pytest.raises(OpError) as raised:
        relay.credential_check(facts, str(tmp_path))
    assert raised.value.code == "rclone_missing"
    assert "correct [relay].rclone" in raised.value.message


@pytest.mark.rclone
def test_relay_operations_require_an_attempt_owned_work_directory(tmp_path, monkeypatch):
    _standin_relay, facts = _standin(tmp_path, monkeypatch)
    with pytest.raises(OpError) as raised:
        relay.delete(facts, str(tmp_path), ATTEMPT, "payload")
    assert raised.value.code == "bad_request"
    assert "owned by a HopCopy attempt" in raised.value.message


@pytest.mark.rclone
def test_relay_ops_hold_work_directory_lock(tmp_path, monkeypatch):
    _standin_relay, facts = _standin(tmp_path, monkeypatch)
    work = _work(tmp_path)
    source = work / "payload.tar"
    source.write_bytes(b"locked relay work")
    with workdir.operation_lock(str(work)):
        with pytest.raises(OpError) as raised:
            ops.relay_upload(
                {"relay": facts, "work_dir": str(work), "prefix": ATTEMPT, "name": "payload", "local": str(source)},
                None,
            )
    assert raised.value.code == "busy"


@pytest.mark.rclone
def test_prune_keeps_nonempty_prefix_and_removes_only_empty_attempt_prefix(tmp_path, monkeypatch):
    _standin_relay, facts = _standin(tmp_path, monkeypatch)
    work = _work(tmp_path)
    source = work / "payload.tar"
    source.write_bytes(b"payload")
    relay.upload(facts, str(work), ATTEMPT, "payload", str(source))
    assert relay.prune(facts, str(work), ATTEMPT) == {"outcome": "kept", "reason": "not_empty"}
    assert relay.download(facts, str(work), ATTEMPT, "payload", str(work / "check.tar"))["outcome"] == "downloaded"
    relay.delete(facts, str(work), ATTEMPT, "payload")
    assert relay.prune(facts, str(work), ATTEMPT) == {"outcome": "removed"}


@pytest.mark.rclone
def test_secrets_never_appear_in_argv_or_in_process_session_frames(tmp_path, monkeypatch):
    standin, facts = _standin(tmp_path, monkeypatch, "crypt")
    bin_dir = tmp_path / "recording rclone"
    bin_dir.mkdir()
    wrapper = bin_dir / "rclone"
    argv_log = tmp_path / "argv.jsonl"
    wrapper.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, pathlib, sys\n"
        "def argv(pid):\n"
        "    try:\n"
        "        raw = pathlib.Path('/proc/{}/cmdline'.format(pid)).read_bytes()\n"
        "        return [part.decode('utf-8', 'replace') for part in raw.split(b'\\x00') if part]\n"
        "    except OSError:\n"
        "        return []\n"
        "parent = os.getppid()\n"
        "siblings = []\n"
        "if pathlib.Path('/proc').is_dir():\n"
        "    for item in pathlib.Path('/proc').iterdir():\n"
        "        if not item.name.isdigit(): continue\n"
        "        try:\n"
        "            fields = (item / 'stat').read_text(encoding='ascii').split()\n"
        "            if int(fields[3]) == parent and int(item.name) != os.getpid():\n"
        "                siblings.append(argv(int(item.name)))\n"
        "        except (OSError, ValueError, IndexError): pass\n"
        "record = {'argv': sys.argv, 'parent_argv': argv(parent), 'sibling_argv': siblings, "
        "'rclone_names': sorted(k for k in os.environ if k.upper().startswith('RCLONE_'))}\n"
        "with open(os.environ['RELAY_ARGV_LOG'], 'a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps(record) + '\\n')\n"
        "binary = os.environ['RELAY_REAL_RCLONE']\n"
        "os.execv(binary, [binary, *sys.argv[1:]])\n",
        encoding="utf-8",
    )
    wrapper.chmod(0o700)
    facts["rclone"] = str(wrapper)
    monkeypatch.setenv("RELAY_ARGV_LOG", str(argv_log))
    monkeypatch.setenv("RELAY_REAL_RCLONE", standin.binary)
    work = _work(tmp_path)
    source = work / "payload.tar"
    source.write_bytes(b"crypt payload")

    session = Session.open(
        InProcessTransport(),
        user=__import__("pwd").getpwuid(os.getuid()).pw_name,
        hostnames=["*"],
        package="hopcopy.endpoint",
        modules={},
        ops=["ops"],
    )
    try:
        request = {"id": 1, "op": "relay_check", "args": {"relay": facts}}
        frame = session._dispatcher.handle(request)
        encoded_frame = json.dumps(frame, sort_keys=True)
        assert frame["ok"] is True, frame
        assert CRYPT_PASSWORD not in encoded_frame
        assert CRYPT_SALT not in encoded_frame
        assert relay.upload(facts, str(work), ATTEMPT, "payload", str(source)) == {"outcome": "uploaded"}
    finally:
        session.close()

    records = [json.loads(line) for line in argv_log.read_text(encoding="utf-8").splitlines()]
    observed_argv = json.dumps(records, sort_keys=True)
    for secret in (CRYPT_PASSWORD, CRYPT_SALT):
        assert secret not in observed_argv
    assert any("RCLONE_CONFIG_STANDIN-CRYPT_PASSWORD" in record["rclone_names"] for record in records)
    assert any("RCLONE_CONFIG_STANDIN-CRYPT_PASSWORD2" in record["rclone_names"] for record in records)


@pytest.mark.rclone
def test_rclone_stderr_redacts_remote_secret_values(tmp_path, monkeypatch):
    _standin_relay, facts = _standin(tmp_path, monkeypatch, "crypt")
    work = _work(tmp_path)
    extra_command = tmp_path / "token-value"
    extra_command.write_text("#!/bin/sh\nprintf '%s\\n' 'standin token secret'\n", encoding="utf-8")
    extra_command.chmod(0o700)
    facts["secrets"]["token"] = {"command": [str(extra_command)], "obscure": False}
    fake = tmp_path / "rclone-error"
    fake.write_text(
        "#!/usr/bin/env python3\n"
        "import os, sys\n"
        "if sys.argv[-2:] == ['obscure', '-']:\n"
        "    sys.stdin.buffer.read()\n"
        "    sys.stdout.write('opaque-test-value\\n')\n"
        "    raise SystemExit(0)\n"
        "for key, value in os.environ.items():\n"
        "    if key.startswith('RCLONE_CONFIG_STANDIN-CRYPT_'):\n"
        "        sys.stderr.write(value + '\\n')\n"
        "sys.stderr.write('provider failure\\n')\n"
        "raise SystemExit(1)\n",
        encoding="utf-8",
    )
    fake.chmod(0o700)
    facts["rclone"] = str(fake)
    source = work / "payload.tar"
    source.write_bytes(b"payload")

    with pytest.raises(OpError) as raised:
        relay.upload(facts, str(work), ATTEMPT, "payload", str(source))
    assert raised.value.code == "relay_unavailable"
    assert "provider failure" in raised.value.message
    for secret in (CRYPT_PASSWORD, CRYPT_SALT, "opaque-test-value", "standin token secret"):
        assert secret not in raised.value.message


@pytest.mark.rclone
def test_delete_does_not_treat_404_text_as_missing(tmp_path, monkeypatch):
    _standin_relay, facts = _standin(tmp_path, monkeypatch)
    work = _work(tmp_path)
    fake = tmp_path / "rclone-error"
    fake.write_text(
        "#!/usr/bin/env python3\nimport sys\nsys.stderr.write('404 not found\\n')\nraise SystemExit(1)\n",
        encoding="utf-8",
    )
    fake.chmod(0o700)
    facts["rclone"] = str(fake)

    with pytest.raises(OpError) as raised:
        relay.delete(facts, str(work), ATTEMPT, "payload")
    assert raised.value.code == "relay_unavailable"
    assert raised.value.detail == {"returncode": 1}
    assert "404 not found" in raised.value.message


@pytest.mark.rclone
def test_prune_treats_directory_not_found_exit_as_already_removed(tmp_path, monkeypatch):
    _standin_relay, facts = _standin(tmp_path, monkeypatch)
    work = _work(tmp_path)
    fake = tmp_path / "rclone-missing-directory"
    fake.write_text(
        "#!/usr/bin/env python3\nimport sys\nsys.stderr.write('directory missing\\n')\nraise SystemExit(3)\n",
        encoding="utf-8",
    )
    fake.chmod(0o700)
    facts["rclone"] = str(fake)

    assert relay.prune(facts, str(work), ATTEMPT) == {"outcome": "removed"}


@pytest.mark.parametrize(("version", "expected"), (("1.67.0", 78), ("1.68.0", 0)))
def test_config_encryption_setup_needs_an_rclone_that_has_the_command(tmp_path, version, expected):
    # `rclone config encryption set` first appears in rclone 1.68.0; an older rclone prints usage and fails.
    calls = tmp_path / "calls.txt"
    fake = tmp_path / "rclone"
    fake.write_text(
        "#!/bin/sh\n"
        f'if [ "$1" = version ]; then echo "rclone v{version}"; exit 0; fi\n'
        f'printf "%s\\n" "$*" >> "{calls}"\n',
        encoding="utf-8",
    )
    fake.chmod(0o755)
    facts = {"rclone": str(fake), "config": str(tmp_path / "rclone.conf"), "remote": "standin", "root": "relay"}

    assert relay.site_setup_interactive(facts, "encryption") == expected
    called = calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []
    assert any(line.endswith("config encryption set") for line in called) == (expected == 0)
