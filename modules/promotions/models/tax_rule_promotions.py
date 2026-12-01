# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class TaxRulePromotions(Model):
    """A gift card is sold without tax, on every path that sells one.

    Selling a card is taking money the customer will spend later — a liability, not a
    supply — so the tax falls when the card is SPENT on taxed goods. The register already
    sold cards untaxed; a sales order charged the card product's taxes, so the same card
    cost more over the counter of an order desk than at the till.

    Answered here because `line_taxes` is the one place every line model — order line,
    invoice line, register line, the shop — asks which taxes a product carries.
    """

    __inherit__ = "TaxRule"

    async def line_taxes(cls, variant, side: str, rule=None) -> list:
        if side == "Sale" and await get_model("GiftCard").sells_a_card(variant):
            return []
        return await super().line_taxes(variant, side, rule)
