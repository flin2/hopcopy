# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import ast
import copy
import json
import subprocess
from pathlib import Path

import pytest

from hopcopy.cli import build_parser
from hopcopy.common.session import ENDPOINT_ERROR_ALIASES
from hopcopy.contract import assert_compatible, declaration, validate_result

ROOT = Path(__file__).resolve().parents[2]
SNAPSHOT = Path(__file__).with_name("caller_contract.json")


def _read_snapshot(path=SNAPSHOT):
    return json.loads(path.read_text(encoding="utf-8"))


def _parser_for(command):
    parser = build_parser()
    root = next(action for action in parser._actions if isinstance(getattr(action, "choices", None), dict))
    first, *rest = command.split()
    child = root.choices[first]
    for part in rest:
        nested = next(action for action in child._actions if isinstance(getattr(action, "choices", None), dict))
        child = nested.choices[part]
    return child


def _parser_flags(parser):
    return sorted(
        option
        for action in parser._actions
        for option in action.option_strings
        if option.startswith("--") and option != "--help"
    )


def _rename_field(contract):
    fields = contract["commands"]["version"]["result"]
    fields["package_name"] = fields.pop("package_version")


def _rename_nested_receipt_field(contract):
    actor_fields = contract["commands"]["receipt --files"]["result"]["receipt"]["fields"]["origin"]["fields"]
    actor_fields["workstation_name"] = actor_fields.pop("workstation")


PEOPLE_ONLY_ERROR_CODE_EXCLUSIONS = {"unlock_failed", "rclone_failed"}


def _literal_error_codes():
    codes = set()
    table_names = {"SESSION_ERRORS", "ERROR_CLASSES"}
    for path in (ROOT / "src" / "hopcopy").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                function = node.func
                name = (
                    function.id
                    if isinstance(function, ast.Name)
                    else function.attr
                    if isinstance(function, ast.Attribute)
                    else None
                )
                if name in {"ToolError", "OpError"}:
                    code = (
                        node.args[0]
                        if node.args
                        else next((keyword.value for keyword in node.keywords if keyword.arg == "code"), None)
                    )
                    if isinstance(code, ast.Constant) and isinstance(code.value, str):
                        codes.add(code.value)
            if path.parent.name == "endpoint" and isinstance(node, ast.Dict):
                for key, value in zip(node.keys, node.values, strict=True):
                    if isinstance(key, ast.Constant) and key.value == "code":
                        if isinstance(value, ast.Constant) and isinstance(value.value, str):
                            codes.add(value.value)
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if any(isinstance(target, ast.Name) and target.id in table_names for target in targets):
                    try:
                        table = ast.literal_eval(node.value)
                    except (TypeError, ValueError):
                        continue
                    if isinstance(table, dict):
                        codes.update(key for key in table if isinstance(key, str))
    return codes


def test_declaration_matches_checked_in_snapshot():
    assert declaration() == _read_snapshot()


def test_declared_flags_match_the_real_argument_parser():
    for command, details in declaration()["commands"].items():
        parser_command = command.removesuffix(" --plan").removesuffix(" --files")
        assert sorted(details["flags"]) == _parser_flags(_parser_for(parser_command)), command


def test_renaming_a_result_field_in_the_declaration_alone_fails():
    current = declaration()
    _rename_field(current)
    with pytest.raises(AssertionError, match="result field"):
        assert_compatible(current, _read_snapshot())


def test_renaming_a_field_and_snapshot_still_fails_against_tag_fixture():
    tagged_fixture = _read_snapshot()
    current = copy.deepcopy(tagged_fixture)
    renamed_snapshot = copy.deepcopy(tagged_fixture)
    _rename_field(current)
    _rename_field(renamed_snapshot)
    with pytest.raises(AssertionError, match="result field"):
        assert_compatible(current, tagged_fixture)
    assert current == renamed_snapshot


def test_renaming_a_nested_field_in_the_declaration_alone_fails():
    current = declaration()
    _rename_nested_receipt_field(current)
    with pytest.raises(AssertionError, match="workstation"):
        assert_compatible(current, _read_snapshot())


def test_renaming_a_nested_field_and_snapshot_fails_against_tag_fixture():
    tagged_fixture = _read_snapshot()
    current = copy.deepcopy(tagged_fixture)
    renamed_snapshot = copy.deepcopy(tagged_fixture)
    _rename_nested_receipt_field(current)
    _rename_nested_receipt_field(renamed_snapshot)
    with pytest.raises(AssertionError, match="workstation"):
        assert_compatible(current, tagged_fixture)
    assert current == renamed_snapshot


def test_renaming_an_event_field_and_snapshot_fails_against_tag_fixture():
    tagged_fixture = _read_snapshot()
    current = declaration()
    renamed_snapshot = copy.deepcopy(tagged_fixture)
    for contract in (current, renamed_snapshot):
        fields = contract["events"]["progress"]["schema"]["fields"]
        fields["total_bytes"] = fields.pop("bytes_total")
    assert current == renamed_snapshot
    with pytest.raises(AssertionError, match="bytes_total"):
        assert_compatible(current, tagged_fixture)


def test_removing_an_event_value_fails_against_tag_fixture():
    current = declaration()
    current["events"]["progress"]["values"].remove("transfer")
    with pytest.raises(AssertionError, match="transfer"):
        assert_compatible(current, _read_snapshot())


def test_removing_an_mcp_tool_fails_against_tag_fixture():
    tagged_fixture = declaration()
    current = copy.deepcopy(tagged_fixture)
    current["mcp_tools"].pop("get_transfer")
    with pytest.raises(AssertionError, match="MCP tools removed"):
        assert_compatible(current, tagged_fixture)


def test_changing_an_mcp_tool_hint_fails_against_tag_fixture():
    tagged_fixture = _read_snapshot()
    current = copy.deepcopy(tagged_fixture)
    hints = current["mcp_tools"]["cleanup_transfer"]["annotations"]
    hints["destructiveHint"] = not hints["destructiveHint"]
    with pytest.raises(AssertionError, match="cleanup_transfer.*annotations"):
        assert_compatible(current, tagged_fixture)


def test_removing_an_mcp_input_property_fails_against_tag_fixture():
    tagged_fixture = declaration()
    current = copy.deepcopy(tagged_fixture)
    current["mcp_tools"]["start_transfer"]["inputSchema"]["properties"].pop("request_id")
    with pytest.raises(AssertionError, match="request_id"):
        assert_compatible(current, tagged_fixture)


def test_making_an_optional_mcp_input_required_fails_against_tag_fixture():
    tagged_fixture = declaration()
    current = copy.deepcopy(tagged_fixture)
    current["mcp_tools"]["start_transfer"]["inputSchema"]["required"].append("actor")
    with pytest.raises(AssertionError, match="actor"):
        assert_compatible(current, tagged_fixture)


@pytest.mark.parametrize("values", [["refuse"], ["refuse", "same", "versioned"]])
def test_mcp_input_enum_values_are_additive(values):
    tagged_fixture = declaration()
    current = copy.deepcopy(tagged_fixture)
    current["mcp_tools"]["start_transfer"]["inputSchema"]["properties"]["if_exists"]["enum"] = values
    if "same" in values:
        assert_compatible(current, tagged_fixture)
    else:
        with pytest.raises(AssertionError, match=r"if_exists.*same"):
            assert_compatible(current, tagged_fixture)


@pytest.mark.parametrize("values", [["direct"], ["direct", "relay", "future"]])
def test_result_enum_values_are_additive(values):
    tagged_fixture = declaration()
    tagged_fixture["commands"]["copy"]["result"]["route"] = {"type": "string", "enum": ["direct", "relay"]}
    current = copy.deepcopy(tagged_fixture)
    current["commands"]["copy"]["result"]["route"]["enum"] = values
    if "relay" in values:
        assert_compatible(current, tagged_fixture)
    else:
        with pytest.raises(AssertionError, match=r"route.*relay"):
            assert_compatible(current, tagged_fixture)


def test_result_validation_checks_nested_receipt_and_tagged_file_types():
    actor = {
        "kind": "agent",
        "login": "alice",
        "host": "workstation1",
        "tool": "hopcopy",
        "session": "s1",
        "model": "codex",
    }
    receipt = {
        "schema": 1,
        "attempt": "20261205T120000Z-0123abcd",
        "origin": {"workstation": "workstation1", "actor": actor},
        "source": {"site": "workstation", "path": "/src", "account": "alice", "host": "host1"},
        "destination": {"site": "cluster1", "path": "/dest", "account": "alice", "host": "host2"},
        "manifest_sha256": "0" * 64,
        "file_count": 1,
        "byte_count": 0,
        "verified_at": "2026-12-06T12:00:00Z",
        "read_only": False,
    }
    result = {
        "receipt": receipt,
        "files": [{"path": ".", "type": "file", "mode": 0o644, "size": 0, "sha256": "0" * 64}],
    }
    validate_result("receipt --files", result)
    result["receipt"]["origin"]["actor"]["session"] = 5
    with pytest.raises(ValueError, match="origin.actor.session"):
        validate_result("receipt --files", result)
    result["receipt"]["origin"]["actor"]["session"] = "s1"
    result["files"][0]["size"] = "0"
    with pytest.raises(ValueError, match=r"files\[0\].size"):
        validate_result("receipt --files", result)


def test_all_source_error_codes_are_declared_or_people_only():
    codes = {ENDPOINT_ERROR_ALIASES.get(code, code) for code in _literal_error_codes()}
    undeclared = codes - set(declaration()["errors"]) - PEOPLE_ONLY_ERROR_CODE_EXCLUSIONS
    assert not undeclared, f"undeclared error code(s): {sorted(undeclared)}"


def test_current_contract_keeps_every_item_from_newest_current_version_tag():
    git_root = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=ROOT, capture_output=True, text=True, check=False
    )
    if git_root.returncode:
        pytest.skip("not running inside a Git checkout")
    tags = subprocess.run(
        ["git", "tag", "--list", f"contract-{declaration()['contract_version']}-*"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if tags.returncode or not tags.stdout.splitlines():
        pytest.skip("no accepted contract tag for the current version")
    candidates = []
    for tag in tags.stdout.splitlines():
        timestamp = subprocess.run(
            ["git", "log", "-1", "--format=%ct", tag], cwd=ROOT, capture_output=True, text=True, check=False
        )
        if timestamp.returncode == 0:
            candidates.append((int(timestamp.stdout.strip()), tag))
    if not candidates:
        pytest.skip("accepted contract tags could not be read")
    latest = max(candidates)[1]
    tagged = subprocess.run(
        ["git", "show", f"{latest}:tests/contract/caller_contract.json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert tagged.returncode == 0, tagged.stderr
    assert_compatible(declaration(), json.loads(tagged.stdout))
