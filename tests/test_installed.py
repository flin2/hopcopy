# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Check an explicitly selected HopCopy build in a clean environment."""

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


def _run(command: list[str], *, env: dict[str, str], cwd: Path) -> subprocess.CompletedProcess[str]:
    completed = subprocess.run(
        command,
        capture_output=True,
        text=True,
        cwd=cwd,
        env=env,
        timeout=90,
        check=False,
    )
    assert completed.returncode == 0, (
        f"command failed with exit {completed.returncode}: {command!r}\n"
        f"stdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    )
    return completed


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    for key in tuple(env):
        if key.startswith(("RCLONE_", "XDG_")) or key in {"PYTHONHOME", "PYTHONPATH", "SSH_AUTH_SOCK"}:
            env.pop(key)
    assert "PYTHONPATH" not in env
    return env


def _fresh_env(home: Path, wrapper_dir: Path, venv_bin: Path) -> dict[str, str]:
    env = _clean_env()
    env.update(
        HOME=str(home),
        PATH=os.pathsep.join((str(wrapper_dir), str(venv_bin), env.get("PATH", os.defpath))),
    )
    return env


def _write_site(path: Path, *, key: str, user: str, alias: str, parents: list[Path]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    parent_list = json.dumps([str(parent) for parent in parents])
    path.write_text(
        "schema = 1\n\n"
        "[site]\n"
        f"key = {json.dumps(key)}\n"
        f"user = {json.dumps(user)}\n"
        'hostnames = ["*"]\n\n'
        "[ssh]\n"
        f"alias = {json.dumps(alias)}\n"
        'python = "python3"\n'
        "\n[work]\n"
        f"parents = {parent_list}\n",
        encoding="utf-8",
    )


def _artifact_path() -> tuple[Path, bool]:
    value = os.environ.get("HOPCOPY_TEST_ARTIFACT")
    if not value:
        pytest.skip("set HOPCOPY_TEST_ARTIFACT to a built .whl, .tar.gz, or .zip artefact")
    artifact = Path(value).expanduser().resolve()
    assert artifact.is_file(), f"HOPCOPY_TEST_ARTIFACT is not a file: {artifact}"
    is_sdist = artifact.name.endswith((".tar.gz", ".zip"))
    assert artifact.suffix == ".whl" or is_sdist, f"unsupported HopCopy artefact: {artifact.name}"
    return artifact, is_sdist


@pytest.mark.sshd
def test_installed_artifact(tmp_path: Path) -> None:
    artifact, is_sdist = _artifact_path()
    venv = tmp_path / "venv"
    venv_args = [sys.executable, "-m", "venv"]
    if is_sdist:
        # With --no-index, pip cannot fetch setuptools for an isolated sdist build.
        # Expose the running interpreter's build tools and install no other package.
        venv_args.append("--system-site-packages")
    venv_args.append(str(venv))
    subprocess.run(venv_args, check=True, capture_output=True, text=True, timeout=90, env=_clean_env())

    venv_python = venv / "bin" / "python"
    venv_bin = venv / "bin"
    install = [str(venv_python), "-m", "pip", "install", "--no-index", "--no-deps"]
    if is_sdist:
        install.append("--no-build-isolation")
    install.append(str(artifact))
    process_env = _clean_env()
    _run(install, env=process_env, cwd=tmp_path)

    package_dir = (
        Path(
            _run(
                [str(venv_python), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                env=process_env,
                cwd=tmp_path,
            ).stdout.strip()
        )
        / "hopcopy"
    )
    assert package_dir.is_dir(), f"installed package directory is missing: {package_dir}"

    version_text = (ROOT / "src" / "hopcopy" / "__init__.py").read_text(encoding="utf-8")
    match = re.search(r'^__version__\s*=\s*[\'"]([^\'"]+)[\'"]\s*$', version_text, re.MULTILINE)
    assert match is not None, "src/hopcopy/__init__.py does not define a literal __version__"
    source_version = match.group(1)
    home = tmp_path / "home"
    home.mkdir()
    wrapper_dir = tmp_path / "wrapper-bin"
    wrapper_dir.mkdir()
    env = _fresh_env(home, wrapper_dir, venv_bin)
    hopcopy = venv_bin / "hopcopy"

    version = json.loads(_run([str(hopcopy), "version", "--json"], env=env, cwd=tmp_path).stdout)
    assert version["ok"] is True, version
    assert version["result"]["package_version"] == source_version, version

    source_package = ROOT / "src" / "hopcopy"
    source_files = {
        path.relative_to(source_package)
        for path in source_package.rglob("*")
        if path.is_file() and "__pycache__" not in path.relative_to(source_package).parts
    }
    missing = sorted(str(relative) for relative in source_files if not (package_dir / relative).is_file())
    different = sorted(
        str(relative)
        for relative in source_files
        if (package_dir / relative).is_file()
        and (package_dir / relative).read_bytes() != (source_package / relative).read_bytes()
    )
    assert not missing, f"installed artefact is missing package files: {missing}"
    assert not different, f"installed package files differ from the source tree: {different}"

    user = pwd.getpwuid(os.getuid()).pw_name
    config_dir = home / ".config" / "hopcopy"
    config_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text('[alias]\nworkstation = "local"\ncluster1 = "cluster1"\n', encoding="utf-8")
    work_parent = home / ".cache" / "hopcopy-work"
    work_parent.mkdir(parents=True)
    _write_site(
        config_dir / "sites" / "workstation.toml", key="workstation", user=user, alias="local", parents=[work_parent]
    )
    workstation_check = json.loads(
        _run([str(hopcopy), "site", "check", "workstation", "--json"], env=env, cwd=tmp_path).stdout
    )
    assert workstation_check["ok"] is True, workstation_check

    remote_home = tmp_path / "remote-home"
    remote_work_parent = remote_home / ".cache" / "hopcopy-work"
    with PrivateSSHServer(tmp_path / "sshd", remote_home=remote_home) as server:
        ssh = shutil.which("ssh")
        assert ssh is not None
        client_config = tmp_path / "cluster1-client.conf"
        config_text = server.ssh_config.read_text(encoding="utf-8")
        assert "Host standin\n" in config_text
        client_config.write_text(config_text.replace("Host standin\n", "Host cluster1\n", 1), encoding="utf-8")
        wrapper = wrapper_dir / "ssh"
        wrapper.write_text(
            f'#!/bin/sh\nexec {shlex.quote(ssh)} -F {shlex.quote(str(client_config))} "$@"\n',
            encoding="utf-8",
        )
        wrapper.chmod(0o700)
        remote_work_parent.mkdir(parents=True)
        _write_site(
            config_dir / "sites" / "cluster1.toml",
            key="cluster1",
            user=user,
            alias="cluster1",
            parents=[remote_work_parent],
        )

        source = tmp_path / "installed-source.txt"
        source.write_bytes(b"installed HopCopy direct copy\n")
        copied = remote_home / "installed-copy.txt"
        _run(
            [str(hopcopy), "copy", str(source), "cluster1:~/installed-copy.txt", "--json"],
            env=env,
            cwd=tmp_path,
        )
        assert copied.read_bytes() == source.read_bytes()
