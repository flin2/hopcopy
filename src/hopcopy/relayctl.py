# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Controller bookkeeping for relay visibility and route fallback."""

import hashlib
import json
import os
import tempfile
from pathlib import Path

from .common.output import observed_at
from .common.sites import read_toml
from .endpoint.manifest import canonical_json
from .records import append_log


def _relay_table(site):
    root, _sources = read_toml(site.path)
    return root.get("relay", {})


def relay_digest(site):
    return hashlib.sha256(canonical_json(_relay_table(site))).hexdigest()


def pair_key(site_a, site_b):
    return "|".join(sorted((site_a.key, site_b.key)))


def pair_proven(site_a, site_b, state_dir, attempt=None):
    path = Path(state_dir) / "relay_pairs.json"
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(document, dict) or document.get("schema") != 1 or not isinstance(document.get("pairs"), dict):
            raise ValueError("relay pair record schema is invalid")
    except FileNotFoundError:
        return False
    except (OSError, UnicodeError, ValueError) as exc:
        if attempt is not None:
            append_log(attempt, "relay_pairs_unreadable", state_dir, path=str(path), message=str(exc))
        return False
    item = document["pairs"].get(pair_key(site_a, site_b))
    if not isinstance(item, dict) or item.get("sites") != sorted((site_a.key, site_b.key)):
        return False
    digests = item.get("relay")
    return isinstance(digests, dict) and digests == {site_a.key: relay_digest(site_a), site_b.key: relay_digest(site_b)}


def record_pair(site_a, site_b, state_dir, attempt=None):
    path = Path(state_dir) / "relay_pairs.json"
    pairs = {}
    warning = None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(document, dict) or document.get("schema") != 1 or not isinstance(document.get("pairs"), dict):
            raise ValueError("relay pair record schema is invalid")
        pairs = document["pairs"]
    except FileNotFoundError:
        pass
    except (OSError, UnicodeError, ValueError) as exc:
        if attempt is not None:
            append_log(attempt, "relay_pairs_unreadable", state_dir, path=str(path), message=str(exc))
        else:
            warning = {"event": "relay_pairs_unreadable", "path": str(path), "message": str(exc)}
    sites = sorted((site_a.key, site_b.key))
    pairs[pair_key(site_a, site_b)] = {
        "sites": sites,
        "relay": {site_a.key: relay_digest(site_a), site_b.key: relay_digest(site_b)},
        "verified_at": observed_at(),
        "attempt": attempt,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=".relay_pairs-", dir=path.parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as output:
            json.dump({"schema": 1, "pairs": pairs}, output, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass
    return warning


def fallback_allowed(policy):
    route = policy.get("route")
    return isinstance(route, dict) and route.get("fallback") == "evidence"


def relay_failure(record):
    relay_codes = {
        "credential_timeout",
        "credential_unavailable",
        "remote_missing",
        "rclone_missing",
        "config_invalid",
        "relay_unavailable",
    }
    return next((item for item in reversed(record["errors"]) if item["code"] in relay_codes), None)


def resume_command(record):
    command = f"hopcopy resume {record['attempt']}"
    if record["route"]["current"] == "relay" and fallback_allowed(record["policy"]) and relay_failure(record):
        command += " --direct"
    return command
