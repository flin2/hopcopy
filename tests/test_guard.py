# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import re
import sys
from io import StringIO
from pathlib import Path

import pytest

from hopcopy.cli import main
from support.sites import tool_env, write_config, write_site

ROOT = Path(__file__).resolve().parents[1]


def _setup(tmp_path, monkeypatch, *, sites=("cluster1",)):
    env = tool_env(tmp_path)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    write_site(env, "cluster1", alias="ssh-alias", hostnames=("*.cluster1.example",))
    write_config(env, aliases={"cluster1": "alias"}, values={"guard": {"sites": list(sites)}})
    return env


def _invoke(monkeypatch, capsys, command, *, stdin=None):
    if stdin is not None:
        monkeypatch.setattr(sys, "stdin", StringIO(stdin))
        args = ["guard", "--json"]
    else:
        args = ["guard", "--json", "--command", command]
    code = main(args)
    output = capsys.readouterr()
    return code, json.loads(output.out)


def _assert_denied(monkeypatch, capsys, command, *, fix, site="cluster1", tool="scp"):
    code, envelope = _invoke(monkeypatch, capsys, command)
    assert code == 3
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "guard_denied"
    assert envelope["result"] == {
        "verdict": "deny",
        "reason": "protected_site_operand",
        "fix": fix,
        "site": site,
        "tool": tool,
    }


def test_alias_is_denied_with_hopcopy_copy_fix(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch)
    _assert_denied(monkeypatch, capsys, "scp file alias:dir", fix="hopcopy copy file cluster1:dir")
    code, envelope = _invoke(monkeypatch, capsys, "scp file outside:dir")
    assert code == 0
    assert envelope["result"]["verdict"] == "allow"


@pytest.mark.parametrize(
    ("command", "fix", "tool"),
    [
        ("scp -P 22 user@login1.cluster1.example:dir", "hopcopy copy SRC cluster1:dir", "scp"),
        ("scp file ssh-alias:dir", "hopcopy copy file cluster1:dir", "scp"),
        ("scp file cluster1:dir", "hopcopy copy file cluster1:dir", "scp"),
        ("scp scp://alice@login1.cluster1.example/dir", "hopcopy copy SRC cluster1:/dir", "scp"),
        ("sftp sftp://alias/dir", "hopcopy copy SRC cluster1:/dir", "sftp"),
        ("rsync -a d/ alias::module", "hopcopy copy d/ cluster1::module", "rsync"),
        (
            'rsync -av -e "ssh -p 2222" d/ alias:d/',
            "hopcopy copy d/ cluster1:d/",
            "rsync",
        ),
        ("rsync -av --rsh 'ssh -p 2222' d/ alias:d/", "hopcopy copy d/ cluster1:d/", "rsync"),
        ("sftp alias", "hopcopy copy SRC cluster1:PATH", "sftp"),
        ("rclone copy x alias:y", "hopcopy copy x cluster1:y", "rclone"),
        (
            "sudo --user alice -- env -i A=1 /usr/bin/scp file alias:dir",
            "hopcopy copy file cluster1:dir",
            "scp",
        ),
        ("A=1 command -- scp file alias:dir", "hopcopy copy file cluster1:dir", "scp"),
        ("exec -a transfer scp file alias:dir", "hopcopy copy file cluster1:dir", "scp"),
        ("nohup -- scp file alias:dir", "hopcopy copy file cluster1:dir", "scp"),
        ("time -p -- scp file alias:dir", "hopcopy copy file cluster1:dir", "scp"),
        ("printf ok | scp file alias:dir", "hopcopy copy file cluster1:dir", "scp"),
        ("printf ok || scp file alias:dir", "hopcopy copy file cluster1:dir", "scp"),
        ("printf ok && rsync file alias:dir", "hopcopy copy file cluster1:dir", "rsync"),
        ("printf ok\nscp file alias:dir", "hopcopy copy file cluster1:dir", "scp"),
        ("cd /data &&\nscp file alias:dir", "hopcopy copy file cluster1:dir", "scp"),
        ("cd /data  # note\nscp file alias:dir", "hopcopy copy file cluster1:dir", "scp"),
        ("rsync -a \\\n  d/ alias:d/", "hopcopy copy d/ cluster1:d/", "rsync"),
        ("rclone -q copy alias:results ./results", "hopcopy copy cluster1:results ./results", "rclone"),
        ("sftp -B 65536 alias", "hopcopy copy SRC cluster1:PATH", "sftp"),
        ("rclone -c copy alias:results ./results", "hopcopy copy cluster1:results ./results", "rclone"),
        ("rclone -M copy alias:results ./results", "hopcopy copy cluster1:results ./results", "rclone"),
        (
            "rclone --error-on-no-transfer copy alias:results ./results",
            "hopcopy copy cluster1:results ./results",
            "rclone",
        ),
        ("sftp -s sftp alias", "hopcopy copy SRC cluster1:PATH", "sftp"),
        ("sftp -X nrequests=64 alias", "hopcopy copy SRC cluster1:PATH", "sftp"),
    ],
)
def test_remote_transfer_forms_are_denied(tmp_path, monkeypatch, capsys, command, fix, tool):
    _setup(tmp_path, monkeypatch)
    _assert_denied(monkeypatch, capsys, command, fix=fix, tool=tool)


@pytest.mark.parametrize("command", ["ssh alias ls", "cp a b", "git push", "rsync a b"])
def test_non_transfer_or_local_commands_are_allowed(tmp_path, monkeypatch, capsys, command):
    _setup(tmp_path, monkeypatch)
    code, envelope = _invoke(monkeypatch, capsys, command)
    assert code == 0
    assert envelope["result"]["verdict"] == "allow"


def test_pipeline_denial_and_unprotected_site_allowance(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch)
    _assert_denied(monkeypatch, capsys, "echo ready; scp x alias:y", fix="hopcopy copy x cluster1:y")
    code, envelope = _invoke(monkeypatch, capsys, "rsync -av d/ outside:d/")
    assert code == 0
    assert envelope["result"]["verdict"] == "allow"


@pytest.mark.parametrize(
    ("command", "expected_code", "expected_verdict"),
    [
        ('scp file alias:dir "', 3, "deny"),
        ('scp file outside:dir "', 0, "allow"),
        ('cp file alias:dir "', 0, "allow"),
        ('echo "scp outside:dir', 0, "allow"),
    ],
)
def test_unbalanced_quotes_are_denied_only_for_program_and_protected_name(
    tmp_path, monkeypatch, capsys, command, expected_code, expected_verdict
):
    _setup(tmp_path, monkeypatch)
    code, envelope = _invoke(monkeypatch, capsys, command)
    assert code == expected_code
    assert envelope["result"]["verdict"] == expected_verdict
    if expected_verdict == "deny":
        assert envelope["result"]["reason"] == "unparseable_command_mentions_protected_site"


def test_command_flag_and_standard_input_agree(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch)
    command = "scp file alias:dir"
    command_code, command_envelope = _invoke(monkeypatch, capsys, command)
    stdin_code, stdin_envelope = _invoke(monkeypatch, capsys, None, stdin=command)
    assert (command_code, command_envelope) == (stdin_code, stdin_envelope)


def test_unknown_protected_site_is_a_config_error_naming_the_key(tmp_path, monkeypatch, capsys):
    env = tool_env(tmp_path)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    write_config(env, values={"guard": {"sites": ["missing-site"]}})
    code, envelope = _invoke(monkeypatch, capsys, "cp a b")
    assert code == 2
    assert envelope["error"]["code"] == "config_invalid"
    assert "missing-site" in envelope["error"]["message"]


def test_empty_protected_site_list_allows_everything(tmp_path, monkeypatch, capsys):
    _setup(tmp_path, monkeypatch, sites=())
    code, envelope = _invoke(monkeypatch, capsys, 'scp file alias:dir "')
    assert code == 0
    assert envelope["result"]["verdict"] == "allow"
    assert envelope["result"]["reason"] == "no_protected_sites"


def test_guard_source_has_no_literal_host_or_domain():
    source = (ROOT / "src" / "hopcopy" / "guard.py").read_text(encoding="utf-8")
    assert re.search(r"\b(?:cluster|login)\d+\b|\b[a-z0-9-]+\.(?:example|com|org|net)\b", source, re.I) is None
