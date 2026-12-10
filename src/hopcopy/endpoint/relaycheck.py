# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Endpoint operations for relay site checks and guarded rclone passthrough."""

import base64
import json
import os
import subprocess
import sys
import tempfile

from . import relay, workdir
from .server import OpError


def _arguments(args, required):
    if not isinstance(args, dict):
        raise OpError("bad_request", "operation arguments must be an object")
    missing = set(required) - set(args)
    extra = set(args) - set(required)
    if missing:
        raise OpError("bad_request", "missing arguments: " + ", ".join(sorted(missing)))
    if extra:
        raise OpError("bad_request", "unexpected arguments: " + ", ".join(sorted(extra)))
    return args


def _resolved_relay(facts, ctx):
    if not isinstance(facts, dict):
        raise OpError("config_invalid", "relay facts must be a table")
    resolved = dict(facts)
    user = ctx.hello.get("user")
    home = ctx.hello.get("home")
    if not isinstance(home, str) or not home:
        from .server import endpoint_home

        home = endpoint_home()
    for name in ("rclone", "config"):
        path, error = workdir.resolve_path(facts.get(name), home, user)
        if error is not None:
            raise OpError("config_invalid", f"relay {name} path cannot be resolved: {error}")
        resolved[name] = path
    return resolved


def _check_result(name, error=None):
    if error is None:
        return {"name": name, "ok": True, "detail": "available", "fix": None}
    fixes = {
        "relay.rclone": "Install it or correct [relay] rclone",
        "relay.config": "correct [relay] config and its permissions",
        "relay.credential": "Try hopcopy site unlock SITE; if the command works by hand, check the credential settings",
        "relay.remote": "hopcopy site setup SITE",
    }
    if name == "relay.credential" and error.code == "credential_timeout":
        fixes[name] = "Try hopcopy site unlock SITE; if the command works by hand, raise timeout_seconds"
    elif name == "relay.credential":
        fixes[name] = (
            "Try hopcopy site unlock SITE; if it still fails, store the password where the command reads it, "
            "or correct [relay] credential or [relay.secrets]"
        )
    return {"name": name, "ok": False, "detail": error.message, "fix": fixes[name], "code": error.code}


def relay_site_checks(args, ctx):
    """Return ordered rclone, configuration, credential, and remote checks."""
    args = _arguments(args, ("relay",))
    try:
        facts = relay.validate_relay(_resolved_relay(args["relay"], ctx))
    except OpError as exc:
        return {"checks": [_check_result("relay.config", exc)]}

    try:
        relay._require_rclone(facts)
    except OpError as exc:
        return {"checks": [_check_result("relay.rclone", exc)]}
    rclone_check = _check_result("relay.rclone")

    try:
        relay._check_config_file(facts)
    except OpError as exc:
        return {"checks": [rclone_check, _check_result("relay.config", exc)]}
    config_check = _check_result("relay.config")

    try:
        relay.credential_check(facts)
    except OpError as exc:
        if exc.code in ("credential_timeout", "credential_unavailable"):
            failed = _check_result("relay.credential", exc)
        elif exc.code == "remote_missing":
            return {
                "checks": [
                    rclone_check,
                    config_check,
                    _check_result("relay.credential"),
                    _check_result("relay.remote", exc),
                ]
            }
        elif exc.code == "rclone_missing":
            return {"checks": [_check_result("relay.rclone", exc)]}
        else:
            failed = _check_result("relay.config", exc)
        return {"checks": [rclone_check, config_check, failed]}
    return {
        "checks": [
            rclone_check,
            config_check,
            _check_result("relay.credential"),
            _check_result("relay.remote"),
        ]
    }


def relay_nonce_write(args, ctx):
    args = _arguments(args, ("work_dir", "nonce"))
    relay._validate_work_dir(args["work_dir"])
    try:
        value = base64.b64decode(args["nonce"], validate=True)
    except (TypeError, ValueError) as exc:
        raise OpError("bad_request", "nonce must be base64 text") from exc
    path = os.path.join(args["work_dir"], "nonce")
    try:
        with workdir.operation_lock(args["work_dir"]):
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(descriptor, "wb") as output:
                output.write(value)
                output.flush()
                os.fsync(output.fileno())
    except OSError as exc:
        raise OpError("relay_unavailable", f"cannot write round-trip nonce: {exc}") from exc
    return {"written": True}


def relay_nonce_compare(args, ctx):
    args = _arguments(args, ("work_dir", "nonce"))
    relay._validate_work_dir(args["work_dir"])
    try:
        expected = base64.b64decode(args["nonce"], validate=True)
    except (TypeError, ValueError) as exc:
        raise OpError("bad_request", "nonce must be base64 text") from exc
    path = os.path.join(args["work_dir"], "nonce")
    try:
        with workdir.operation_lock(args["work_dir"]):
            descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            with os.fdopen(descriptor, "rb") as source:
                actual = source.read(4097)
    except FileNotFoundError:
        return {"matches": False, "detail": "object missing at this endpoint"}
    except OSError as exc:
        raise OpError("relay_unavailable", f"cannot read round-trip nonce: {exc}") from exc
    return {"matches": actual == expected, "detail": "matches" if actual == expected else "bytes differ"}


def relay_nonce_remove(args, ctx):
    args = _arguments(args, ("work_dir",))
    relay._validate_work_dir(args["work_dir"])
    try:
        with workdir.operation_lock(args["work_dir"]):
            try:
                os.unlink(os.path.join(args["work_dir"], "nonce"))
            except FileNotFoundError:
                pass
    except OSError as exc:
        raise OpError("relay_unavailable", f"cannot remove round-trip nonce: {exc}") from exc
    return {"removed": True}


def relay_object_path(args, ctx):
    args = _arguments(args, ("relay", "prefix", "name"))
    return {"path": relay.object_path(_resolved_relay(args["relay"], ctx), args["prefix"], args["name"])}


def relay_rclone(args, ctx):
    """Run an approved rclone command and return captured standard streams."""
    args = _arguments(args, ("relay", "arguments"))
    facts = relay.validate_relay(_resolved_relay(args["relay"], ctx))
    command = args["arguments"]
    if not isinstance(command, list) or not command or any(not isinstance(item, str) for item in command):
        raise OpError("config_invalid", "rclone arguments must be a nonempty list of strings")
    relay._validate_subcommand(command[0])
    relay._validate_overrides(command, "passthrough arguments")
    relay._check_config_file_and_rclone(facts)
    directory = tempfile.mkdtemp(prefix="hopcopy-rclone-")
    os.chmod(directory, 0o700)
    script = None
    try:
        script = relay._password_script(directory, facts, private_directory=True)
        payload = json.dumps(
            {
                "config": facts["config"],
                "remote": facts["remote"],
                "rclone": facts["rclone"],
                "args": facts["args"],
                "operation": command,
                "secrets": facts["secrets"],
                "credential_timeout": relay._credential_timeout(facts),
                "password_command": relay._password_command(sys.executable, script) if script else None,
                "credential_command": None if facts["credential"] is None else facts["credential"]["command"],
                "terminal": relay._SENSITIVE_TERMINAL_ENV,
            },
            separators=(",", ":"),
        )
        try:
            process = subprocess.run(
                [sys.executable, "-c", relay._RCLONE_LAUNCHER, payload],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                env=relay._clean_environment(),
                close_fds=True,
                check=False,
            )
        except OSError as exc:
            raise OpError("relay_unavailable", f"could not start rclone wrapper: {exc}") from exc
        return {
            "stdout": base64.b64encode(process.stdout).decode("ascii"),
            "stderr": base64.b64encode(process.stderr).decode("ascii"),
            "returncode": process.returncode,
        }
    finally:
        if script is not None:
            try:
                os.unlink(script)
            except OSError:
                pass
        import shutil

        shutil.rmtree(directory, ignore_errors=True)


OPS = {
    "relay_site_checks": relay_site_checks,
    "relay_nonce_write": relay_nonce_write,
    "relay_nonce_compare": relay_nonce_compare,
    "relay_nonce_remove": relay_nonce_remove,
    "relay_object_path": relay_object_path,
    "relay_rclone": relay_rclone,
}
