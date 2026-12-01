# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class CompanyIntercompanyOrders(Model):
    """Whether a company receives the orders its group companies confirm with it."""

    __inherit__ = "Company"

    intercompany_receive_orders = Boolean(
        default=True,
        description="Orders from Group Companies",
        hint="When another company in this database confirms a sale to this company, create the matching "
        "draft purchase order here; when it confirms a purchase from this company, the draft quotation.",
    )
