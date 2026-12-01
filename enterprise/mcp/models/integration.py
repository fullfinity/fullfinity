# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class McpIntegration(Model):
    """MCP, as an integration.

    An assistant reaching this workspace is an external system connecting to it — the same
    shape as a carrier account or a bank feed — so it belongs where every other such
    connection lives rather than behind a settings tab of its own.

    Unlike the others it holds NO credential. The assistant authenticates with an ordinary
    API key, which already exists, is already revocable, and already carries exactly the
    authority of the service account behind it. There is deliberately nothing to paste
    here: a second secret would be a second thing to rotate and a second way for the two to
    disagree about who is calling.

    What the record does carry is the switch. `enabled` is `company_scoped` like every
    integration, so one company opening itself to an assistant says nothing about another.
    """

    _verbose_name = "MCP Integration"
    __inherit__ = "Integration"

    mcp_retention_days = Integer(
        default=90,
        description="Keep Activity For",
        hint="Days of assistant activity to keep. Older entries are removed nightly. "
             "Set 0 to keep everything.",
        company_scoped=True,
    )
