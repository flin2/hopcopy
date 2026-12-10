# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Credential-safe rclone operations for one endpoint."""

import csv
import io
import json
import os
import pwd
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time

from . import workdir
from .server import OpError

_ATTEMPT = re.compile(r"^[0-9]{8}T[0-9]{6}Z-[0-9a-f]{8}$")
_WORK_DIR = re.compile(r"^([0-9]{8}T[0-9]{6}Z-[0-9a-f]{8})\.(sender|receiver)$")
_REMOTE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.+-]*$")
_SETTING = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_SENSITIVE_TERMINAL_ENV = (
    "GPG_TTY",
    "SSH_TTY",
    "TTY",
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "XAUTHORITY",
    "TMUX",
)
RESERVED_FLAGS = {
    "ask-password",
    "config",
    "config-file",
    "config-pass",
    "config-password",
    "config-password-command",
    "password",
    "password-command",
}
SENSITIVE_FLAG_TOKENS = {
    "pass",
    "password",
    "password2",
    "secret",
    "token",
    "credential",
    "credentials",
    "key",
    "pem",
    "cert",
    "auth",
    "bearer",
    "cookie",
    "sas",
    "account",
}


def _invalid(message):
    raise OpError("config_invalid", message)


def _safe_text(value, field):
    if not isinstance(value, str) or not value or "\x00" in value or "\n" in value or "\r" in value:
        _invalid(f"relay {field} must be a nonempty single-line string")
    return value


def _validate_relative_path(value, field):
    value = _safe_text(value, field)
    if value.startswith("/") or value.endswith("/") or "\\" in value or ":" in value:
        _invalid(f"relay {field} must be a relative path of safe components")
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        _invalid(f"relay {field} must not contain empty or escaping path components")
    return value


def _flag_name(argument):
    if not argument.startswith("-"):
        return None
    return argument.split("=", 1)[0].lstrip("-").lower().replace("_", "-")


def _validate_overrides(arguments, source):
    for argument in arguments:
        if not isinstance(argument, str) or not argument or "\x00" in argument:
            _invalid(f"relay {source} contains an invalid argument")
        name = _flag_name(argument)
        if name is None:
            continue
        if (
            name in RESERVED_FLAGS
            or name.startswith("config-")
            or name.startswith("password-")
            or name.startswith("ask-password-")
        ):
            _invalid(f"relay {source} cannot override rclone configuration or credential flags")
        if name == "dump" or name.startswith("dump-"):
            _invalid(f"relay {source} cannot enable rclone diagnostic dump output")
        tokens = name.split("-")
        if any(token in SENSITIVE_FLAG_TOKENS for token in tokens):
            _invalid(f"relay {source} cannot contain credential-bearing flags")
        if name.endswith("-file") and set(tokens[:-1]) & {"key", "cert", "account"}:
            _invalid(f"relay {source} cannot contain credential-bearing flags")


def _validate_subcommand(command):
    if command in {"config", "serve", "rc", "rcd"}:
        _invalid(
            f"relay does not allow rclone subcommand {command} because it exposes the configuration "
            "or serves remote access"
        )


def _validate_command(command, field):
    if not isinstance(command, list) or not command:
        _invalid(f"relay {field} must be a nonempty list of command strings")
    for item in command:
        _safe_text(item, field)
    return list(command)


def validate_relay(relay):
    """Validate the site-file relay table again on the endpoint."""
    if not isinstance(relay, dict):
        _invalid("relay facts must be a table")
    required = {"rclone", "config", "remote", "root"}
    if not required.issubset(relay):
        _invalid("relay facts are missing: {}".format(", ".join(sorted(required - set(relay)))))
    rclone = _safe_text(relay["rclone"], "rclone path")
    config = _safe_text(relay["config"], "configuration path")
    if not os.path.isabs(rclone):
        _invalid(f"relay rclone path must be absolute: {rclone}")
    if not os.path.isabs(config):
        _invalid(f"relay configuration path must be absolute: {config}")
    remote = _safe_text(relay["remote"], "remote name")
    if _REMOTE.fullmatch(remote) is None:
        _invalid("relay remote must be a plain rclone remote name without a colon")
    root = _validate_relative_path(relay["root"], "root")
    encrypted = relay.get("require_encrypted_config", False)
    if type(encrypted) is not bool:
        _invalid("relay require_encrypted_config must be a boolean")
    args = relay.get("args", [])
    if not isinstance(args, list):
        _invalid("relay args must be a list of strings")
    _validate_overrides(args, "args")
    if any(argument in {"config", "serve", "rc", "rcd"} for argument in args):
        _invalid("relay args cannot contain rclone config, serve, or remote-control subcommands")

    credential = relay.get("credential")
    if credential is not None:
        if not isinstance(credential, dict) or set(credential) != {"command", "timeout_seconds"}:
            _invalid("relay credential must contain command and timeout_seconds")
        credential = {
            "command": _validate_command(credential["command"], "credential command"),
            "timeout_seconds": credential["timeout_seconds"],
        }
        timeout = credential["timeout_seconds"]
        if type(timeout) is not int or timeout < 1:
            _invalid("relay credential timeout_seconds must be a positive integer")

    secrets_table = relay.get("secrets", {})
    if not isinstance(secrets_table, dict):
        _invalid("relay secrets must be a table")
    normalized_secrets = {}
    for setting, item in secrets_table.items():
        if not isinstance(setting, str) or _SETTING.fullmatch(setting) is None:
            _invalid("relay secrets keys must be safe rclone setting names")
        if not isinstance(item, dict) or set(item) != {"command", "obscure"}:
            _invalid(f"relay.secrets.{setting} must contain command and obscure")
        command = _validate_command(item["command"], "secrets command")
        if type(item["obscure"]) is not bool:
            _invalid(f"relay.secrets.{setting}.obscure must be a boolean")
        normalized_secrets[setting] = {"command": command, "obscure": item["obscure"]}

    if encrypted and credential is None:
        _invalid(
            f"relay configuration file {config} is required to be encrypted but no [relay] credential "
            "command is configured"
        )
    return {
        "rclone": rclone,
        "config": config,
        "remote": remote,
        "root": root,
        "require_encrypted_config": encrypted,
        "credential": credential,
        "secrets": normalized_secrets,
        "args": list(args),
    }


def _require_rclone(relay):
    path = relay["rclone"]
    if not os.path.isfile(path) or not os.access(path, os.X_OK):
        raise OpError("rclone_missing", f"rclone is not executable at {path}; install it or correct [relay].rclone")


def _check_config_file(relay):
    path = relay["config"]
    try:
        info = os.lstat(path)
    except OSError as exc:
        raise OpError(
            "config_invalid",
            f"rclone configuration file {path} is unavailable; create it and set its owner to this account "
            "with mode 600",
        ) from exc
    if not stat.S_ISREG(info.st_mode):
        _invalid(
            f"rclone configuration file {path} must be a regular, nonsymlink file; replace it with a file "
            "owned by this account and set mode 600"
        )
    if info.st_uid != os.geteuid():
        _invalid(f"rclone configuration file {path} must be owned by this account; correct its owner and set mode 600")
    if stat.S_IMODE(info.st_mode) != 0o600:
        _invalid(f"rclone configuration file {path} must have mode 600; run chmod 600 on it")
    if relay["require_encrypted_config"]:
        try:
            with open(path, "rb") as stream:
                lines = stream.read(4096).splitlines()[:8]
        except OSError:
            _invalid(f"rclone configuration file {path} cannot be read; correct its permissions and set mode 600")
        if not any(line.startswith(b"RCLONE_ENCRYPT_V0:") for line in lines):
            _invalid(f"rclone configuration file {path} is not encrypted; encrypt it with rclone config encryption set")


def _clean_environment():
    environment = os.environ.copy()
    for key in tuple(environment):
        if key.upper().startswith("RCLONE_") or key in _SENSITIVE_TERMINAL_ENV:
            environment.pop(key, None)
    return environment


def _kill_process_group(process):
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, AttributeError):
        try:
            process.kill()
        except OSError:
            pass


def _abort_after_timeout(process):
    _kill_process_group(process)
    for stream in (process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass
    try:
        process.wait(timeout=0.25)
    except (subprocess.TimeoutExpired, OSError):
        pass


_RCLONE_LAUNCHER = r"""
import json, os, signal, subprocess, sys, time, threading
spec = json.loads(sys.argv[1])
terminal = set(spec["terminal"])
for key in tuple(os.environ):
    if key.upper().startswith("RCLONE_") or key in terminal:
        os.environ.pop(key, None)
clean = os.environ.copy()
base = os.environ
base["RCLONE_CONFIG"] = spec["config"]
base["RCLONE_ASK_PASSWORD"] = "false"
def run(command, timeout, input_data=None, environment=None):
    started = time.monotonic()
    process = subprocess.Popen(command, stdin=subprocess.PIPE if input_data is not None else subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=environment or clean,
                               close_fds=True, start_new_session=True)
    try:
        output, _errors = process.communicate(input=input_data, timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, AttributeError):
            try: process.kill()
            except OSError: pass
        for stream in (process.stdout, process.stderr):
            if stream is not None:
                try: stream.close()
                except OSError: pass
        try: process.wait(timeout=0.25)
        except (subprocess.TimeoutExpired, OSError): pass
        raise TimeoutError(time.monotonic() - started)
    return process.returncode, output or b""
def fail(kind, detail=""):
    sys.stderr.write("HOPCOPY_RELAY_ERROR:{}:{}\n".format(kind, detail))
    raise SystemExit(90)
timeout = spec["credential_timeout"]
for setting, item in spec["secrets"].items():
    try:
        code, value = run(item["command"], timeout)
    except TimeoutError as exc:
        fail("credential_timeout", "{:.3f}".format(exc.args[0]))
    except OSError:
        fail("credential_unavailable")
    value = value.rstrip(b"\r\n")
    if code != 0 or not value or b"\n" in value or b"\r" in value:
        fail("credential_unavailable")
    if item["obscure"]:
        obscure_environment = clean.copy()
        obscure_environment["RCLONE_CONFIG"] = spec["config"]
        try:
            code, prepared = run([spec["rclone"]] + spec["args"] + ["obscure", "-"],
                                 30, value + b"\n", obscure_environment)
        except TimeoutError:
            fail("relay_unavailable", "rclone obscure timed out")
        except OSError:
            fail("relay_unavailable", "could not start rclone obscure")
        if code != 0:
            fail("relay_unavailable", "rclone obscure failed")
        try:
            prepared = prepared.decode("ascii").strip()
        except UnicodeDecodeError:
            fail("relay_unavailable", "rclone obscure returned an invalid value")
        if not prepared or "\n" in prepared or "\r" in prepared:
            fail("relay_unavailable", "rclone obscure returned an invalid value")
        prepared = prepared.encode("ascii").decode("ascii")
    else:
        try:
            prepared = value.decode("utf-8")
        except UnicodeDecodeError:
            fail("credential_unavailable")
    remote_name = spec["remote"].upper()
    setting_name = setting.upper().replace("-", "_")
    base["RCLONE_CONFIG_{}_{}".format(remote_name, setting_name)] = prepared
    del value, prepared
if spec["password_command"]:
    base["RCLONE_PASSWORD_COMMAND"] = spec["password_command"]
if spec["credential_command"] is not None:
    base["HOPCOPY_CREDENTIAL_COMMAND"] = json.dumps(spec["credential_command"])
    base["HOPCOPY_CREDENTIAL_TIMEOUT"] = str(timeout)
command = [spec["rclone"]] + spec["args"] + spec["operation"]
try:
    process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, env=base, close_fds=True)
    errors = bytearray()
    def forward_errors():
        for line in process.stderr:
            cleaned = line
            for key, value in base.items():
                if key.startswith("RCLONE_CONFIG_") and key != "RCLONE_CONFIG":
                    cleaned = cleaned.replace(value.encode("utf-8"), b"[redacted]")
            errors.extend(cleaned)
            sys.stderr.buffer.write(cleaned)
            sys.stderr.buffer.flush()
    reader = threading.Thread(target=forward_errors, daemon=True)
    reader.start()
    output = process.stdout.read()
    reader.join()
    process.wait()
except OSError as exc:
    fail("relay_unavailable", "could not start rclone: {}".format(exc))
for key, value in base.items():
    if key.startswith("RCLONE_CONFIG_") and key != "RCLONE_CONFIG":
        output = output.replace(value.encode("utf-8"), b"[redacted]")
sys.stdout.buffer.write(output)
if len(errors) > 2000:
    errors = errors[-2000:]
raise SystemExit(process.returncode)
"""


def _fix_credentials():
    return (
        "try hopcopy site unlock SITE; if the command works by hand, store the value where it reads it or correct "
        "[relay] credential or [relay.secrets]"
    )


def _credential_failure(command_name, timeout, elapsed=None, reason=None):
    if reason == "timeout":
        detail = {"timeout_seconds": timeout, "elapsed_seconds": elapsed}
        raise OpError(
            "credential_timeout",
            f"{command_name} exceeded {timeout} seconds (observed {elapsed:.3f} seconds); {_fix_credentials()}",
            detail,
        )
    suffix = f" (exit status {reason})" if isinstance(reason, int) else ""
    raise OpError("credential_unavailable", f"{command_name} failed or printed nothing{suffix}; {_fix_credentials()}")


def _credential_timeout(relay):
    return relay["credential"]["timeout_seconds"] if relay["credential"] is not None else 20


def _password_script(work_dir, relay, *, private_directory=False):
    credential = relay["credential"]
    if credential is None:
        return None
    if not private_directory:
        _validate_work_dir(work_dir)
    code = (
        "import json, os, signal, subprocess, sys\n"
        f"TERMINAL = {_SENSITIVE_TERMINAL_ENV!r}\n"
        "COMMAND = json.loads(os.environ.pop('HOPCOPY_CREDENTIAL_COMMAND'))\n"
        "TIMEOUT = float(os.environ.pop('HOPCOPY_CREDENTIAL_TIMEOUT'))\n"
        "for _key in tuple(os.environ):\n"
        "    if _key.upper().startswith('RCLONE_') or _key in TERMINAL:\n"
        "        os.environ.pop(_key, None)\n"
        "try:\n"
        "    _process = subprocess.Popen(COMMAND, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, "
        "stderr=subprocess.DEVNULL, close_fds=True, start_new_session=True, env=os.environ.copy())\n"
        "    try:\n"
        "        _output, _errors = _process.communicate(timeout=TIMEOUT)\n"
        "    except subprocess.TimeoutExpired:\n"
        "        try:\n"
        "            os.killpg(_process.pid, signal.SIGKILL)\n"
        "        except (ProcessLookupError, PermissionError, AttributeError):\n"
        "            try: _process.kill()\n"
        "            except OSError: pass\n"
        "        for _stream in (_process.stdout, _process.stderr):\n"
        "            if _stream is not None:\n"
        "                try: _stream.close()\n"
        "                except OSError: pass\n"
        "        try: _process.wait(timeout=0.25)\n"
        "        except (subprocess.TimeoutExpired, OSError): pass\n"
        "        raise SystemExit(124)\n"
        "    _value = _output.rstrip(b'\\r\\n')\n"
        "    if _process.returncode != 0 or not _value or b'\\n' in _value or b'\\r' in _value:\n"
        "        raise SystemExit(1)\n"
        "    sys.stdout.buffer.write(_value + b'\\n')\n"
        "    sys.stdout.buffer.flush()\n"
        "except (OSError, ValueError):\n"
        "    raise SystemExit(1)\n"
    )
    for _ in range(10):
        path = os.path.join(work_dir, ".credential-" + secrets.token_hex(8))
        try:
            descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o700)
        except FileExistsError:
            continue
        except OSError as exc:
            raise OpError(
                "relay_unavailable", "cannot create the one-use relay password script in the work directory"
            ) from exc
        try:
            os.fchmod(descriptor, 0o700)
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                descriptor = -1
                stream.write(code)
                stream.flush()
                os.fsync(stream.fileno())
        except OSError as exc:
            if descriptor >= 0:
                os.close(descriptor)
            try:
                os.unlink(path)
            except OSError:
                pass
            raise OpError("relay_unavailable", "cannot write the one-use relay password script") from exc
        return path
    raise OpError("relay_unavailable", "cannot allocate the one-use relay password script")


def _password_command(python, script):
    output = io.StringIO(newline="")
    writer = csv.writer(
        output,
        delimiter=" ",
        quotechar='"',
        doublequote=True,
        quoting=csv.QUOTE_MINIMAL,
        lineterminator="",
    )
    writer.writerow([python, script])
    return output.getvalue()


def _check_config_file_and_rclone(relay):
    _require_rclone(relay)
    _check_config_file(relay)


def _validate_work_dir(path):
    if not isinstance(path, str) or not path or "\x00" in path or not os.path.isabs(path):
        raise OpError("bad_request", "relay work directory must be an absolute path")
    if not os.path.isdir(path) or os.path.islink(path):
        raise OpError("bad_request", "relay work directory must be a real directory")
    basename = os.path.basename(os.path.normpath(path))
    match = _WORK_DIR.fullmatch(basename)
    if match is None or not workdir._marker_matches(path, match.group(1), match.group(2)):
        raise OpError("bad_request", "relay work directory must be owned by a HopCopy attempt")


def _check_password_command(work_dir, relay, *, private_directory=False):
    credential = relay["credential"]
    timeout = credential["timeout_seconds"]
    script = _password_script(work_dir, relay, private_directory=private_directory)
    environment = _clean_environment()
    environment["HOPCOPY_CREDENTIAL_COMMAND"] = json.dumps(credential["command"])
    environment["HOPCOPY_CREDENTIAL_TIMEOUT"] = str(timeout)
    started = time.monotonic()
    try:
        try:
            process = subprocess.Popen(
                [sys.executable, script],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                env=environment,
                close_fds=True,
                start_new_session=True,
            )
        except OSError:
            _credential_failure("[relay] credential command", timeout, time.monotonic() - started, "start")
        try:
            process.wait(timeout=timeout + 2)
        except subprocess.TimeoutExpired:
            elapsed = time.monotonic() - started
            _abort_after_timeout(process)
            _credential_failure("[relay] credential command", timeout, elapsed, "timeout")
        elapsed = time.monotonic() - started
        if process.returncode == 124:
            _credential_failure("[relay] credential command", timeout, elapsed, "timeout")
        if process.returncode != 0:
            _credential_failure("[relay] credential command", timeout, elapsed, process.returncode)
        return elapsed
    finally:
        environment.clear()
        try:
            os.unlink(script)
        except OSError:
            pass


def _trim_stderr(stderr, sensitive=()):
    if not stderr:
        return ""
    text = stderr.decode("utf-8", "replace").strip()
    for value in sorted((str(item) for item in sensitive if item), key=len, reverse=True):
        text = text.replace(value, "[redacted]")
    if len(text) > 2000:
        text = text[-2000:]
    return text


def _relay_error(stderr, sensitive=(), fallback="rclone command failed", returncode=None):
    diagnostic = _trim_stderr(stderr, sensitive)
    return OpError("relay_unavailable", diagnostic or fallback, {"returncode": returncode})


def _report_progress(progress, done, total):
    if progress is not None:
        try:
            progress(done, total)
        except BaseException:
            # The callback must never stop the thread draining rclone's stderr.
            pass


def _report_file_size(progress, local):
    if progress is not None:
        try:
            size = os.path.getsize(local)
        except OSError:
            return
        _report_progress(progress, size, size)


def _rclone_run(
    relay,
    work_dir,
    arguments,
    *,
    timeout=None,
    checkpoint=None,
    private_directory=False,
    stop_on_checkpoint=False,
    progress=None,
):
    _check_config_file_and_rclone(relay)
    if not arguments or not isinstance(arguments[0], str):
        raise OpError("bad_request", "relay operation requires an rclone subcommand")
    _validate_subcommand(arguments[0])
    script = _password_script(work_dir, relay, private_directory=private_directory)
    payload = json.dumps(
        {
            "config": relay["config"],
            "remote": relay["remote"],
            "rclone": relay["rclone"],
            "args": relay["args"],
            "operation": arguments,
            "secrets": relay["secrets"],
            "credential_timeout": _credential_timeout(relay),
            "password_command": _password_command(sys.executable, script) if script is not None else None,
            "credential_command": None if relay["credential"] is None else relay["credential"]["command"],
            "terminal": _SENSITIVE_TERMINAL_ENV,
        },
        separators=(",", ":"),
    )
    try:
        try:
            process = subprocess.Popen(
                [sys.executable, "-c", _RCLONE_LAUNCHER, payload],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=_clean_environment(),
                close_fds=True,
                start_new_session=True,
            )
        except OSError as exc:
            raise OpError("relay_unavailable", f"could not start rclone wrapper: {exc}") from exc
        stderr_chunks = []
        stdout_chunks = []

        def read_stdout():
            while True:
                block = process.stdout.read(65536)
                if not block:
                    return
                stdout_chunks.append(block)

        def read_stderr():
            for line in iter(process.stderr.readline, b""):
                stderr_chunks.append(line)
                if checkpoint is None and progress is None:
                    continue
                try:
                    entry = json.loads(line.decode("utf-8"))
                    stats = entry.get("stats", {})
                    moved = stats.get("bytes")
                    total = stats.get("totalBytes")
                    # Completion is reported from the file size after rclone succeeds.
                    if type(moved) is int and type(total) is int and 0 <= moved < total:
                        _report_progress(progress, moved, total)
                        if checkpoint is not None and moved > 0:
                            if stop_on_checkpoint:
                                _kill_process_group(process)
                            checkpoint(moved, total)
                except (UnicodeError, ValueError, AttributeError):
                    continue

        output_reader = threading.Thread(target=read_stdout, daemon=True)
        progress_reader = threading.Thread(target=read_stderr, daemon=True)
        output_reader.start()
        progress_reader.start()
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _abort_after_timeout(process)
            raise OpError("relay_unavailable", "rclone command timed out") from None
        finally:
            output_reader.join()
            progress_reader.join()
        output = b"".join(stdout_chunks)
        stderr = b"".join(stderr_chunks)[-2000:]
        if process.returncode == 90 and stderr.startswith(b"HOPCOPY_RELAY_ERROR:"):
            marker = stderr.decode("utf-8", "replace").strip().split(":", 2)
            kind = marker[1] if len(marker) > 1 else "relay_unavailable"
            detail = marker[2] if len(marker) > 2 else ""
            if kind == "credential_timeout":
                try:
                    elapsed = float(detail)
                except ValueError:
                    elapsed = _credential_timeout(relay)
                _credential_failure("relay credential command", _credential_timeout(relay), elapsed, "timeout")
            if kind == "credential_unavailable":
                _credential_failure("relay secret command", _credential_timeout(relay), reason="unavailable")
            if kind == "relay_unavailable":
                raise OpError("relay_unavailable", detail or "rclone credential setup failed")
        if process.returncode != 0:
            raise _relay_error(stderr, returncode=process.returncode)
        return output
    finally:
        if script is not None:
            try:
                os.unlink(script)
            except FileNotFoundError:
                pass
            except OSError:
                pass


def credential_check(relay, work_dir=None):
    """Check rclone, config, credentials, and configured remote in the required order."""
    relay = validate_relay(relay)
    started = time.monotonic()
    _check_config_file_and_rclone(relay)
    work_dir = tempfile.mkdtemp(prefix="hopcopy-check-")
    os.chmod(work_dir, 0o700)
    try:
        if relay["credential"] is not None:
            _check_password_command(work_dir, relay, private_directory=True)
        try:
            output = _rclone_run(
                relay,
                work_dir,
                ["listremotes"],
                timeout=_credential_timeout(relay) + 5,
                private_directory=True,
            )
        except OpError as exc:
            if exc.code == "relay_unavailable":
                message = f"rclone could not read the configured credentials; {_fix_credentials()}"
                if exc.message:
                    message += ": " + exc.message
                raise OpError("credential_unavailable", message) from exc
            raise
    finally:
        import shutil

        shutil.rmtree(work_dir, ignore_errors=True)
    remotes = {line.strip().rstrip(":") for line in output.decode("utf-8", "replace").splitlines()}
    if relay["remote"] not in remotes:
        raise OpError(
            "remote_missing",
            f"remote {relay['remote']} is absent from the rclone configuration; run hopcopy site setup SITE",
        )
    return {"ok": True, "elapsed_seconds": time.monotonic() - started}


def object_path(relay, prefix, name):
    """Compute one frozen relay object path from endpoint-local relay facts."""
    relay = validate_relay(relay)
    if not isinstance(prefix, str):
        _invalid("relay object prefix must be an attempt ID or check-<ID>")
    attempt = prefix[6:] if prefix.startswith("check-") else prefix
    if _ATTEMPT.fullmatch(attempt) is None or prefix not in (attempt, "check-" + attempt):
        _invalid("relay object prefix must be an attempt ID or check-<ID>")
    if name not in ("payload", "nonce"):
        _invalid("relay object name must be payload or nonce")
    return "{}:{}/{}/{}".format(relay["remote"], relay["root"], prefix, name)


def _local_path(work_dir, local, *, require_file):
    _validate_work_dir(work_dir)
    if not isinstance(local, str) or not local or "\x00" in local:
        raise OpError("bad_request", "relay local path must be a nonempty path")
    base = os.path.realpath(work_dir)
    path = os.path.realpath(local)
    try:
        if os.path.commonpath((base, path)) != base or path == base:
            raise ValueError
    except ValueError as exc:
        raise OpError("bad_request", "relay local path must be inside the work directory") from exc
    if require_file:
        try:
            info = os.lstat(local)
        except OSError as exc:
            raise OpError(
                "bad_request", "relay upload local path must be an existing regular file inside the work directory"
            ) from exc
        if not stat.S_ISREG(info.st_mode):
            raise OpError(
                "bad_request", "relay upload local path must be an existing regular file inside the work directory"
            )
    elif os.path.lexists(local) and not stat.S_ISREG(os.lstat(local).st_mode):
        raise OpError("bad_request", "relay download local path must be a regular file path inside the work directory")
    return path


def upload(relay, work_dir, prefix, name, local, checkpoint=None, stop_on_checkpoint=False, progress=None):
    relay = validate_relay(relay)
    remote_path = object_path(relay, prefix, name)
    local = _local_path(work_dir, local, require_file=True)
    _rclone_run(
        relay,
        work_dir,
        [
            "--stats",
            "100ms",
            "--stats-log-level",
            "INFO",
            "--log-level",
            "INFO",
            "--use-json-log",
            "copyto",
            local,
            remote_path,
        ],
        checkpoint=checkpoint,
        stop_on_checkpoint=stop_on_checkpoint,
        progress=progress,
    )
    _report_file_size(progress, local)
    return {"outcome": "uploaded"}


def download(relay, work_dir, prefix, name, local, checkpoint=None, stop_on_checkpoint=False, progress=None):
    relay = validate_relay(relay)
    remote_path = object_path(relay, prefix, name)
    local = _local_path(work_dir, local, require_file=False)
    _rclone_run(
        relay,
        work_dir,
        [
            "--stats",
            "100ms",
            "--stats-log-level",
            "INFO",
            "--log-level",
            "INFO",
            "--use-json-log",
            "copyto",
            remote_path,
            local,
        ],
        checkpoint=checkpoint,
        stop_on_checkpoint=stop_on_checkpoint,
        progress=progress,
    )
    _report_file_size(progress, local)
    return {"outcome": "downloaded"}


def delete(relay, work_dir, prefix, name):
    relay = validate_relay(relay)
    _validate_work_dir(work_dir)
    remote_path = object_path(relay, prefix, name)
    try:
        _rclone_run(relay, work_dir, ["deletefile", remote_path])
    except OpError as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        if exc.code == "relay_unavailable" and detail.get("returncode") in (3, 4):
            return {"outcome": "removed", "already_gone": True}
        raise
    return {"outcome": "removed", "already_gone": False}


def stat_object(relay, work_dir, prefix, name):
    """Observe one owned relay object without changing it."""
    relay = validate_relay(relay)
    _validate_work_dir(work_dir)
    remote_path = object_path(relay, prefix, name)
    try:
        _rclone_run(relay, work_dir, ["lsjson", "--stat", remote_path])
    except OpError as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        if exc.code == "relay_unavailable" and detail.get("returncode") in (3, 4):
            return {"present": False}
        raise
    return {"present": True}


def prune(relay, work_dir, prefix):
    relay = validate_relay(relay)
    _validate_work_dir(work_dir)
    attempt = prefix[6:] if isinstance(prefix, str) and prefix.startswith("check-") else prefix
    if (
        not isinstance(prefix, str)
        or _ATTEMPT.fullmatch(attempt or "") is None
        or prefix not in (attempt, "check-" + attempt)
    ):
        _invalid("relay object prefix must be an attempt ID or check-<ID>")
    target = "{}:{}/{}".format(relay["remote"], relay["root"], prefix)
    try:
        output = _rclone_run(relay, work_dir, ["lsf", "--recursive", "--files-only", target])
    except OpError as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        if exc.code == "relay_unavailable" and detail.get("returncode") == 3:
            return {"outcome": "removed"}
        raise
    if output.strip():
        return {"outcome": "kept", "reason": "not_empty"}
    try:
        _rclone_run(relay, work_dir, ["rmdirs", target])
    except OpError as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        if exc.code != "relay_unavailable" or detail.get("returncode") != 3:
            raise
    return {"outcome": "removed"}


def site_setup_interactive(relay_facts, operation):
    """Run one interactive rclone setup operation on this endpoint."""
    account = pwd.getpwuid(os.getuid())
    home = workdir.endpoint_home(account)
    for name in ("rclone", "config"):
        path, error = workdir.resolve_path(relay_facts.get(name), home, account.pw_name)
        if error is not None:
            _invalid(f"relay {name} path cannot be resolved: {error}")
        relay_facts[name] = path
    relay = validate_relay(relay_facts)
    _require_rclone(relay)

    if os.path.lexists(relay["config"]):
        _check_config_file({**relay, "require_encrypted_config": False})
    encrypted = False
    try:
        with open(relay["config"], "rb") as stream:
            encrypted = any(line.startswith(b"RCLONE_ENCRYPT_V0:") for line in stream.read(4096).splitlines()[:8])
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise OpError("config_invalid", f"cannot inspect rclone configuration file: {exc}") from exc

    environment = _clean_environment()
    if operation == "config":
        directory = None
        script = None
        try:
            command = [relay["rclone"], "--config", relay["config"]]
            if encrypted and relay["credential"] is not None:
                try:
                    directory = tempfile.mkdtemp(prefix="hopcopy-setup-")
                    os.chmod(directory, 0o700)
                except OSError as exc:
                    raise OpError("relay_unavailable", "cannot create the private relay setup directory") from exc
                script = _password_script(directory, relay, private_directory=True)
                environment["HOPCOPY_CREDENTIAL_COMMAND"] = json.dumps(relay["credential"]["command"])
                environment["HOPCOPY_CREDENTIAL_TIMEOUT"] = str(relay["credential"]["timeout_seconds"])
                command.extend(
                    [
                        "--password-command",
                        _password_command(sys.executable, script),
                        "--ask-password=false",
                    ]
                )
            command.extend(relay["args"])
            command.append("config")
            process = subprocess.run(command, env=environment, check=False)
            return process.returncode if process.returncode >= 0 else 128 - process.returncode
        except OSError as exc:
            raise OpError("rclone_missing", f"could not start rclone: {exc}") from exc
        finally:
            if script is not None:
                try:
                    os.unlink(script)
                except OSError:
                    pass
            if directory is not None:
                import shutil

                shutil.rmtree(directory, ignore_errors=True)

    if operation != "encryption":
        raise OpError("bad_request", "unknown interactive relay setup operation")
    if encrypted:
        return 0

    try:
        version = subprocess.run(
            [relay["rclone"], "version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors="replace",
            env=environment,
            check=False,
        )
    except OSError as exc:
        raise OpError("rclone_missing", f"could not read rclone version: {exc}") from exc
    match = re.search(r"\brclone\s+v?(\d+)\.(\d+)(?:\.(\d+))?", version.stdout)
    if version.returncode != 0 or match is None or (int(match[1]), int(match[2])) < (1, 68):
        print(
            "site setup: encrypting the configuration requires rclone 1.68 or newer; "
            "manually run rclone config encryption set after upgrading",
            file=sys.stderr,
            flush=True,
        )
        return 78
    command = [relay["rclone"], "--config", relay["config"], *relay["args"], "config", "encryption", "set"]
    try:
        process = subprocess.run(command, env=environment, check=False)
        return process.returncode if process.returncode >= 0 else 128 - process.returncode
    except OSError as exc:
        raise OpError("rclone_missing", f"could not start rclone: {exc}") from exc
