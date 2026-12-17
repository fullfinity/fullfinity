# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class ReplenishmentRulePlanning(Model):
    """Hand-off between reorder-point and the time-phased supply plan.

    Both the reorder-point cron and the supply plan can suggest supply for the
    same product/location. To avoid double-creating, a rule can be marked
    `planning_managed`: the supply plan then owns that product/location and the
    scheduled reorder-point cron skips it. This is a per-rule decision — no
    global switch — so the two mechanisms can coexist product-by-product.
    """

    __inherit__ = "ReplenishmentRule"

    planning_managed = Boolean(
        default=False,
        description="Managed by Supply Plan",
        hint="Inventory Planning raises this product's orders here, and the daily "
        "reorder run leaves it alone, so the shortage is never ordered twice.",
    )

    async def _replenishment_candidates(cls, product_variant_ids=None):
        """Exclude plan-managed rules from the reorder-point cron and the Replenishment
        screen: the supply plan orders those, so listing them would order twice.

        Only NARROW the candidate set — the resilient loop (per-rule isolation,
        silent skips, aggregated errors) stays owned by the base
        `run_scheduled_replenishment`, so this add-on can't accidentally drop it.
        """
        scope = {"product_variant__in": list(product_variant_ids)} if product_variant_ids else {}
        return await cls.filter(active=True, planning_managed=False, **scope).all()
