# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Classify shell commands that target sites protected by the caller."""

from __future__ import annotations

import argparse
import fnmatch
import posixpath
import re
import shlex
import sys
from dataclasses import dataclass
from typing import Any

from .common.config import Config, effective_alias, load_config
from .common.output import ToolError
from .common.sites import Site, load_site
from .settings import CONFIG_KEYS, SITE_TABLES

_PROGRAMS = {"scp", "sftp", "rsync", "rclone"}
_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=.*$", re.DOTALL)
_REMOTE = re.compile(r"^(?:[^/@:]+@)?(?P<host>\[[^]]+\]|[^/:]+):(?P<path>.*)$", re.DOTALL)
_REMOTE_URL = re.compile(
    r"^(?:scp|sftp|rsync)://(?:[^/@]+@)?(?P<host>\[[^]]+\]|[^/:?#]+)(?::\d+)?(?P<path>/[^?#]*)?(?:[?#].*)?$", re.I
)
_WORD = re.compile(r"[A-Za-z0-9_.-]+")
_TOOL_MENTION = re.compile(r"(?<![A-Za-z0-9_-])(?:[^\s;&|]+/)?(scp|sftp|rsync|rclone)(?![A-Za-z0-9_-])", re.I)
_SEPARATORS = set("|&;\n")


@dataclass(frozen=True)
class ProtectedSite:
    site: Site
    names: tuple[str, ...]
    patterns: tuple[str, ...]

    def matches(self, host: str) -> bool:
        value = host.lower()
        return value in self.names or any(fnmatch.fnmatchcase(value, pattern) for pattern in self.patterns)


@dataclass(frozen=True)
class Match:
    site: ProtectedSite
    tool: str
    operand_index: int | None
    path: str | None


def _protected_sites(config: Config) -> list[ProtectedSite]:
    result = []
    for key in config.values.get("guard", {}).get("sites", []):
        try:
            site = load_site(key, SITE_TABLES, config=config)
        except ToolError as exc:
            if exc.code == "site_unknown":
                raise ToolError(
                    "config_invalid", f"[guard] sites names unknown site key {key!r}", exit_class="usage"
                ) from exc
            raise
        names = {
            key.lower(),
            site.ssh["alias"].lower(),
            effective_alias(site, config).value.lower(),
        }
        patterns = tuple(host.lower() for host in site.site["hostnames"])
        result.append(ProtectedSite(site=site, names=tuple(names), patterns=patterns))
    return result


def _tokens(command: str) -> list[str]:
    command = command.replace("\\\r\n", "").replace("\\\n", "")
    uncommented = []
    quote = None
    escaped = False
    word_started = False
    index = 0
    while index < len(command):
        char = command[index]
        if quote == "'":
            uncommented.append(char)
            if char == "'":
                quote = None
        elif quote == '"':
            uncommented.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quote = None
        elif escaped:
            uncommented.append(char)
            escaped = False
            word_started = True
        elif char == "\\":
            uncommented.append(char)
            escaped = True
            word_started = True
        elif char in "'\"":
            uncommented.append(char)
            quote = char
            word_started = True
        elif char == "#" and not word_started:
            while index < len(command) and command[index] != "\n":
                index += 1
            if index < len(command):
                uncommented.append("\n")
                word_started = False
        else:
            uncommented.append(char)
            word_started = not (char.isspace() or char in _SEPARATORS or char in "()<>")
        index += 1

    lexer = shlex.shlex("".join(uncommented), posix=True, punctuation_chars="|&;\n")
    lexer.whitespace = " \t\r"
    lexer.whitespace_split = True
    lexer.commenters = ""
    return list(lexer)


def _skip_sudo_options(tokens: list[str], index: int) -> int:
    takes_value = {
        "-C",
        "-D",
        "-e",
        "-g",
        "-h",
        "-p",
        "-R",
        "-r",
        "-t",
        "-u",
        "--chdir",
        "--close-from",
        "--command-timeout",
        "--group",
        "--host",
        "--other-user",
        "--prompt",
        "--role",
        "--type",
        "--user",
    }
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return index + 1
        if not token.startswith("-") or token == "-":
            return index
        option = token.split("=", 1)[0]
        if option in takes_value and "=" not in token:
            index += 2
        else:
            index += 1
    return index


def _skip_env_options(tokens: list[str], index: int) -> int:
    takes_value = {"-C", "-S", "-u", "--chdir", "--split-string", "--unset"}
    while index < len(tokens):
        token = tokens[index]
        if token == "--":
            return index + 1
        if not token.startswith("-") or token == "-":
            return index
        option = token.split("=", 1)[0]
        if option in takes_value and "=" not in token:
            index += 2
        else:
            index += 1
    return index


def _unwrap(tokens: list[str]) -> list[str]:
    index = 0
    while index < len(tokens) and _ASSIGNMENT.fullmatch(tokens[index]):
        index += 1
    while index < len(tokens):
        wrapper = posixpath.basename(tokens[index])
        next_index = index + 1
        if wrapper == "sudo":
            next_index = _skip_sudo_options(tokens, next_index)
        elif wrapper == "env":
            next_index = _skip_env_options(tokens, next_index)
            while next_index < len(tokens) and _ASSIGNMENT.fullmatch(tokens[next_index]):
                next_index += 1
        elif wrapper in {"command", "exec", "nohup", "time"}:
            if wrapper == "command":
                while next_index < len(tokens) and tokens[next_index] in {"-p", "-v", "-V"}:
                    next_index += 1
                if next_index < len(tokens) and tokens[next_index] == "--":
                    next_index += 1
            elif wrapper == "exec":
                while next_index < len(tokens) and tokens[next_index] in {"-c", "-l"}:
                    next_index += 1
                if next_index < len(tokens) and tokens[next_index] == "-a":
                    next_index += 2
                if next_index < len(tokens) and tokens[next_index] == "--":
                    next_index += 1
            elif wrapper == "nohup" and next_index < len(tokens) and tokens[next_index] == "--":
                next_index += 1
            elif wrapper == "time":
                while next_index < len(tokens) and tokens[next_index] in {"-p", "-v"}:
                    next_index += 1
                if next_index < len(tokens) and tokens[next_index] in {"-f", "--format", "-o", "--output"}:
                    next_index += 2
                if next_index < len(tokens) and tokens[next_index] == "--":
                    next_index += 1
        else:
            break
        index = next_index
        while index < len(tokens) and _ASSIGNMENT.fullmatch(tokens[index]):
            index += 1
    return tokens[index:]


def _operands(tool: str, args: list[str]) -> list[tuple[int, str]]:
    if tool == "sftp":
        positional = _option_positionals(
            args, {"-B", "-b", "-c", "-D", "-F", "-i", "-J", "-l", "-o", "-P", "-R", "-S", "-s", "-X"}
        )
        return positional[:1]
    if tool == "scp":
        options = {"-c", "-F", "-i", "-J", "-l", "-o", "-P", "-S", "-X"}
    elif tool == "rsync":
        options = {
            "-e",
            "-f",
            "-M",
            "-T",
            "--backup-dir",
            "--backup-suffix",
            "--block-size",
            "--chmod",
            "--compare-dest",
            "--compress-level",
            "--copy-dest",
            "--exclude",
            "--exclude-from",
            "--include",
            "--include-from",
            "--link-dest",
            "--max-size",
            "--min-size",
            "--modify-window",
            "--out-format",
            "--port",
            "--rsh",
            "--rsync-path",
            "--sockopts",
            "--temp-dir",
            "--timeout",
            "--write-batch",
        }
    else:
        options = {
            "-f",
            "--config",
            "--contimeout",
            "--log-file",
            "--max-age",
            "--max-size",
            "--min-age",
            "--min-size",
            "--password-command",
            "--retries",
            "--sftp-host",
            "--sftp-port",
            "--timeout",
            "--transfers",
        }
    positional = _option_positionals(args, options)
    if tool == "rclone" and positional:
        return positional[1:]
    return positional


def _option_positionals(args: list[str], takes_value: set[str]) -> list[tuple[int, str]]:
    result = []
    index = 0
    options = True
    while index < len(args):
        token = args[index]
        if options and token == "--":
            options = False
            index += 1
            continue
        if options and token.startswith("--"):
            option = token.split("=", 1)[0]
            index += 1 if "=" in token or option not in takes_value else 2
            continue
        if options and token.startswith("-") and token != "-":
            attached = any(
                token.startswith(option) and token != option
                for option in takes_value
                if option.startswith("-") and not option.startswith("--")
            )
            consumes = token in takes_value or any(token == option for option in takes_value)
            index += 1 if attached or not consumes else 2
            continue
        result.append((index, token))
        index += 1
    return result


def _remote_host(value: str) -> tuple[str, str] | None:
    url = _REMOTE_URL.match(value)
    if url:
        return url.group("host").strip("[]"), url.group("path") or "/"
    remote = _REMOTE.match(value)
    if remote:
        return remote.group("host").strip("[]"), remote.group("path")
    return None


def _candidate_hosts(tool: str, operand: str) -> tuple[str, str] | None:
    parsed = _remote_host(operand)
    if parsed:
        return parsed
    if tool == "sftp":
        host = operand.rsplit("@", 1)[-1]
        if host and "/" not in host and ":" not in host:
            return host, ""
    return None


def _find_match(command_tokens: list[str], protected: list[ProtectedSite]) -> Match | None:
    tokens = _unwrap(command_tokens)
    if not tokens:
        return None
    tool = posixpath.basename(tokens[0])
    if tool not in _PROGRAMS:
        return None
    operands = _operands(tool, tokens[1:])
    for offset, operand in operands:
        candidate = _candidate_hosts(tool, operand)
        if candidate is None:
            continue
        host, path = candidate
        for site in protected:
            if site.matches(host):
                return Match(site, tool, offset + 1, path)
    return None


def _malformed_match(command: str, protected: list[ProtectedSite]) -> Match | None:
    tools = [match.group(1).lower() for match in _TOOL_MENTION.finditer(command)]
    if not tools:
        return None
    words = [word.lower() for word in _WORD.findall(command)]
    for site in protected:
        mentioned = any(site.matches(word) for word in words)
        if mentioned:
            return Match(site, tools[0], None, None)
    return None


def _rewrite(value: str, site: ProtectedSite) -> str:
    parsed = _remote_host(value)
    if parsed is None:
        return value
    _host, path = parsed
    return f"{site.site.key}:{path}"


def _fix(tokens: list[str] | None, match: Match) -> str:
    if tokens is not None and match.operand_index is not None:
        clean = _unwrap(tokens)
        tool = posixpath.basename(clean[0]) if clean else ""
        operands = _operands(tool, clean[1:]) if tool in _PROGRAMS else []
        if len(operands) >= 2:
            pair = [operands[0][1], operands[1][1]]
            target_index = match.operand_index - 1
            if target_index in (operands[0][0], operands[1][0]):
                pair[target_index == operands[1][0]] = _rewrite(pair[target_index == operands[1][0]], match.site)
                return "hopcopy copy " + " ".join(shlex.quote(item) for item in pair)
    path = match.path or "PATH"
    return f"hopcopy copy SRC {match.site.site.key}:{path}"


def _result(verdict: str, reason: str, *, fix: str | None = None, site: str | None = None, tool: str | None = None):
    return {"verdict": verdict, "reason": reason, "fix": fix, "site": site, "tool": tool}


def classify(command: str, *, config: Config | None = None) -> dict[str, Any]:
    """Return a caller-facing guard verdict without executing the proposed text."""
    if config is None:
        config = load_config(CONFIG_KEYS, site_tables=SITE_TABLES)
    protected = _protected_sites(config)
    if not protected:
        return _result("allow", "no_protected_sites")
    try:
        tokens = _tokens(command)
    except ValueError as exc:
        match = _malformed_match(command, protected)
        if match is None:
            return _result("allow", "unparseable_command_without_protected_name")
        fix = _fix(None, match)
        result = _result(
            "deny", "unparseable_command_mentions_protected_site", fix=fix, site=match.site.site.key, tool=match.tool
        )
        raise ToolError(
            "guard_denied",
            "command text mentions a protected site and a transfer program",
            exit_class="refused",
            fix=fix,
            result=result,
        ) from exc
    commands: list[list[str]] = [[]]
    for token in tokens:
        if token and all(char in _SEPARATORS for char in token):
            commands.append([])
        else:
            commands[-1].append(token)
    for command_tokens in commands:
        match = _find_match(command_tokens, protected)
        if match is None:
            continue
        fix = _fix(command_tokens, match)
        result = _result("deny", "protected_site_operand", fix=fix, site=match.site.site.key, tool=match.tool)
        raise ToolError(
            "guard_denied",
            "command targets a protected site with a direct transfer program",
            exit_class="refused",
            fix=fix,
            result=result,
        )
    return _result("allow", "no_protected_site_operand")


def _guard(arguments: Any) -> dict[str, Any]:
    command = arguments.command_text if arguments.command_text is not None else sys.stdin.read()
    return classify(command)


def add_commands(subparsers) -> None:
    guard = subparsers.add_parser("guard", help="classify a proposed shell command")
    guard.add_argument("--command", dest="command_text", help="proposed shell command; defaults to standard input")
    guard.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="write the result as JSON")
    guard.set_defaults(handler=_guard)
