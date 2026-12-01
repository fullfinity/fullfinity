# SPDX-License-Identifier: Apache-2.0
"""
What a customer holds, on the customer.

"Which coupons does this person have?" is a question support is asked constantly and
the product had no answer to anywhere — the coupons were reachable only from the rule
that issued them, which is the wrong end for someone with a customer on the phone.
"""

from fullfinity.engine.base import *


class ContactPromotions(Model):
    __inherit__ = "Contact"

    # Revoked coupons are excluded: a coupon we took back is not one this customer
    # holds, and the chip is answering "what can they use". The filter touches only
    # IssuedCoupon's own column, so it stays a SQL FILTER clause — one grouped query
    # for a whole page of contacts, not one per row.
    issued_coupon_count = Integer(
        aggregate=Count("issued_coupons", filter=Q(revoked_on=None)),
        store=False,
        default=0,
        description="Coupons",
    )

    async def action_view_issued_coupons(self):
        """Open the coupons this customer holds."""
        await self.fetch_related("issued_coupons")
        coupon_ids = [c.id for c in (self.issued_coupons or []) if not c.revoked_on]
        if not coupon_ids:
            raise UserError(t("This customer holds no coupons."))
        # One record opens AS that record — a count that reads "1" should not hand
        # back a one-row list to click through. Same rule as the Deliveries,
        # Purchases and Invoices buttons.
        if len(coupon_ids) == 1:
            return await get_action(model="IssuedCoupon", record_id=coupon_ids[0])
        return await get_action(
            identifier="issued_coupon_action",
            global_filter=f"Q(id__in={coupon_ids})",
        )

    # The balance this contact can spend on the acting company's programme — its commercial
    # entity's card, so a person under a company shows (and spends) the company's points.
    # Blank, not 0, when there is no card: "has no card" and "has a card at 0 points" are
    # different answers, and the chip shows only for the second.
    loyalty_points = Float(
        calculate="compute_loyalty_points",
        store=False,
        nullable=True,
        description="Loyalty Points",
    )

    # Gift cards this customer can spend now. Depleted, expired and cancelled cards are
    # history, not something they hold; the filter is GiftCard's own column, so one grouped
    # query answers a page of contacts.
    held_gift_card_count = Integer(
        aggregate=Count("held_gift_cards", filter=Q(state="Active")),
        store=False,
        default=0,
        description="Gift Cards",
    )

    @Model.calculate()
    async def compute_loyalty_points(self):
        """One query per tree level to find each contact's card holder, one for the cards."""
        ids = [record.id for record in self if record.id]
        program = await get_model("LoyaltyProgram").resolve_for_company(env_ctx.get().company_id)
        points_by_holder = {}
        tops = {}
        if program and ids:
            tops = await get_model("Contact").commercial_entity_ids(ids)
            cards = await get_model("LoyaltyCard").filter(
                contact__in=list(set(tops.values())), program=program.id, active=True
            ).all()
            points_by_holder = {card.contact_id: card.points for card in cards}
        for record in self:
            record.loyalty_points = points_by_holder.get(tops.get(record.id))

    async def action_view_loyalty_card(self):
        """Open the loyalty card this customer earns on, with its transactions."""
        program = await get_model("LoyaltyProgram").resolve_for_company(env_ctx.get().company_id)
        card = await get_model("LoyaltyCard").find_for_contact(self, program)
        if not card:
            raise UserError(t("This customer has no loyalty card yet."))
        return await get_action(model="LoyaltyCard", record_id=card.id)

    async def action_view_gift_cards(self):
        """Open the gift cards this customer can spend."""
        card_ids = [
            card.id for card in await get_model("GiftCard").filter(holder=self.id, state="Active").all()
        ]
        if not card_ids:
            raise UserError(t("This customer holds no gift cards."))
        if len(card_ids) == 1:
            return await get_action(model="GiftCard", record_id=card_ids[0])
        return await get_action(
            identifier="gift_card_action",
            global_filter=f"Q(id__in={card_ids})",
        )
