# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

"""Report whether a path is held by an unsettled HopCopy attempt."""

from __future__ import annotations

import argparse
from typing import Any

from .common.output import ToolError, observed_at
from .endpoint import owns as endpoint_owns
from .endpoint import paths as endpoint_paths
from .endpoint.publish import _park_path
from .endpoint.server import OpError
from .plan import _SITE_OPERAND, _load_config, _local_site, _operand_site
from .records import scan_attempts
from .remote import open_endpoint_session


def _unsettled_destination(record: dict[str, Any]) -> bool:
    publication = record["publication"]
    return (
        record["status"] == "open"
        or publication["state"] == "uncertain"
        or (record["cleanup"] == "pending" and publication["receipt"] is None)
    )


def _record_candidates(records: list[dict[str, Any]], site: str) -> list[dict[str, Any]]:
    candidates = []
    for record in records:
        attempt = record["attempt"]
        created_at = record["created_at"]
        for item in record["owned"]:
            if item["kind"] not in ("work_dir", "stage") or item["state"] == "removed":
                continue
            side = item["side"]
            if side not in ("source", "destination") or record[side]["site"] != site:
                continue
            role = "sender" if side == "source" else "receiver"
            candidates.append(
                {
                    "attempt": attempt,
                    "created_at": created_at,
                    "kind": item["kind"],
                    "role": role,
                    "evidence": "records",
                    "location": item["location"],
                }
            )
        if record["destination"]["site"] == site and _unsettled_destination(record):
            destination = record["destination"]["path"]
            candidate = {
                "attempt": attempt,
                "created_at": created_at,
                "kind": "destination",
                "role": None,
                "evidence": "records",
                "location": destination,
            }
            candidates.append(candidate)
            if record["publication"]["method"] == "park_link":
                candidates.append(
                    {**candidate, "kind": "park", "role": "receiver", "location": _park_path(destination, attempt)}
                )
    return candidates


def _ranked_matches(path: str, candidates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    path_forms = endpoint_owns._canonical_forms(path)
    matches = []
    for candidate in candidates:
        if "specificity" in candidate:
            matches.append(candidate)
            continue
        root_forms = endpoint_owns._canonical_forms(candidate["location"])
        matched_roots = [root for root in root_forms if any(endpoint_owns._contains(item, root) for item in path_forms)]
        if not matched_roots:
            continue
        matches.append({**candidate, "specificity": max(map(len, matched_roots))})
    if not matches:
        return []
    longest = max(item["specificity"] for item in matches)
    matches = [item for item in matches if item["specificity"] == longest]
    matches.sort(key=lambda item: (item.get("created_at", ""), item["attempt"]), reverse=True)
    return matches


def owns(path_text: str) -> dict[str, Any]:
    """Read ownership records locally or observe endpoint markers for SITE:PATH."""
    config = _load_config()
    local = _local_site(config)
    site, operand = _operand_site(path_text, config, local)
    records, unreadable = scan_attempts(config.state_dir)
    observing = _SITE_OPERAND.match(path_text) is not None
    candidates = _record_candidates(records, site.key)

    if not observing:
        try:
            path = endpoint_paths._resolved(operand)
        except OpError as exc:
            raise ToolError("usage", exc.message, exit_class="usage") from exc
        matches = _ranked_matches(path, candidates)
        contained = endpoint_owns.contained_locations(endpoint_owns._canonical_forms(path), candidates)
    else:
        session = open_endpoint_session(site, config)
        try:
            observation = session.request(
                "owns_path",
                {"path": operand, "locations": candidates, "parents": site.tables.get("work", {}).get("parents", [])},
            )
        finally:
            session.close()
        path = observation["path"]
        matches = _ranked_matches(path, observation["candidates"])
        contained = observation["contains"]

    chosen = matches[0] if matches else None
    return {
        "path": path,
        "site": site.key if observing else local.key,
        "owned": chosen is not None,
        "attempt": chosen["attempt"] if chosen else None,
        "kind": chosen["kind"] if chosen else None,
        "role": chosen["role"] if chosen else None,
        "evidence": chosen["evidence"] if chosen else None,
        "matches": [{"attempt": item["attempt"], "kind": item["kind"], "role": item["role"]} for item in matches],
        "contains": contained,
        "unreadable": unreadable,
        "observed_at": observed_at() if observing else None,
    }


def add_commands(subparsers: Any) -> None:
    command = subparsers.add_parser("owns", help="check whether a path belongs to an attempt")
    command.add_argument("path")
    command.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="write the result as JSON")
    command.set_defaults(handler=lambda args: owns(args.path))
