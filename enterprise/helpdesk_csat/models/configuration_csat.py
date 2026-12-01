# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ConfigurationCsat(Model):
    """CSAT setting, added to the base Configuration (enterprise add-on)."""

    __inherit__ = "Configuration"

    helpdesk_rating_on_close = Boolean(
        default=True,
        description="Request a Rating on Close",
        hint="Invite the customer to rate their support when a ticket is closed.",
        company_scoped=True, groups=["helpdesk_manager_group"],
    )
