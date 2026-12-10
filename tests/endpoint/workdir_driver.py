# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Start a real endpoint process with the work-directory operations loaded."""

import os
import subprocess
from pathlib import Path

import hopcopy.endpoint as endpoint_package
from endpoint.driver import ENDPOINT_DIR, FRAMING, EndpointProcess, _read_initial, _write_all
from hopcopy.common.checkpoints import endpoint_checkpoints, install_test_hook, uninstall_test_hook
from hopcopy.common.session import endpoint_modules
from hopcopy.common.tool import TEST_ENV


def start_workdir_process(interpreter, cwd, home, checkpoint=None):
    """Launch endpoint ops without a socket transport, optionally stopping at a checkpoint."""
    checkpoints = []
    if checkpoint is not None:
        install_test_hook({TEST_ENV: f"checkpoint={checkpoint}"})
        try:
            checkpoints = endpoint_checkpoints()
        finally:
            uninstall_test_hook()

    boundary = FRAMING.new_boundary()
    modules = endpoint_modules(endpoint_package)
    code = {
        "protocol": 1,
        "package": endpoint_package.__name__,
        "modules": modules,
        "entry": "server",
        "ops": ["ops"],
    }
    hello = {"protocol": 1, "idle_seconds": None, "checkpoints": checkpoints, "attach": None, "test": {}}
    loader = (ENDPOINT_DIR / "loader.py").read_text(encoding="utf-8")
    environment = os.environ.copy()
    environment["HOME"] = str(home)
    process = subprocess.Popen(
        [interpreter, "-I", "-c", loader],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(Path(cwd)),
        env=environment,
        bufsize=0,
    )
    _write_all(process.stdin, (boundary + "\n").encode("ascii"))
    _write_all(process.stdin, FRAMING.encode(boundary, "code", code))
    _write_all(process.stdin, FRAMING.encode(boundary, "hello", hello))
    first_frame = _read_initial(process, boundary)
    return EndpointProcess(process, boundary, first_frame=first_frame)
