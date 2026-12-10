# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import argparse
import re
import shutil
from pathlib import Path

import pytest

from hopcopy.cli import build_parser
from hopcopy.common.config import load_config
from hopcopy.common.output import EXIT_CODES, ToolError
from hopcopy.common.sites import Key, MapOf, Table, load_site
from hopcopy.contract import ERROR_CLASSES
from hopcopy.settings import CONFIG_KEYS, SITE_TABLES

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
EXAMPLES = ROOT / "examples"


def _command_parsers(parser: argparse.ArgumentParser, prefix: tuple[str, ...] = ()):
    found = {}
    for action in parser._actions:
        if not isinstance(action, argparse._SubParsersAction):
            continue
        for name, child in action.choices.items():
            path = (*prefix, name)
            if child.get_default("handler") is not None:
                found[path] = child
            found.update(_command_parsers(child, path))
    return found


def _sections(text: str):
    matches = list(re.finditer(r"^## hopcopy (.+)$", text, re.MULTILINE))
    return {
        match.group(1).strip(): text[
            match.end() : matches[index + 1].start() if index + 1 < len(matches) else len(text)
        ]
        for index, match in enumerate(matches)
    }


def _options(parser: argparse.ArgumentParser):
    return {
        option
        for action in parser._actions
        for option in action.option_strings
        if option.startswith("--") and option != "--help"
    }


def test_command_headings_and_flags_match_parser():
    text = (DOCS / "commands.md").read_text(encoding="utf-8")
    sections = _sections(text)
    parsers = _command_parsers(build_parser())
    expected = {" ".join(path): parser for path, parser in parsers.items()}
    assert set(sections) == set(expected)

    for command, parser in expected.items():
        documented = set(re.findall(r"--[A-Za-z][A-Za-z0-9-]*", sections[command]))
        documented.discard("--")
        assert _options(parser) <= documented, f"undocumented parser flag in hopcopy {command}"
        assert documented & _options(parser) == _options(parser), f"unknown documented flag in hopcopy {command}"

    assert "--json" in text.split("## JSON envelope", maxsplit=1)[0]


def _site_schema_keys(schema, prefix=""):
    result = set()
    for name, node in schema.items():
        dotted = f"{prefix}.{name}" if prefix else name
        if isinstance(node, Key):
            result.add(dotted)
        elif isinstance(node, Table):
            result.update(_site_schema_keys(node.keys, dotted))
        elif isinstance(node, MapOf):
            result.update(_site_schema_keys({"*": node.table}, dotted))
    return result


def _documented_keys(text: str, start_heading: str, stop_heading: str):
    start = text.index(start_heading)
    end = text.index(stop_heading, start)
    section = text[start:end]
    keys = set()
    for line in section.splitlines():
        if not line.startswith("|") or "---" in line or "Table |" in line:
            continue
        cells = [cell.strip().strip("`") for cell in line.strip("|").split("|")]
        if len(cells) < 2:
            continue
        table, key = cells[0], cells[1]
        if table == "root":
            keys.add(key)
        elif table.startswith("[") and table.endswith("]"):
            prefix = table[1:-1].replace("<setting>", "*")
            if key.startswith("<"):
                key = "*"
            if prefix == "notes":
                keys.add("notes")
            else:
                keys.add(f"{prefix}.{key}")
    return keys


def test_site_and_config_keys_are_all_documented():
    site_document = (DOCS / "sites.md").read_text(encoding="utf-8")
    documented_site = _documented_keys(site_document, "## Site file", "## Workstation")
    expected_site = _site_schema_keys(
        {
            "schema": Key("int"),
            "site": Table(
                {
                    "key": Key("str"),
                    "title": Key("str"),
                    "user": Key("str"),
                    "hostnames": Key("str_list"),
                    "verified": Key("date"),
                }
            ),
            "ssh": Table(
                {
                    "alias": Key("str"),
                    "fresh_login": Key("bool"),
                    "login_shell": Key("bool"),
                    "python": Key("str"),
                }
            ),
            **SITE_TABLES,
        }
    )
    expected_site.add("notes")
    assert documented_site == expected_site

    config_documented = _documented_keys(site_document, "## Workstation", "## Endpoint setup")
    config_schema = {"alias": MapOf(Key("str")), **CONFIG_KEYS}
    assert config_documented == _site_schema_keys(config_schema)


def test_examples_load_with_declared_site_and_config_schemas(tmp_path):
    config_root = tmp_path / "config"
    config_dir = config_root / "hopcopy"
    sites_dir = config_dir / "sites"
    sites_dir.mkdir(parents=True)
    shutil.copyfile(EXAMPLES / "config.toml", config_dir / "config.toml")
    for source in sorted((EXAMPLES / "sites").glob("*.toml")):
        shutil.copyfile(source, sites_dir / source.name)

    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(config_root), "XDG_STATE_HOME": str(tmp_path / "state")}
    config = load_config(CONFIG_KEYS, env, site_tables=SITE_TABLES)
    assert config.aliases["workstation"] == "local"
    for source in sorted((EXAMPLES / "sites").glob("*.toml")):
        load_site(source.stem, SITE_TABLES, config=config)


def test_config_and_site_readers_refuse_unknown_keys(tmp_path):
    config_root = tmp_path / "config"
    config_dir = config_root / "hopcopy"
    sites_dir = config_dir / "sites"
    sites_dir.mkdir(parents=True)
    (config_dir / "config.toml").write_text("unexpected = true\n", encoding="utf-8")
    env = {"HOME": str(tmp_path), "XDG_CONFIG_HOME": str(config_root), "XDG_STATE_HOME": str(tmp_path / "state")}
    with pytest.raises(ToolError, match="unknown key unexpected"):
        load_config(CONFIG_KEYS, env, site_tables=SITE_TABLES)

    (config_dir / "config.toml").write_text("", encoding="utf-8")
    (sites_dir / "cluster1.toml").write_text(
        'schema = 1\n[site]\nkey = "cluster1"\nuser = "alice"\nhostnames = ["*.example.org"]\nunexpected = true\n',
        encoding="utf-8",
    )
    config = load_config(CONFIG_KEYS, env, site_tables=SITE_TABLES)
    with pytest.raises(ToolError, match="unknown key site.unexpected"):
        load_site("cluster1", SITE_TABLES, config=config)


def test_documented_exit_classes_and_error_codes_exist():
    guidance = (DOCS / "agent-guidance.md").read_text(encoding="utf-8")
    commands = (DOCS / "commands.md").read_text(encoding="utf-8")
    guidance_classes = set(re.findall(r"\| [^|]+ \| `([a-z]+)` \|", guidance))
    actual_classes = set(EXIT_CODES)
    assert guidance_classes == actual_classes

    error_codes = set(ERROR_CLASSES)
    table = commands.split("| Error code | Exit class |", maxsplit=1)[1].split("\n\n", maxsplit=1)[0]
    documented_errors = {}
    for line in table.splitlines():
        if not line.startswith("|") or "---" in line:
            continue
        cells = line.strip("|").split("|")
        codes = re.findall(r"`([a-z][a-z0-9_]+)`", cells[0])
        exit_class = re.search(r"`([a-z]+)`", cells[1])
        if exit_class is not None:
            documented_errors.update({code: exit_class.group(1) for code in codes})
    assert documented_errors == ERROR_CLASSES

    for line in commands.splitlines():
        match = re.search(
            r"(?:applicable )?declared (?:error codes?|errors?) (?:include|includes|:)(.*)", line, re.IGNORECASE
        )
        if match is None:
            continue
        named = set(re.findall(r"`([a-z][a-z0-9_]+)`", match.group(1)))
        assert named <= error_codes


def test_agent_guidance_package_copy_is_identical():
    assert (DOCS / "agent-guidance.md").read_bytes() == (ROOT / "src/hopcopy/agent-guidance.md").read_bytes()


def test_agent_skill_is_the_guidance_with_a_header():
    skill = (ROOT / "skills/hopcopy/SKILL.md").read_text(encoding="utf-8")
    match = re.fullmatch(r"---\nname: hopcopy\ndescription: ([^\n]+)\n---\n\n(.*)", skill, re.DOTALL)
    assert match is not None, "skills/hopcopy/SKILL.md needs a name and description header"
    assert len(match.group(1)) <= 1024
    assert match.group(2) == (DOCS / "agent-guidance.md").read_text(encoding="utf-8")


def test_readme_links_are_absolute():
    # The README is also the PyPI project description, where relative links do not resolve.
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    targets = re.findall(r"\]\(([^)\s]+)\)", readme) + re.findall(r"<(https?://[^>]+)>", readme)
    assert targets, "the README has no links"
    relative = [target for target in targets if not target.startswith("https://")]
    assert relative == [], f"relative links in README.md: {relative}"
