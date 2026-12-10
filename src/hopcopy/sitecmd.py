# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import argparse
import base64
import json
import secrets
import socket
import sys
import zlib
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import relayctl
from .common.actor import current_actor
from .common.config import Config, effective_alias, load_config
from .common.output import ToolError, dumps, list_result, observed_at
from .common.runner import ToolArgumentParser
from .common.sites import Site, json_safe, list_sites, load_site
from .common.transport import transport_for_site
from .records import append_journal
from .remote import open_endpoint_session
from .settings import CONFIG_KEYS, SITE_TABLES


def _config() -> Config:
    return load_config(CONFIG_KEYS, site_tables=SITE_TABLES)


def _site_list_item(key: str, path: str, site: Site | None, error: ToolError | None, config: Config) -> dict[str, Any]:
    if site is None:
        alias = config.aliases.get(key, key)
        alias_source = "config.toml" if key in config.aliases else "default"
        title = None
        user = None
    else:
        alias_setting = effective_alias(site, config)
        alias = alias_setting.value
        alias_source = alias_setting.source
        title = site.site["title"]
        user = site.site["user"]
    return {
        "key": key,
        "title": title,
        "user": user,
        "alias": alias,
        "alias_source": alias_source,
        "local": alias == "local",
        "path": path,
        "error": None if error is None else error.message,
    }


def site_ls(_arguments: argparse.Namespace) -> dict[str, Any]:
    config = _config()
    entries = list_sites(config=config)
    items = [_site_list_item(entry.key, str(entry.path), entry.site, entry.error, config) for entry in entries]
    return list_result(items, None)


def site_show(arguments: argparse.Namespace) -> dict[str, Any]:
    config = _config()
    site = load_site(arguments.site, SITE_TABLES, config=config)
    alias = effective_alias(site, config)
    sources = dict(site.sources)
    sources["alias"] = alias.source
    return {
        "key": site.key,
        "path": str(site.path),
        "schema": 1,
        "site": json_safe(site.site),
        "ssh": json_safe(site.ssh),
        "tables": json_safe(site.tables),
        "alias": alias.value,
        "sources": sources,
    }


def _check(name: str, ok: bool, detail: str, fix: str | None = None) -> dict[str, Any]:
    return {"name": name, "ok": ok, "detail": detail, "fix": fix}


def _site_check_result(site: Site, checks: list[dict[str, Any]]) -> dict[str, Any]:
    return {"site": site.key, "observed_at": observed_at(), "checks": checks}


_RELAY_CHECKS = ("relay.rclone", "relay.config", "relay.credential", "relay.remote")


def _relay_facts(site: Site) -> dict[str, Any]:
    return json_safe({key: value for key, value in site.tables["relay"].items() if key != "unlock_command"})


def _relay_checks(site: Site, session: Any) -> list[dict[str, Any]]:
    response = session.request("relay_site_checks", {"relay": _relay_facts(site)})
    received = response.get("checks", []) if isinstance(response, dict) else []
    by_name = {item.get("name"): item for item in received if isinstance(item, dict)}
    checks = []
    stopped = False
    for name in _RELAY_CHECKS:
        if stopped:
            checks.append(_check(name, False, "not run"))
            continue
        item = by_name.get(name)
        if item is None:
            checks.append(_check(name, False, "not run"))
        else:
            detail = item.get("detail", "check returned no detail")
            if not item.get("ok", False) and item.get("code"):
                detail = f"{item['code']}: {detail}"
            checks.append(_check(name, bool(item.get("ok")), detail, item.get("fix")))
            stopped = not bool(item.get("ok"))
    return checks


def _work_dir(session: Any, site: Site, identifier: str, role: str) -> str:
    work = site.tables.get("work", {})
    parents = work.get("parents", [])
    if not parents:
        raise ToolError(
            "no_work_place",
            f"site {site.key} has no [work] parents for a relay check",
            exit_class="refused",
            fix=f"add [work] parents to {site.path}",
        )
    place = session.request(
        "work_place",
        {
            "role": role,
            "parents": parents,
            "synced_roots": work.get("synced_roots", []),
            "need_bytes": 0,
            "need_inodes": 0,
            **({"destination": parents[0]} if role == "receiver" else {}),
        },
    )
    return session.request("work_create", {"parent": place["parent"], "attempt": identifier, "role": role})["path"]


def _roundtrip_id() -> str:
    return datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ-") + secrets.token_hex(4)


def _roundtrip_check(
    site_a: Site,
    site_b: Site,
    session_a: Any,
    session_b: Any,
    config: Config,
    *,
    initial_error: ToolError | None = None,
) -> dict[str, Any]:
    identifier = _roundtrip_id()
    prefix = "check-" + identifier
    work_a = None
    work_b = None
    failures: list[str] = []
    warning = None
    nonce_a = secrets.token_bytes(32)
    nonce_b = secrets.token_bytes(32)
    encoded_a = base64.b64encode(nonce_a).decode("ascii")
    encoded_b = base64.b64encode(nonce_b).decode("ascii")

    if initial_error is not None:
        failures.append(f"{site_a.key} to {site_b.key}: {initial_error.code}: {initial_error.message}")

    def request(session: Any, op: str, args: dict[str, Any], direction: str) -> Any:
        try:
            return session.request(op, args)
        except ToolError as exc:
            failures.append(f"{direction}: {exc.code}: {exc.message}")
            return None

    try:
        if initial_error is None and (site_a.tables.get("relay") is None or site_b.tables.get("relay") is None):
            initial_error = ToolError(
                "config_invalid",
                "both endpoints need [relay] for a round trip",
                exit_class="usage",
            )
            failures.append(f"{site_a.key} to {site_b.key}: {initial_error.code}: {initial_error.message}")
        if initial_error is not None or session_a is None or session_b is None:
            raise StopIteration
        work_a = _work_dir(session_a, site_a, identifier, "sender")
        work_b = _work_dir(session_b, site_b, identifier, "receiver")
        request(
            session_a, "relay_nonce_write", {"work_dir": work_a, "nonce": encoded_a}, f"{site_a.key} to {site_b.key}"
        )
        request(
            session_a,
            "relay_upload",
            {
                "relay": _relay_facts(site_a),
                "work_dir": work_a,
                "prefix": prefix,
                "name": "nonce",
                "local": work_a + "/nonce",
            },
            f"{site_a.key} to {site_b.key}",
        )
        request(
            session_b,
            "relay_download",
            {
                "relay": _relay_facts(site_b),
                "work_dir": work_b,
                "prefix": prefix,
                "name": "nonce",
                "local": work_b + "/nonce",
            },
            f"{site_a.key} to {site_b.key}",
        )
        compared = request(
            session_b,
            "relay_nonce_compare",
            {"work_dir": work_b, "nonce": encoded_a},
            f"{site_a.key} to {site_b.key}",
        )
        if compared is not None and not compared.get("matches"):
            failures.append(f"{site_a.key} to {site_b.key}: verification_mismatch: {compared.get('detail')}")

        request(
            session_b, "relay_nonce_write", {"work_dir": work_b, "nonce": encoded_b}, f"{site_b.key} to {site_a.key}"
        )
        request(
            session_b,
            "relay_upload",
            {
                "relay": _relay_facts(site_b),
                "work_dir": work_b,
                "prefix": prefix,
                "name": "nonce",
                "local": work_b + "/nonce",
            },
            f"{site_b.key} to {site_a.key}",
        )
        request(
            session_a,
            "relay_download",
            {
                "relay": _relay_facts(site_a),
                "work_dir": work_a,
                "prefix": prefix,
                "name": "nonce",
                "local": work_a + "/nonce",
            },
            f"{site_b.key} to {site_a.key}",
        )
        compared = request(
            session_a,
            "relay_nonce_compare",
            {"work_dir": work_a, "nonce": encoded_b},
            f"{site_b.key} to {site_a.key}",
        )
        if compared is not None and not compared.get("matches"):
            failures.append(f"{site_b.key} to {site_a.key}: verification_mismatch: {compared.get('detail')}")
    except StopIteration:
        pass
    except ToolError as exc:
        failures.append(f"{site_a.key} to {site_b.key}: {exc.code}: {exc.message}")
    finally:
        for session, site, work in ((session_a, site_a, work_a), (session_b, site_b, work_b)):
            if work is None:
                continue
            try:
                deleted = session.request(
                    "relay_delete",
                    {"relay": _relay_facts(site), "work_dir": work, "prefix": prefix, "name": "nonce"},
                )
                if deleted.get("outcome") != "removed":
                    failures.append(f"cleanup {site.key}: relay_unavailable: object deletion did not complete")
            except ToolError as exc:
                failures.append(f"cleanup {site.key}: {exc.code}: {exc.message}")
            try:
                pruned = session.request(
                    "relay_prune", {"relay": _relay_facts(site), "work_dir": work, "prefix": prefix}
                )
                if pruned.get("outcome") != "removed":
                    failures.append(f"cleanup {site.key}: relay_unavailable: object prefix was not empty")
            except ToolError as exc:
                failures.append(f"cleanup {site.key}: {exc.code}: {exc.message}")
            role = "sender" if site is site_a else "receiver"
            try:
                removed = session.request("work_remove", {"path": work, "attempt": identifier, "role": role})
                if removed.get("outcome") not in ("removed", "already_gone"):
                    failures.append(f"cleanup {site.key}: no_work_place: work directory was kept")
            except ToolError as exc:
                failures.append(f"cleanup {site.key}: {exc.code}: {exc.message}")

    if not failures:
        try:
            warning = relayctl.record_pair(site_a, site_b, config.state_dir)
        except OSError as exc:
            failures.append(f"recording relay pair: relay_pair_unavailable: {exc}")
    error = None if not failures else {"code": failures[0].split(":", 2)[1].strip(), "message": "; ".join(failures)}
    entry = {
        "schema": 1,
        "at": observed_at(),
        "attempt": None,
        "request_id": None,
        "outcome": "checked",
        "exit": 0 if not failures else 1,
        "error": error,
        "source": {"site": site_a.key, "path": prefix + "/nonce"},
        "destination": {"site": site_b.key, "path": prefix + "/nonce"},
        "route": "relay",
        "project": None,
        "run": None,
        "actor": current_actor(),
        "workstation": socket.gethostname(),
    }
    if warning is not None:
        entry["notices"] = [warning]
    append_journal(entry, config.state_dir)
    if failures:
        return _check("roundtrip", False, "; ".join(failures))
    return _check("roundtrip", True, f"{site_a.key} and {site_b.key} can see the same relay object")


def _session_detail(alias: str, source: str) -> str:
    if alias == "local":
        return "in process"
    return f"SSH alias {alias!r} ({source})"


def _parent_check(site: Site, index: int, setting: str, facts: dict[str, Any]) -> dict[str, Any]:
    name = f"work.parents[{index}]"
    error = facts.get("error")
    if error is not None:
        path = facts.get("path")
        synced_root = facts.get("synced_root")
        if path is None:
            detail = f"{setting!r}: {error}"
        else:
            detail = (
                f"{path} (device={facts.get('device')}, free_bytes={facts.get('free_bytes')}, "
                f"free_inodes={facts.get('free_inodes')}, synced_root={synced_root!r}; error={error})"
            )
        if synced_root is not None:
            fix = f"move it outside {synced_root}"
        else:
            fix = f"correct [work] parents in {site.path} (entry {index}: {setting!r})"
        return _check(name, False, detail, fix)

    path = facts.get("path")
    device = facts.get("device")
    free_bytes = facts.get("free_bytes")
    free_inodes = facts.get("free_inodes")
    synced_root = facts.get("synced_root")
    detail = (
        f"{path} (device={device}, free_bytes={free_bytes}, free_inodes={free_inodes}, synced_root={synced_root!r})"
    )
    usable = (facts.get("writable") is True or facts.get("creatable") is True) and synced_root is None
    if usable:
        file_method = facts.get("file_method")
        directory_method = facts.get("directory_method")
        detail += (
            f" (file publication={file_method or 'unavailable'}, "
            f"directory publication={directory_method or 'unavailable'})"
        )
        if file_method is None or directory_method is None:
            error = facts.get("publication_error")
            if error is not None:
                detail += f" ({error})"
            fix = f"choose a filesystem with supported publication methods in [work] parents in {site.path}"
            return _check(name, False, detail, fix)
    if synced_root is not None:
        fix = f"move it outside {synced_root}"
    else:
        fix = f"create {path} on {site.key}, or correct [work] parents in {site.path}"
    return _check(name, usable, detail, None if usable else fix)


def site_check(arguments: argparse.Namespace) -> dict[str, Any]:
    if getattr(arguments, "with_site", None) and not getattr(arguments, "roundtrip", False):
        raise ToolError("usage", "--with requires --roundtrip", exit_class="usage")
    config = _config()
    site = load_site(arguments.site, SITE_TABLES, config=config)
    alias = effective_alias(site, config)
    checks: list[dict[str, Any]] = []
    result = _site_check_result(site, checks)
    checks.append(_check("site_file", True, str(site.path)))

    try:
        session = open_endpoint_session(site, config)
    except ToolError as exc:
        if exc.code == "identity_mismatch":
            checks.append(_check("session", True, _session_detail(alias.value, alias.source)))
            checks.append(_check("identity", False, exc.message, exc.fix))
        else:
            checks.append(_check("session", False, exc.message, exc.fix))
        exc.result = result
        raise

    try:
        checks.append(_check("session", True, _session_detail(alias.value, alias.source)))
        hello = session.hello
        identity_detail = f"user {hello.get('user')!r}, host {hello.get('host')!r}"
        checks.append(_check("identity", True, identity_detail))

        work = site.tables.get("work", {})
        parents = work.get("parents", [])
        synced_roots = work.get("synced_roots", [])
        try:
            facts = session.request("site_facts", {"parents": parents, "synced_roots": synced_roots})
        except ToolError as exc:
            checks.append(
                _check(
                    "interpreter",
                    False,
                    f"could not read endpoint Python and work paths: {exc.message}",
                    f"check [ssh] python in {site.path}",
                )
            )
            exc.result = result
            raise

        version = facts.get("python") if isinstance(facts, dict) else None
        version_parts = version.split(".") if isinstance(version, str) else []
        try:
            version_tuple = tuple(int(part) for part in version_parts[:2])
            interpreter_ok = len(version_tuple) == 2 and version_tuple >= (3, 8)
        except ValueError:
            interpreter_ok = False
        interpreter_detail = f"Python {version}; [ssh] python={site.ssh['python']}"
        interpreter_fix = None if interpreter_ok else f"set [ssh] python in {site.path} to Python 3.8 or newer"
        checks.append(_check("interpreter", interpreter_ok, interpreter_detail, interpreter_fix))

        if not parents:
            checks.append(
                _check("work.parents", False, "no [work] parents are set", f"add [work] parents to {site.path}")
            )
        else:
            parent_facts = facts.get("parents", []) if isinstance(facts, dict) else []
            for index, setting in enumerate(parents):
                detail = parent_facts[index] if index < len(parent_facts) else {"error": "endpoint returned no facts"}
                checks.append(_parent_check(site, index, setting, detail))

        if site.tables.get("relay") is not None:
            relay_checks = _relay_checks(site, session)
            for item in relay_checks:
                if item["fix"] is not None and "SITE" in item["fix"]:
                    item["fix"] = item["fix"].replace("SITE", site.key)
            checks.extend(relay_checks)

        if getattr(arguments, "roundtrip", False):
            if getattr(arguments, "with_site", None):
                other_site = load_site(arguments.with_site, SITE_TABLES, config=config)
                site_a = site
                site_b = other_site
                session_a = session
                session_b = None
                close_b = False
                if site_a.key == site_b.key:
                    raise ToolError("config_invalid", "--with must name a different site", exit_class="usage")
                try:
                    session_b = open_endpoint_session(site_b, config)
                    close_b = True
                    if site_a.tables.get("relay") is None or site_b.tables.get("relay") is None:
                        roundtrip = _roundtrip_check(
                            site_a,
                            site_b,
                            session_a,
                            session_b,
                            config,
                            initial_error=ToolError(
                                "config_invalid",
                                "both sites need [relay] for a site-to-site round trip",
                                exit_class="usage",
                            ),
                        )
                    else:
                        roundtrip = _roundtrip_check(site_a, site_b, session_a, session_b, config)
                except ToolError as exc:
                    roundtrip = _roundtrip_check(
                        site_a,
                        site_b,
                        session_a,
                        session_b,
                        config,
                        initial_error=exc,
                    )
                finally:
                    if close_b:
                        session_b.close()
            else:
                candidates = [
                    entry.site
                    for entry in list_sites(config=config)
                    if entry.site is not None and effective_alias(entry.site, config).value == "local"
                ]
                if len(candidates) != 1:
                    roundtrip = _roundtrip_check(
                        candidates[0] if candidates else site,
                        site,
                        session if candidates and candidates[0].key == site.key else None,
                        session,
                        config,
                        initial_error=ToolError(
                            "config_invalid",
                            "roundtrip needs exactly one site mapped to local in config.toml [alias]",
                            exit_class="usage",
                        ),
                    )
                else:
                    local_site = candidates[0]
                    if local_site.key == site.key:
                        roundtrip = _roundtrip_check(
                            local_site,
                            site,
                            session,
                            session,
                            config,
                            initial_error=ToolError(
                                "config_invalid", "roundtrip requires two different sites", exit_class="usage"
                            ),
                        )
                    else:
                        local_session = open_endpoint_session(local_site, config)
                        try:
                            roundtrip = _roundtrip_check(local_site, site, local_session, session, config)
                        finally:
                            local_session.close()
            checks.append(roundtrip)

        failures = sum(not item["ok"] for item in checks)
        if failures:
            raise ToolError(
                "check_failed",
                f"{failures} of {len(checks)} checks failed",
                exit_class="failed",
                result=result,
            )
        return result
    finally:
        session.close()


def site_unlock(arguments: argparse.Namespace) -> dict[str, Any]:
    if not sys.stdin.isatty():
        raise ToolError("usage", "site unlock requires a terminal", exit_class="usage")
    config = _config()
    site = load_site(arguments.site, SITE_TABLES, config=config)
    relay = site.tables.get("relay")
    command = None if relay is None else relay.get("unlock_command")
    if not command:
        raise ToolError(
            "config_invalid",
            f"{site.key} has no [relay] unlock_command",
            exit_class="usage",
            fix=f"add unlock_command to [relay] in {site.path}",
        )
    transport = transport_for_site(site, config)
    status = transport.run_interactive(command)
    result = {"site": site.key, "status": status}
    if status:
        raise ToolError(
            "unlock_failed",
            f"[relay] unlock_command for {site.key} exited with status {status}",
            exit_class="failed",
            result=result,
        )
    return result


_SETUP_RUNNER = r"""
import base64, json, os, pwd, sys, types, zlib

class _OpError(Exception):
    def __init__(self, code, message, detail=None):
        super().__init__(message)
        self.code, self.message, self.detail = code, message, detail

def _endpoint_home(account=None):
    home = os.environ.get("HOME", "")
    if os.path.isabs(home):
        return home
    if account is None:
        account = pwd.getpwuid(os.getuid())
    return account.pw_dir

def _source(argument):
    return zlib.decompress(base64.b64decode(argument)).decode("utf-8")

workdir_source = _source(sys.argv[1]).replace(
    "from .server import OpError, endpoint_home\n", "OpError = _OpError\n"
)
workdir_namespace = {
    "__name__": "hopcopy_setup_workdir",
    "_OpError": _OpError,
    "endpoint_home": _endpoint_home,
}
exec(compile(workdir_source, "<hopcopy-workdir>", "exec"), workdir_namespace)
workdir = types.SimpleNamespace(**workdir_namespace)
relay_source = _source(sys.argv[2]).replace(
    "from . import workdir\nfrom .server import OpError\n",
    "workdir = _workdir\nOpError = _OpError\n",
)
relay_namespace = {"__name__": "hopcopy_setup_relay", "_workdir": workdir, "_OpError": _OpError}
exec(compile(relay_source, "<hopcopy-relay>", "exec"), relay_namespace)
try:
    setup_facts = json.loads(base64.b64decode(sys.argv[3]))["relay"]
    raise SystemExit(relay_namespace["site_setup_interactive"](setup_facts, sys.argv[4]))
except _OpError as error:
    sys.stderr.write("site setup: {}: {}\n".format(error.code, error.message))
    raise SystemExit(90)
"""


def _setup_command(site: Site, transport: Any, operation: str) -> list[str]:
    endpoint = Path(__file__).resolve().parent / "endpoint"
    workdir_source = (endpoint / "workdir.py").read_bytes()
    relay_source = (endpoint / "relay.py").read_bytes()

    def encode(source: bytes) -> str:
        return base64.b64encode(zlib.compress(source, level=9)).decode("ascii")

    payload = base64.b64encode(json.dumps({"relay": _relay_facts(site)}, separators=(",", ":")).encode()).decode(
        "ascii"
    )
    python = getattr(transport, "python", None) or sys.executable
    command = [python, "-c", _SETUP_RUNNER, encode(workdir_source), encode(relay_source), payload, operation]
    if sum(len(item.encode("utf-8")) for item in command) > 100 * 1024:
        raise ToolError(
            "internal", "interactive relay setup source exceeds the 100 KiB command limit", exit_class="internal"
        )
    return command


def site_setup(arguments: argparse.Namespace) -> dict[str, Any]:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise ToolError("usage", "site setup requires a terminal", exit_class="usage")
    config = _config()
    site = load_site(arguments.site, SITE_TABLES, config=config)
    relay = site.tables.get("relay")
    if relay is None:
        raise ToolError("config_invalid", f"{site.key} has no [relay] table", exit_class="usage")

    transport = transport_for_site(site, config)
    print(f"Set up or check rclone remote {relay['remote']!r} on {site.key}.", flush=True)
    steps = []
    command = _setup_command(site, transport, "config")
    status = transport.run_interactive(command[1:], interpreter=command[0])
    steps.append({"name": "rclone config", "exit": status})
    if status:
        result = {"site": site.key, "steps": steps, "checks": []}
        if status == 90:
            raise ToolError(
                "config_invalid",
                "the endpoint relay setup wrapper rejected its configuration",
                exit_class="usage",
                result=result,
            )
        raise ToolError(
            "rclone_failed",
            f"rclone config for {site.key} exited with status {status}",
            exit_class="failed",
            result=result,
        )

    if relay.get("require_encrypted_config", False):
        command = _setup_command(site, transport, "encryption")
        status = transport.run_interactive(command[1:], interpreter=command[0])
        steps.append({"name": "rclone config encryption set", "exit": status})
        if status:
            result = {"site": site.key, "steps": steps, "checks": []}
            if status == 78:
                raise ToolError(
                    "config_invalid",
                    "configuration encryption requires rclone 1.68 or newer; manually run "
                    "rclone config encryption set after upgrading",
                    exit_class="usage",
                    result=result,
                )
            if status == 90:
                raise ToolError(
                    "config_invalid",
                    "the endpoint relay setup wrapper rejected its configuration",
                    exit_class="usage",
                    result=result,
                )
            raise ToolError(
                "rclone_failed",
                f"rclone config encryption set for {site.key} exited with status {status}",
                exit_class="failed",
                result=result,
            )

    check_arguments = argparse.Namespace(site=site.key, with_site=None, roundtrip=False)
    try:
        checked = site_check(check_arguments)
    except ToolError as exc:
        checked = exc.result if isinstance(exc.result, dict) else {}
        result = {
            "site": site.key,
            "observed_at": checked.get("observed_at", observed_at()),
            "steps": steps,
            "checks": checked.get("checks", []),
        }
        raise ToolError(
            exc.code, exc.message, exit_class=exc.exit_class, retry=exc.retry, fix=exc.fix, result=result
        ) from exc
    return {"site": site.key, "observed_at": checked["observed_at"], "steps": steps, "checks": checked["checks"]}


def render_site_setup(result: dict[str, Any]) -> str:
    lines = [f"step {item['name']}: exit {item['exit']}" for item in result["steps"]]
    if result["checks"]:
        lines.extend(render_site_check({"checks": result["checks"]}).splitlines())
    return "\n".join(lines)


def rclone_passthrough(arguments: argparse.Namespace) -> str:
    config = _config()
    site = load_site(arguments.site, SITE_TABLES, config=config)
    relay = site.tables.get("relay")
    if relay is None:
        raise ToolError("config_invalid", f"{site.key} has no [relay] configuration", exit_class="usage")
    command = list(arguments.rclone_args)
    if command and command[0] == "--":
        command.pop(0)
    if not command:
        raise ToolError("usage", "rclone SITE -- ARGS requires an rclone subcommand", exit_class="usage")
    session = open_endpoint_session(site, config)
    try:
        response = session.request("relay_rclone", {"relay": _relay_facts(site), "arguments": command})
    finally:
        session.close()
    stdout = base64.b64decode(response["stdout"])
    stderr = base64.b64decode(response["stderr"])
    sys.stdout.buffer.write(stdout)
    sys.stdout.buffer.flush()
    sys.stderr.buffer.write(stderr)
    sys.stderr.buffer.flush()
    if response["returncode"]:
        raise ToolError(
            "rclone_failed",
            f"rclone exited with status {response['returncode']}",
            exit_class="failed",
            result={"site": site.key, "status": response["returncode"]},
        )
    return ""


def config_show(_arguments: argparse.Namespace) -> dict[str, Any]:
    config = _config()
    settings = [
        {"key": key, "value": json_safe(setting.value), "source": setting.source}
        for key, setting in config.settings.items()
    ]
    aliases = [{"site": key, "alias": value} for key, value in sorted(config.aliases.items())]
    return {
        "config_dir": str(config.config_dir),
        "state_dir": str(config.state_dir),
        "config_file": str(config.config_file),
        "config_file_present": config.config_file_present,
        "settings": settings,
        "aliases": aliases,
    }


def _value_text(value: Any) -> str:
    if value is None:
        return "not set"
    if isinstance(value, (dict, list)):
        return dumps(value)
    return str(value)


def render_site_list(result: dict[str, Any]) -> str:
    return "\n".join(
        "\t".join(
            [
                str(item["key"]),
                _value_text(item["alias"]),
                _value_text(item["user"]),
                _value_text(item["title"]),
                *([f"ERROR: {item['error']}"] if item["error"] else []),
            ]
        )
        for item in result["items"]
    )


def _flatten(value: Any, prefix: str) -> Iterable[tuple[str, Any]]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _flatten(item, f"{prefix}.{key}" if prefix else key)
    else:
        yield prefix, value


def render_site_show(result: dict[str, Any]) -> str:
    values = {
        "schema": result["schema"],
        "site": result["site"],
        "ssh": result["ssh"],
        "tables": result["tables"],
        "alias": result["alias"],
    }
    lines = []
    for key, value in _flatten(values, ""):
        source_key = key.removeprefix("tables.") if key.startswith("tables.") else key
        source = result["sources"].get(source_key, "site file")
        lines.append(f"{key} = {_value_text(value)} ({source})")
    return "\n".join(lines)


def render_site_check(result: dict[str, Any]) -> str:
    lines = []
    for item in result["checks"]:
        prefix = "ok   " if item["ok"] else "FAIL "
        lines.append(f"{prefix}{item['name']}: {item['detail']}")
        if not item["ok"] and item["fix"]:
            lines.append(f"  fix: {item['fix']}")
    return "\n".join(lines)


def render_config_show(result: dict[str, Any]) -> str:
    lines = [f"config_dir = {result['config_dir']}", f"state_dir = {result['state_dir']}"]
    lines.extend(f"{item['key']} = {_value_text(item['value'])} ({item['source']})" for item in result["settings"])
    lines.extend(f"alias.{item['site']} = {item['alias']} (config.toml)" for item in result["aliases"])
    return "\n".join(lines)


def _add_json(parser: ToolArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="write the result as JSON")


def add_commands(subparsers: Any) -> None:
    site_parser = subparsers.add_parser("site", help="read and check configured sites")
    site_commands = site_parser.add_subparsers(dest="site_command")
    listing = site_commands.add_parser("ls", help="list configured sites")
    _add_json(listing)
    listing.set_defaults(handler=site_ls, renderer=render_site_list)
    show = site_commands.add_parser("show", help="show a site's configuration")
    show.add_argument("site")
    _add_json(show)
    show.set_defaults(handler=site_show, renderer=render_site_show)
    check = site_commands.add_parser("check", help="check a site's session and work parents")
    check.add_argument("site")
    check.add_argument("--roundtrip", action="store_true", help="verify relay visibility between endpoints")
    check.add_argument("--with", dest="with_site", help="check relay visibility between two sites")
    _add_json(check)
    check.set_defaults(handler=site_check, renderer=render_site_check)

    unlock = site_commands.add_parser("unlock", help="run a site's relay unlock command interactively")
    unlock.add_argument("site")
    _add_json(unlock)
    unlock.set_defaults(handler=site_unlock)

    setup = site_commands.add_parser("setup", help="configure a site's rclone relay interactively")
    setup.add_argument("site")
    _add_json(setup)
    setup.set_defaults(handler=site_setup, renderer=render_site_setup)

    passthrough = subparsers.add_parser("rclone", help="run a guarded rclone command on a site")
    passthrough.add_argument("site")
    passthrough.add_argument("rclone_args", nargs=argparse.REMAINDER)
    passthrough.set_defaults(handler=rclone_passthrough, renderer=lambda _result: "")

    config_parser = subparsers.add_parser("config", help="read workstation configuration")
    config_commands = config_parser.add_subparsers(dest="config_command")
    config_show_parser = config_commands.add_parser("show", help="show workstation settings")
    _add_json(config_show_parser)
    config_show_parser.set_defaults(handler=config_show, renderer=render_config_show)
