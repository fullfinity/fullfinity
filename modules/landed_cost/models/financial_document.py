# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class FinancialDocumentLandedCost(Model):
    """Lets a vendor bill spin off a landed cost from its landed-cost product lines
    (freight/duty/insurance), and links back to the landed costs it produced.
    """

    __inherit__ = "FinancialDocument"

    landed_costs = OneToMany("LandedCost", related_name="vendor_bill", description="Landed Costs")
    landed_cost_count = Integer(
        default=0,
        store=False,
        aggregate=Count("landed_costs"),
        description="Landed Costs",
    )

    async def action_view_landed_costs(self):
        return await get_action(
            identifier="landed_cost_action",
            global_filter=f"Q(vendor_bill__eq={self.id})",
            ctx={"default_vendor_bill": self.id},
        )

    async def action_create_landed_cost(self):
        if self.type not in ("Vendor Bill", "Debit Note"):
            raise UserError("Landed costs can only be created from vendor bills.")

        await self.fetch_related("lines", "lines__product", "lines__account", "company", "currency")
        cost_line_vals = []
        for line in self.lines or []:
            variant = line.product
            if not variant:
                continue
            await variant.fetch_related("product")
            product = variant.product
            if not product or not product.is_landed_cost:
                continue
            cost_line_vals.append(
                {
                    "product": product.id,
                    "description": line.description or product.name,
                    "account": line.account.id if line.account else None,
                    "amount": round(line.subtotal, 2),
                }
            )

        if not cost_line_vals:
            raise UserError(
                "This bill has no landed cost product lines. Mark the freight/duty/insurance "
                "product as a Landed Cost first (Product → Is a Landed Cost)."
            )

        LandedCost = get_model("LandedCost")
        landed_cost = await LandedCost.create(
            company=self.company,
            currency=self.currency,
            date=self.date,
            vendor_bill=self,
        )
        LandedCostLine = get_model("LandedCostLine")
        for vals in cost_line_vals:
            vals["landed_cost"] = landed_cost.id
        await LandedCostLine.create(cost_line_vals)

        return await get_action(model="LandedCost", record_id=landed_cost.id)
