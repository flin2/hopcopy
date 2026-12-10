# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Run the README quick start against isolated local stand-ins."""

from __future__ import annotations

import json
import os
import pwd
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from support.launcher import ROOT
from support.sshd import PrivateSSHServer


def _quickstart_blocks() -> list[str]:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    section_match = re.search(r"(?ms)^## Quick start\s*$(.*?)(?=^## |\Z)", readme)
    assert section_match is not None, "README is missing its Quick start section"
    return re.findall(r"(?ms)^```sh\s*\n(.*?)\n```\s*$", section_match.group(1))


def _real_home_state(home: Path) -> dict[str, tuple]:
    state = {}
    for relative in (Path(".cache/hopcopy-work"), Path("hopcopy-quickstart"), Path(".config/hopcopy")):
        path = home / relative
        if not os.path.lexists(path):
            state[str(relative)] = ("missing",)
            continue
        if path.is_dir() and not path.is_symlink():
            entries = [path, *(Path(root) / name for root, dirs, files in os.walk(path) for name in dirs + files)]
        else:
            entries = [path]
        for entry in entries:
            info = entry.lstat()
            key = str(relative / entry.relative_to(path)) if entry != path else str(relative)
            state[key] = (
                "symlink" if entry.is_symlink() else "directory" if entry.is_dir() else "file",
                info.st_mode,
                info.st_size,
                info.st_mtime_ns,
                info.st_ino,
            )
    return state


def _fail_quickstart(block_number: int, completed: subprocess.CompletedProcess) -> None:
    lines = (completed.stderr or completed.stdout).splitlines()
    detail = "\n".join(lines[-20:]).strip()
    pytest.fail(f"README quick-start block {block_number} failed as written (exit {completed.returncode}): {detail}")


def _run_block(block: str, number: int, *, env: dict, cwd: Path) -> str:
    script = cwd / f"quickstart-block-{number}.sh"
    script.write_text(block + "\n", encoding="utf-8")
    completed = subprocess.run(
        ["bash", "-e", "-x", str(script)],
        capture_output=True,
        text=True,
        cwd=cwd,
        env=env,
        timeout=120,
        check=False,
    )
    if completed.returncode != 0:
        _fail_quickstart(number, completed)
    return completed.stdout


def _write_standin_config(home: Path) -> Path:
    config = home / ".config" / "rclone" / "rclone.conf"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text("[standin]\ntype = local\nnounc = true\n", encoding="utf-8")
    config.chmod(0o600)
    return config


@pytest.mark.sshd
@pytest.mark.rclone
def test_readme_quickstart_as_written(tmp_path: Path, request: pytest.FixtureRequest) -> None:
    blocks = _quickstart_blocks()
    assert len(blocks) == 2, f"expected the README quick start's two shell blocks, found {len(blocks)}"

    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    real_home_before = _real_home_state(real_home)

    def verify_real_home() -> None:
        assert _real_home_state(real_home) == real_home_before

    request.addfinalizer(verify_real_home)
    workstation_home = tmp_path / "workstation-home"
    remote_home = tmp_path / "cluster1-home"
    workstation_home.mkdir()
    remote_home.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    remote_default_path = os.defpath

    python = sys.executable
    hopcopy = bin_dir / "hopcopy"
    hopcopy.write_text(
        f'#!/bin/sh\nPYTHONPATH={shlex.quote(str(ROOT / "src"))} exec {shlex.quote(python)} -m hopcopy "$@"\n',
        encoding="utf-8",
    )
    hopcopy.chmod(0o700)

    ssh = shutil.which("ssh")
    rclone = shutil.which("rclone")
    assert ssh is not None and rclone is not None
    rclone_link = bin_dir / "rclone"
    rclone_link.symlink_to(os.path.abspath(rclone))

    env = os.environ.copy()
    for key in tuple(env):
        if key.startswith("XDG_") or key.startswith("RCLONE_") or key == "SSH_AUTH_SOCK":
            env.pop(key, None)
    env.update(
        HOME=str(workstation_home),
        PATH=os.pathsep.join((str(bin_dir), env.get("PATH", os.defpath))),
    )

    # The README's relative relay root resolves under the shared temporary CWD.
    remote_cwd = tmp_path
    with PrivateSSHServer(
        tmp_path / "sshd",
        remote_home=remote_home,
        remote_cwd=remote_cwd,
        remote_path=os.pathsep.join((str(bin_dir), remote_default_path)),
    ) as server:
        ssh_config = tmp_path / "cluster1-client.conf"
        ssh_config.write_text(
            server.ssh_config.read_text(encoding="utf-8").replace("Host standin\n", "Host cluster1\n"),
            encoding="utf-8",
        )
        wrapper = bin_dir / "ssh"
        wrapper.write_text(
            f'#!/bin/sh\nexec {shlex.quote(ssh)} -F {shlex.quote(str(ssh_config))} "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o700)

        env["HOPCOPY_TEST_SSH_CONFIG"] = str(ssh_config)
        observed_home = subprocess.run(
            [str(wrapper), "cluster1", 'printf %s "$HOME"'],
            capture_output=True,
            text=True,
            cwd=remote_cwd,
            env=env,
            timeout=20,
            check=False,
        )
        assert observed_home.returncode == 0, observed_home.stderr
        assert observed_home.stdout == str(remote_home)

        first_output = _run_block(blocks[0], 1, env=env, cwd=tmp_path)
        direct_source = workstation_home / "hopcopy-quickstart" / "input.txt"
        direct_copy = remote_home / "hopcopy-quickstart" / "input.txt"
        assert direct_source.exists(), first_output
        assert direct_source.read_text(encoding="utf-8") == "HopCopy quick start\n"
        assert direct_copy.read_text(encoding="utf-8") == direct_source.read_text(encoding="utf-8")

        local_config = _write_standin_config(workstation_home)
        remote_config = _write_standin_config(remote_home)
        assert local_config.read_bytes() == remote_config.read_bytes()
        assert local_config.stat().st_mode & 0o777 == 0o600
        assert remote_config.stat().st_mode & 0o777 == 0o600
        relay_backing = tmp_path / "hopcopy-quickstart"

        output = _run_block(blocks[1], 2, env=env, cwd=tmp_path)
        final_line = output.rstrip().splitlines()[-1]
        try:
            envelope = json.loads(final_line)
        except ValueError as exc:
            pytest.fail(f"README relay copy did not end with a JSON envelope: {final_line!r}: {exc}")
        assert envelope["ok"] is True, envelope
        assert envelope["result"]["route"] == "relay", envelope
        relay_source = workstation_home / "hopcopy-quickstart" / "large-input.bin"
        relay_copy = remote_home / "hopcopy-quickstart" / "input-relay.bin"
        assert relay_source.stat().st_size == 2 * 1024 * 1024
        assert relay_copy.read_bytes() == relay_source.read_bytes()
        assert not relay_backing.exists() or not any(relay_backing.rglob("*")), relay_backing
