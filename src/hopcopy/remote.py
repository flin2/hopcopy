# Copyright (C) 2026 Feng Lin
# SPDX-License-Identifier: GPL-3.0-or-later

import hopcopy.endpoint as endpoint

from .common.session import endpoint_modules, open_site_session
from .contract import ERROR_CLASSES


def open_endpoint_session(site, config, *, transport=None):
    """Open HopCopy's endpoint session for a site."""
    return open_site_session(
        site,
        config,
        package="hopcopy.endpoint",
        modules=endpoint_modules(endpoint),
        ops=["ops"],
        error_classes=ERROR_CLASSES,
        transport=transport,
    )
