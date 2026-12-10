# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

from hopcopy.cli import main
from hopcopy.common.checkpoints import install_test_hook
from hopcopy.common.config import effective_alias
from hopcopy.common.transport import (
    InProcessTransport,
    LocalProcessTransport,
    SSHTransport,
    install_transport_override,
)

ROOT = Path(__file__).resolve().parents[2]
TRANSPORTS_ENV = "HOPCOPY_TEST_TRANSPORTS"


def _install_transports(env: dict[str, str]) -> None:
    transports_path = env.get(TRANSPORTS_ENV)
    if not transports_path:
        return
    transports = json.loads(Path(transports_path).read_text(encoding="utf-8"))
    if not isinstance(transports, dict):
        raise ValueError("test transports must be a JSON object")

    def override(site: Any, config: Any) -> Any | None:
        entry = transports.get(site.key)
        if entry is None:
            return None
        if not isinstance(entry, dict):
            raise ValueError(f"transport for {site.key!r} must be an object")
        kind = entry.get("kind")
        if kind == "local-process":
            return LocalProcessTransport(
                entry["python"],
                home=entry.get("home"),
                cwd=entry.get("cwd"),
            )
        if kind == "ssh":
            return SSHTransport(
                effective_alias(site, config).value,
                fresh_login=site.ssh["fresh_login"],
                login_shell=site.ssh["login_shell"],
                python=site.ssh["python"],
                ssh_config=entry["ssh_config"],
            )
        if kind == "in-process":
            return InProcessTransport()
        raise ValueError(f"unknown transport kind for {site.key!r}: {kind!r}")

    install_transport_override(override)


def run_tool(
    args: list[str] | tuple[str, ...],
    *,
    env: dict[str, str],
    transports: dict[str, dict[str, Any]] | None = None,
    test: str | None = None,
    cwd: str | os.PathLike[str] | None = None,
    timeout: float = 60,
) -> subprocess.CompletedProcess[str]:
    """Run the CLI in a child process with test-only hooks and transports."""
    environment = dict(env)
    for key in tuple(environment):
        if key.startswith("RCLONE_") or key == "SSH_AUTH_SOCK":
            environment.pop(key, None)
    if test is None:
        environment.pop("HOPCOPY_TEST", None)
    else:
        environment["HOPCOPY_TEST"] = test
    if transports is None:
        environment.pop(TRANSPORTS_ENV, None)
    else:
        map_path = Path(environment["HOME"]) / "transports.json"
        map_path.write_text(json.dumps(transports), encoding="utf-8")
        environment[TRANSPORTS_ENV] = str(map_path)
    environment["PYTHONPATH"] = os.pathsep.join((str(ROOT / "src"), str(ROOT / "tests")))
    completed = subprocess.run(
        [sys.executable, "-m", "support.launcher", *(str(item) for item in args)],
        cwd=ROOT / "tests" if cwd is None else cwd,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=timeout,
    )
    if "--json" in args and completed.stdout.strip():
        _record_contract_envelope(args, completed, environment)
    return completed


def _record_contract_envelope(args, completed, environment):
    """Persist declared command envelopes for an order-independent session check."""
    try:
        lines = completed.stdout.splitlines()
        envelope = json.loads(lines[-1])
    except (IndexError, json.JSONDecodeError):
        return
    if not isinstance(envelope, dict) or "result" not in envelope:
        return
    command = _contract_command(args)
    directory = Path(
        environment.get(
            "HOPCOPY_TEST_RESULTS_DIR",
            str(Path(environment["HOME"]).parent / "contract-results"),
        )
    )
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{uuid.uuid4().hex}.json"
    path.write_text(
        json.dumps(
            {"command": command, "envelope": envelope, "exit": completed.returncode, "stdout_lines": lines[:-1]}
        ),
        encoding="utf-8",
    )


def _contract_command(args):
    positional = [str(item) for item in args if not str(item).startswith("-")]
    if not positional:
        return ""
    command = positional[0]
    if command == "site":
        return "site " + (positional[1] if len(positional) > 1 else "")
    if command == "copy" and "--plan" in args:
        return "copy --plan"
    if command == "receipt" and "--files" in args:
        return "receipt --files"
    return command


def main_with_test_hooks(args: list[str]) -> int:
    install_test_hook()
    _install_transports(os.environ)
    return main(args)


if __name__ == "__main__":
    raise SystemExit(main_with_test_hooks(sys.argv[1:]))
