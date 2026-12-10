# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import json
from pathlib import Path

import pytest

from hopcopy.cli import main
from hopcopy.common.config import Setting, config_dir, effective_alias, load_config, resolve, state_dir
from hopcopy.common.output import ToolError
from hopcopy.common.sites import ABSENT, _site_schema, load_site
from hopcopy.settings import CONFIG_KEYS, SITE_TABLES


@pytest.fixture(autouse=True)
def isolated_user_config(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))


def _config():
    return load_config(CONFIG_KEYS, site_tables=SITE_TABLES)


def _site_dir() -> Path:
    directory = config_dir() / "sites"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _minimal_site(key: str = "cluster1", extra: str = "") -> str:
    return f'''schema = 1

[site]
key = "{key}"
user = "alice"
hostnames = ["login*.example.edu"]
{extra}'''


def _sample_site() -> Path:
    path = _site_dir() / "cluster1.toml"
    fixture = Path(__file__).parent / "fixtures" / "site_sample.toml"
    path.write_text(fixture.read_text(encoding="utf-8"), encoding="utf-8")
    return path


def test_sample_site_values_defaults_and_sources():
    path = _sample_site()
    site = load_site("cluster1", SITE_TABLES, config=_config())

    assert site.path == path
    assert site.site == {
        "key": "cluster1",
        "title": "Example University HPC",
        "user": "alice",
        "hostnames": ["login*.cluster1.example.edu"],
        "verified": "2026-12-05",
    }
    assert site.ssh == {
        "alias": "cluster1",
        "fresh_login": False,
        "login_shell": False,
        "python": "/usr/bin/python3",
    }
    assert site.tables["work"] == {
        "parents": ["/scratch/$USER/transfer-work", "$HOME/.cache/hopcopy-work"],
        "synced_roots": [],
    }
    assert site.tables["route"] == {"direct": "small", "direct_max_bytes": 1048576, "fallback": "evidence"}
    assert site.tables["relay"] == {
        "rclone": "/usr/bin/rclone",
        "config": "$HOME/.config/rclone/rclone.conf",
        "remote": "relay-remote",
        "root": "relay",
        "require_encrypted_config": True,
        "credential": {"command": ["pass", "show", "rclone/config"], "timeout_seconds": 20},
        "unlock_command": ABSENT,
        "args": [],
        "secrets": {},
    }
    assert site.sources["site.title"] == "site file"
    assert site.sources["ssh.fresh_login"] == "default"
    assert site.sources["work.parents"] == "site file"
    assert site.sources["relay.args"] == "default"
    assert site.sources["relay.credential.command"] == "site file"


def test_optional_tables_and_absent_relay_use_defaults():
    _site_dir().joinpath("cluster1.toml").write_text(_minimal_site(), encoding="utf-8")
    site = load_site("cluster1", SITE_TABLES, config=_config())

    assert site.site["title"] == ""
    assert site.site["verified"] is ABSENT
    assert site.ssh == {"alias": "cluster1", "fresh_login": False, "login_shell": False, "python": "python3"}
    assert site.tables == {
        "work": {"parents": [], "synced_roots": []},
        "route": {"direct": "small", "direct_max_bytes": 1048576, "fallback": "evidence"},
    }
    assert site.sources["ssh.alias"] == "default"
    assert site.sources["route.direct"] == "default"
    assert site.sources["relay"] == "default"


@pytest.mark.parametrize(
    ("text", "key_part"),
    [
        (_minimal_site(extra='\n[ssh]\npyton = "python3"\n'), "ssh.pyton"),
        (_minimal_site(extra="\n[unknown]\nvalue = true\n"), "unknown key unknown"),
        (_minimal_site(extra='\n[route]\ndirect_max_bytes = "1M"\n'), "route.direct_max_bytes"),
        (_minimal_site(extra='\n[route]\ndirect = "sometimes"\n'), "route.direct must be one of"),
        ('schema = 1\n\n[site]\nkey = "cluster1"\nhostnames = ["*"]\n', "site.user"),
        (_minimal_site().replace("schema = 1", "schema = 2"), "schema must equal 1"),
        (_minimal_site(key="different"), "site.key must equal cluster1"),
        (_minimal_site(extra='\n[relay]\nrclone = "rclone"\nconfig = "config"\nroot = "relay"\n'), "relay.remote"),
        (_minimal_site(extra="\n[route]\ndirect_max_bytes = true\n"), "route.direct_max_bytes"),
    ],
)
def test_invalid_site_files_are_usage_errors(tmp_path, text, key_part):
    path = _site_dir() / "cluster1.toml"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(ToolError) as caught:
        load_site("cluster1", SITE_TABLES, config=_config())

    assert caught.value.code == "config_invalid"
    assert caught.value.exit_class == "usage"
    assert "cluster1.toml" in caught.value.message
    assert key_part in caught.value.message
    assert caught.value.fix == str(path)


def test_validation_reports_the_earliest_file_error():
    text = _minimal_site().replace("schema = 1", "schema = 2") + '\n[ssh]\npyton = "python3"\n'
    _site_dir().joinpath("cluster1.toml").write_text(text, encoding="utf-8")

    with pytest.raises(ToolError) as caught:
        load_site("cluster1", SITE_TABLES, config=_config())

    assert "schema must equal 1" in caught.value.message


def test_notes_are_accepted_and_not_loaded():
    text = _minimal_site(extra='\n[notes]\nanything = [1, "two", {nested = true}]\n')
    _site_dir().joinpath("cluster1.toml").write_text(text, encoding="utf-8")

    site = load_site("cluster1", SITE_TABLES, config=_config())

    assert "notes" not in site.site
    assert "notes" not in site.tables


def test_relay_secrets_and_inline_credential_tables_load():
    text = _minimal_site(
        extra="""
[relay]
rclone = "rclone"
config = "$HOME/rclone.conf"
remote = "remote"
root = "root"
credential = { command = ["pass", "show", "config"], timeout_seconds = 15 }

[relay.secrets]
password = { command = ["pass", "show", "password"] }
salt = { command = ["pass", "show", "salt"], obscure = true }
"""
    )
    _site_dir().joinpath("cluster1.toml").write_text(text, encoding="utf-8")

    site = load_site("cluster1", SITE_TABLES, config=_config())

    assert site.tables["relay"]["credential"] == {"command": ["pass", "show", "config"], "timeout_seconds": 15}
    assert site.tables["relay"]["secrets"] == {
        "password": {"command": ["pass", "show", "password"], "obscure": False},
        "salt": {"command": ["pass", "show", "salt"], "obscure": True},
    }
    assert site.sources["relay.secrets.password.obscure"] == "default"


def test_paths_are_kept_unexpanded():
    text = _minimal_site(extra='\n[work]\nparents = ["$HOME/$USER/work"]\n')
    _site_dir().joinpath("cluster1.toml").write_text(text, encoding="utf-8")

    site = load_site("cluster1", SITE_TABLES, config=_config())

    assert site.tables["work"]["parents"] == ["$HOME/$USER/work"]


def test_site_and_ssh_keys_match_conventions():
    conventions_path = Path(__file__).parent / "conventions" / "conventions.json"
    conventions = json.loads(conventions_path.read_text(encoding="utf-8"))
    assert list(SITE_TABLES) == ["work", "route", "relay"]
    schema = _site_schema("x", SITE_TABLES)
    assert list(schema["site"].keys) == conventions["site_keys"]["site"]
    assert list(schema["ssh"].keys) == conventions["site_keys"]["ssh"]


def test_config_load_sources_aliases_and_show(capsys):
    directory = config_dir()
    directory.mkdir(parents=True)
    (directory / "config.toml").write_text(
        """confirm_above_bytes = 500

[alias]
cluster1 = "cluster1-gw"
workstation = "local"

[history]
log_days = 7

[guard]
sites = ["cluster1"]
""",
        encoding="utf-8",
    )
    config = _config()

    assert config.aliases == {"cluster1": "cluster1-gw", "workstation": "local"}
    assert config.settings["confirm_above_bytes"] == Setting(500, "config.toml")
    assert config.settings["history.log_days"] == Setting(7, "config.toml")
    assert config.settings["guard.sites"] == Setting(["cluster1"], "config.toml")
    assert main(["config", "show", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["ok"] is True
    assert result["result"]["config_file_present"] is True
    values = {item["key"]: item for item in result["result"]["settings"]}
    assert values["confirm_above_bytes"] == {"key": "confirm_above_bytes", "value": 500, "source": "config.toml"}
    assert values["history.log_days"] == {"key": "history.log_days", "value": 7, "source": "config.toml"}
    assert values["guard.sites"] == {"key": "guard.sites", "value": ["cluster1"], "source": "config.toml"}
    assert result["result"]["aliases"] == [
        {"site": "cluster1", "alias": "cluster1-gw"},
        {"site": "workstation", "alias": "local"},
    ]


def test_config_show_defaults_and_unset_values(capsys):
    assert main(["config", "show", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)["result"]
    values = {item["key"]: item for item in result["settings"]}
    assert values == {
        "confirm_above_bytes": {"key": "confirm_above_bytes", "value": 21474836480, "source": "default"},
        "history.log_days": {"key": "history.log_days", "value": None, "source": "default"},
        "guard.sites": {"key": "guard.sites", "value": [], "source": "default"},
    }
    config_path = config_dir() / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('[alias]\ncluster1 = "cluster1-gw"\n', encoding="utf-8")
    assert main(["config", "show"]) == 0
    rendered = capsys.readouterr().out
    assert f"config_dir = {config_dir()}" in rendered
    assert f"state_dir = {state_dir()}" in rendered
    assert "alias.cluster1 = cluster1-gw (config.toml)" in rendered
    assert "history.log_days = not set (default)" in rendered


def test_effective_alias_uses_default_site_file_and_config_sources(tmp_path):
    directory = _site_dir()
    (directory / "cluster1.toml").write_text(_minimal_site(), encoding="utf-8")
    config = _config()
    site = load_site("cluster1", SITE_TABLES, config=config)
    assert effective_alias(site, config) == Setting("cluster1", "default")

    (directory / "cluster1.toml").write_text(_minimal_site(extra='\n[ssh]\nalias = "site-ssh"\n'), encoding="utf-8")
    site = load_site("cluster1", SITE_TABLES, config=config)
    assert effective_alias(site, config) == Setting("site-ssh", "site file")

    config_path = config.config_file
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('[alias]\ncluster1 = "local"\n', encoding="utf-8")
    config = _config()
    site = load_site("cluster1", SITE_TABLES, config=config)
    assert effective_alias(site, config) == Setting("local", "config.toml")


def test_resolve_precedence_and_sources():
    assert resolve(flag="f", site="s", config="c", default="d") == Setting("f", "flag")
    assert resolve(site="s", config="c", default="d") == Setting("s", "site file")
    assert resolve(config="c", default="d") == Setting("c", "config.toml")
    assert resolve(default="d") == Setting("d", "default")
    assert resolve(site=Setting("s", "site file"), default="d") == Setting("s", "site file")


def test_unknown_config_keys_are_refused():
    directory = config_dir()
    directory.mkdir(parents=True)
    path = directory / "config.toml"
    path.write_text("unknown_key = 1\n", encoding="utf-8")

    with pytest.raises(ToolError) as caught:
        _config()

    assert caught.value.code == "config_invalid"
    assert "unknown key unknown_key" in caught.value.message
    assert caught.value.fix == str(path)


def test_xdg_directories_and_home_defaults(tmp_path):
    env = {
        "XDG_CONFIG_HOME": str(tmp_path / "absolute-config"),
        "XDG_STATE_HOME": str(tmp_path / "absolute-state"),
        "HOME": str(tmp_path / "home"),
    }
    assert config_dir(env) == tmp_path / "absolute-config" / "hopcopy"
    assert state_dir(env) == tmp_path / "absolute-state" / "hopcopy"
    relative = {
        "XDG_CONFIG_HOME": "relative-config",
        "XDG_STATE_HOME": "relative-state",
        "HOME": str(tmp_path / "home"),
    }
    assert config_dir(relative) == tmp_path / "home" / ".config" / "hopcopy"
    assert state_dir(relative) == tmp_path / "home" / ".local" / "state" / "hopcopy"


def test_site_ls_lists_good_and_broken_files(capsys):
    good = _site_dir() / "cluster1.toml"
    good.write_text(_minimal_site(), encoding="utf-8")
    broken = _site_dir() / "cluster2.toml"
    broken.write_text(_minimal_site(key="cluster2", extra='\n[ssh]\npyton = "python3"\n'), encoding="utf-8")

    assert main(["site", "ls", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    items = result["result"]["items"]
    assert [item["key"] for item in items] == ["cluster1", "cluster2"]
    assert items[0]["error"] is None
    assert items[0]["alias_source"] == "default"
    assert "ssh.pyton" in items[1]["error"]
    assert items[1]["path"] == str(broken)


def test_site_ls_lists_invalid_site_filename(capsys):
    _site_dir().joinpath("Bad key.toml").write_text(_minimal_site(), encoding="utf-8")

    assert main(["site", "ls", "--json"]) == 0
    items = json.loads(capsys.readouterr().out)["result"]["items"]

    assert len(items) == 1
    assert items[0]["key"] == "Bad key"
    assert "invalid site key" in items[0]["error"]


def test_site_show_alias_and_sources(capsys):
    _sample_site()
    config_path = config_dir() / "config.toml"
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text('[alias]\ncluster1 = "local"\n', encoding="utf-8")

    assert main(["site", "show", "cluster1", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)["result"]
    assert result["key"] == "cluster1"
    assert result["alias"] == "local"
    assert result["sources"]["alias"] == "config.toml"
    assert result["tables"]["relay"]["credential"]["timeout_seconds"] == 20


def test_missing_site_is_site_unknown(capsys):
    assert main(["site", "show", "missing", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["error"]["code"] == "site_unknown"
    assert "sites" in result["error"]["message"]
    assert result["error"]["fix"] == "hopcopy site ls"


def test_config_directory_file_presence_and_default_sources():
    config = _config()
    assert config.config_dir == config_dir()
    assert config.state_dir == state_dir()
    assert config.config_file == config_dir() / "config.toml"
    assert config.config_file_present is False
    assert all(setting.source == "default" for setting in config.settings.values())
