# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


async def running_fleet_count(product_filter):
    """Running (not disposed) fleet assets whose item matches ``product_filter`` — a Q over
    the asset's rental item's product. Read as the system: the question is asked on behalf
    of whoever edits a product or category, who need not see the asset register."""
    with elevate():
        return await get_model("Asset").filter(
            Q(rental_variant__isnull=False) & Q(disposal_entry__isnull=True) & product_filter
        ).count()
