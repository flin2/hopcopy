# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

from .common.sites import ABSENT, Key, MapOf, Table

SITE_TABLES = {
    "work": Table(
        {
            "parents": Key("str_list", default=[]),
            "synced_roots": Key("str_list", default=[]),
        }
    ),
    "route": Table(
        {
            "direct": Key("str", default="small", choices=("small", "allowed", "never")),
            "direct_max_bytes": Key("int", default=1048576, minimum=0),
            "fallback": Key("str", default="evidence", choices=("evidence", "never")),
        }
    ),
    "relay": Table(
        {
            "rclone": Key("str"),
            "config": Key("str"),
            "remote": Key("str"),
            "root": Key("str"),
            "require_encrypted_config": Key("bool", default=False),
            "credential": Table(
                {
                    "command": Key("str_list", minimum=1),
                    "timeout_seconds": Key("int", minimum=1),
                },
                present_only=True,
            ),
            "unlock_command": Key("str_list", default=ABSENT),
            "args": Key("str_list", default=[]),
            "secrets": MapOf(
                Table(
                    {
                        "command": Key("str_list"),
                        "obscure": Key("bool", default=False),
                    }
                )
            ),
        },
        present_only=True,
    ),
}


CONFIG_KEYS = {
    "confirm_above_bytes": Key("int", default=21474836480, minimum=0),
    "history": Table({"log_days": Key("int", default=ABSENT, minimum=1)}),
    "guard": Table({"sites": Key("str_list", default=[])}),
}
