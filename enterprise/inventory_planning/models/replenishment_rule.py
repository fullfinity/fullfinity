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
        hint="When set, the supply plan owns this product/location — the "
        "reorder-point cron will not auto-create supply for it.",
    )

    async def run_scheduled_replenishment(cls):
        """Override the reorder-point cron to skip plan-managed rules."""
        rules = await cls.filter(active=True).all()
        created_count = 0
        for rule in rules:
            if rule.planning_managed:
                continue
            await rule.compute_suggested_qty()
            if rule.suggested_qty > 0:
                await rule.action_run_replenishment()
                created_count += 1
        return created_count
