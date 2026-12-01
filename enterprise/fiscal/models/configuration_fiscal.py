# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ConfigurationPosFiscal(Model):
    """Which fiscal regime a company's tills run under."""

    __inherit__ = "Configuration"

    fiscal_regime = Selection(
        # Open set, closed code — the same shape as a tender flow. Each country module widens
        # this with `_selection_add`; the machinery here never branches on the value, it only
        # stamps it onto every record so a company that changes regime cannot retroactively
        # reinterpret what it already signed.
        choices=["None"],
        default="None",
        max_length=40,
        description="POS Fiscal Regime",
        hint=(
            "The fiscalization rules this company's registers follow. Install the country "
            "module for your jurisdiction to add its regime here. 'None' keeps the register "
            "unfiscalized, which is correct outside the regimes that require it."
        ),
        company_scoped=True, groups=["pos_manager_group"],
    )
