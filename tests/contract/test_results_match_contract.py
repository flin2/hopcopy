# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
from pathlib import Path

from hopcopy.contract import declaration, validate_event, validate_result


def check_recorded_envelopes(config):
    """Validate all captured results at session end, independent of test order."""
    base = config.option.basetemp
    if base is None:
        factory = getattr(config, "_tmp_path_factory", None)
        if factory is None:
            return [], 0, 0
        base = factory.getbasetemp()
    base = Path(base)
    if not base.exists():
        return [], 0, 0
    errors = []
    contract = declaration()
    known_errors = contract["errors"]
    contract_commands = contract["commands"]
    validated = 0
    ignored = 0
    expected_codes = {
        "failed": {1},
        "usage": {2},
        "refused": {3},
        "unreachable": {4},
        "unknown": {5},
        "incomplete": {6},
        "internal": {9},
        "interrupted": {130, 143},
    }
    for path in sorted(base.rglob("contract-results/*.json")):
        try:
            saved = json.loads(path.read_text(encoding="utf-8"))
            command = saved["command"]
            envelope = saved["envelope"]
            lines = saved.get("stdout_lines", [])
            if command in ("copy", "resume", "follow"):
                for line in lines:
                    validate_event(json.loads(line))
            else:
                for line in lines:
                    value = json.loads(line)
                    if isinstance(value, dict) and "event" in value:
                        raise ValueError(f"event line is not allowed for command {command}")
            if command not in contract_commands:
                ignored += 1
                continue
            validated += 1
            if envelope.get("schema") != 1 or type(envelope.get("ok")) is not bool:
                raise ValueError("invalid envelope schema or ok field")
            result = envelope.get("result")
            if result is not None:
                validate_result(command, result)
            if envelope["ok"]:
                if envelope.get("error") is not None or result is None:
                    raise ValueError("successful envelope must have a result and no error")
                if saved.get("exit") != 0:
                    raise ValueError("successful envelope did not exit 0")
            else:
                error = envelope.get("error")
                if not isinstance(error, dict) or error.get("code") not in known_errors:
                    raise ValueError(f"error code is not declared: {error!r}")
                exit_class = known_errors[error["code"]]
                if saved.get("exit") not in expected_codes[exit_class]:
                    raise ValueError(f"error {error['code']} has exit {saved.get('exit')}, expected {exit_class}")
        except (OSError, UnicodeError, json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            errors.append(f"{path}: {exc}")
    return errors, validated, ignored


def test_saved_command_envelopes_match_declaration(tmp_path):
    config = type("Config", (), {"option": type("Options", (), {"basetemp": tmp_path})()})()
    assert check_recorded_envelopes(config) == ([], 0, 0)


def test_non_contract_envelopes_are_counted_and_ignored(tmp_path):
    result_dir = tmp_path / "contract-results"
    result_dir.mkdir()
    (result_dir / "site-list.json").write_text(
        json.dumps(
            {
                "command": "site ls",
                "exit": 0,
                "envelope": {"schema": 1, "ok": True, "result": {"people_only": "free-form"}},
            }
        ),
        encoding="utf-8",
    )
    config = type("Config", (), {"option": type("Options", (), {"basetemp": tmp_path})()})()
    assert check_recorded_envelopes(config) == ([], 0, 1)


def test_progress_event_validation_rejects_missing_fields_and_wrong_types():
    value = {
        "schema": 1,
        "event": "pack",
        "attempt": "20261206T000000Z-0123456789ab",
        "phase": "created",
        "bytes_done": 1,
        "bytes_total": 2,
        "time": "2026-12-06T00:00:00Z",
    }
    validate_event(value)
    missing = dict(value)
    missing.pop("phase")
    wrong_type = dict(value, bytes_done="1")
    for invalid in (missing, wrong_type):
        try:
            validate_event(invalid)
        except ValueError:
            pass
        else:
            raise AssertionError("invalid progress event passed validation")


def test_event_line_from_another_command_fails(tmp_path):
    result_dir = tmp_path / "contract-results"
    result_dir.mkdir()
    event = {
        "schema": 1,
        "event": "phase",
        "attempt": "20261206T000000Z-0123456789ab",
        "phase": "created",
        "bytes_done": None,
        "bytes_total": None,
        "time": "2026-12-06T00:00:00Z",
    }
    path = result_dir / "other-command.json"
    path.write_text(
        json.dumps(
            {
                "command": "site ls",
                "exit": 0,
                "envelope": {"schema": 1, "ok": True, "result": {"people_only": "free-form"}},
                "stdout_lines": [json.dumps(event)],
            }
        ),
        encoding="utf-8",
    )
    config = type("Config", (), {"option": type("Options", (), {"basetemp": tmp_path})()})()
    errors, validated, ignored = check_recorded_envelopes(config)
    assert errors and "event line is not allowed" in errors[0]
    assert (validated, ignored) == (0, 0)
    path.unlink()
    result_dir.rmdir()
