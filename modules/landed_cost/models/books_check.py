# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.Q import Sum


class BooksCheckLandedCost(Model):
    """Landed costs: a validated landed cost puts on the goods exactly what it charges.

    Each cost line is split across the target goods, the last share absorbing the rounding,
    so Σ allocations of a line equals the line. A line left (partly) unallocated still
    credits its full amount when the capitalization entry posts, and the stock it was
    meant for is carried short by the difference.
    """

    __inherit__ = "BooksCheck"

    async def checks(cls, company):
        found = await super().checks(company)
        found += await cls._check_landed_cost_allocations(company)
        return found

    async def _check_landed_cost_allocations(cls, company):
        landed_costs = (
            await get_model("LandedCost")
            .filter(company=company.id, state="Posted")
            .prefetch_related("cost_lines", "currency")
            .all()
        )
        if not landed_costs:
            return []
        rows = (
            await get_model("LandedCostAllocation")
            .filter(landed_cost__in=[landed_cost.id for landed_cost in landed_costs])
            .order_by()
            .annotate(allocated=Sum("additional_cost"))
            .group_by("cost_line__id")
            .all()
        )
        allocated = {row["cost_line__id"]: float(row.get("allocated") or 0.0) for row in rows}
        found = []
        for landed_cost in landed_costs:
            for line in landed_cost.cost_lines or []:
                found += cls.compare(
                    company, t("Landed cost allocations"),
                    f"{landed_cost.name} / {line.description}",
                    t("Cost line"), round(line.amount, 2),
                    t("Allocated"), allocated.get(line.id, 0.0),
                    "LandedCost", [landed_cost.id],
                    currency=landed_cost.currency,
                )
        return found
