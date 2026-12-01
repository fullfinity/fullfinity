# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class RedeemLoyaltyWizard(Model):
    """Spend a customer's loyalty points on a quote from the back office.

    The same redemption the online cart offers (SaleOrder.redeem_loyalty_points): the points
    become store credit applied to the order as a payment.
    """

    _verbose_name = "Redeem Loyalty Points"
    _transient = True

    order = ManyToOne(
        "SaleOrder",
        related_name="loyalty_redeem_wizards",
        required=True,
        description="Sales Order",
        on_delete="CASCADE",
    )
    available_points = Float(
        calculate="compute_available_points",
        store=False,
        description="Points Available",
        hint="The customer's balance on your company's loyalty program.",
    )
    available_value = Float(
        calculate="compute_available_points",
        store=False,
        description="Worth",
        hint="What the whole balance is worth, in your company's currency.",
    )
    points = Float(
        required=True,
        description="Points to Redeem",
        hint="Turned into credit at the program's value per point and taken off what the customer owes.",
    )

    @Model.calculate("order")
    async def compute_available_points(self):
        for record in self:
            record.available_points = 0.0
            record.available_value = 0.0
            if not record.order:
                continue
            program, card = await record.order.loyalty_balance()
            if program and card:
                record.available_points = card.points
                record.available_value = program.value_of(card.points)

    async def action_confirm(self):
        await self.fetch_related("order")
        if not self.order:
            raise UserError(t("No order to redeem points on."))
        credit = await self.order.redeem_loyalty_points(self.points)
        return {
            "type": "notify",
            "color": "green",
            "message": t("{points} points redeemed as {code}.", points=f"{self.points:g}", code=credit.code),
            "reload": True,
        }
