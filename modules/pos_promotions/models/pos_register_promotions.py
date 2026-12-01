# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class PosRegisterPromotions(Model):
    """POS side of the promotions bridge.

    There is deliberately no per-register loyalty programme. A company runs ONE active
    programme (`LoyaltyProgram._assert_single_active`) and every channel asks
    `LoyaltyProgram.resolve_for_company` for it, so a customer's balance cannot depend on
    which till they queued at — or differ between the shop and the storefront, which is what
    a per-register override produced. The register used to carry one; with a single active
    programme it could only name either the programme already resolved (redundant) or an
    archived one (wrong), so it was the last remaining way to disagree with the resolver.
    """

    __inherit__ = "PosRegister"

    # Gift cards and loyalty points are taken through tenders of those kinds, and a register
    # offers only the tenders it lists — so without one the flows exist and never appear.
    missing_promotion_tenders = Boolean(
        description="Missing Gift Card or Loyalty Tender",
        calculate="compute_missing_promotion_tenders",
        store=False,
    )

    @Model.calculate("tender_types", "tender_types__kind")
    async def compute_missing_promotion_tenders(self):
        await self.fetch_related("tender_types")
        for register in self:
            kinds = {tender.kind for tender in register.tender_types or []}
            register.missing_promotion_tenders = not {"Gift Card", "Loyalty"} <= kinds

    async def _gift_card_account(self):
        """This register's own gift-card account if it names one, else the company's — the
        same `GiftCard.liability_account` a card sold or spent on a sales order uses."""
        await self.fetch_related("gift_card_account")
        if self.gift_card_account:
            return self.gift_card_account
        return await get_model("GiftCard").liability_account(self.company_id)

    async def _ui_features(cls, register):
        """Tell the register it can take a promotion code.

        The register ships as ONE compiled bundle to every customer, so it cannot infer
        from its own code whether this install has the promotions bridge. Without being
        told it would offer a code button whose backing method does not exist, and quote
        every cart against a discount nothing computes.
        """
        features = await super()._ui_features(register)
        features["promotion_codes"] = True
        return features

    @Model.client_callable
    async def lookup_gift_card(cls, code):
        """Resolve a gift-card code to its id + spendable balance for the register's
        Gift Card tender. Raises if the code is unknown or the card is unusable.

        A promotion code entered here is simply not found — gift cards are their own
        model, so "not a gift card" is no longer a case this has to test for.
        """
        GiftCard = get_model("GiftCard")
        # Elevated: the Cashier reads no gift cards; this answers for the one code the
        # customer handed over, and only its balance leaves.
        with elevate():
            card = await GiftCard.filter(code=(code or "").strip()).first()
            if not card:
                raise UserError(t("Gift card '{code}' not found.", code=code))
            valid, reason = await card.is_valid()
        if not valid:
            raise UserError(t("Gift card '{code}' cannot be used: {reason}", code=code, reason=reason))
        return {"id": card.id, "code": card.code, "balance": float(card.current_balance)}

    @Model.client_callable
    async def lookup_loyalty(cls, register_id, customer_id):
        """The customer's redeemable loyalty balance at this register (points + the
        cash value they're worth), for the Loyalty tender. Empty when the register has
        no program or there's no customer."""
        register = await cls.filter(id=register_id).first()
        if not register:
            raise MissingError("Register not found.")
        # Elevated, like the gift-card lookup: the customer at the till's own balance, which
        # the Cashier needs to take as a tender but holds no loyalty rights to read.
        with elevate():
            program = await get_model("LoyaltyProgram").resolve_for_company(register.company_id)
            if not program or not customer_id:
                return {"points": 0.0, "value": 0.0, "min_redeem_value": 0.0}
            LoyaltyCard = get_model("LoyaltyCard")
            card = await LoyaltyCard.for_contact(customer_id, program)
        points = float(card.points)
        return {
            "points": points,
            "value": float(program.value_of(points)),
            "min_redeem_value": float(program.value_of(program.min_redeem_points)),
        }
