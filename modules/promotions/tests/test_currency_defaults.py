# SPDX-License-Identifier: Apache-2.0
"""A gift card and a promotion are always IN a currency — their own company's unless stated.

Both used to leave it blank. The balance then rendered as a bare number, and a gift card with
no currency skipped the check that it matches the order it is spent on — so it spent at face
value against an order in any currency.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, get_user_company, get_company_currency


class TestCurrencyDefaults(TestCase):
    async def _foreign_company(self):
        currency = await get_model("Currency").create(name="XTS", symbol="¤", position="Before")
        company = await get_model("Company").create(name="Foreign Subsidiary", currency=currency)
        return company, currency

    async def test_a_gift_card_takes_its_own_companys_currency(self):
        company, currency = await self._foreign_company()
        card = await get_model("GiftCard").create(
            code="CUR-FOREIGN", initial_balance=50.0, company=company.id
        )
        await card.fetch_related("currency")
        self.assertEqual(card.currency.id, currency.id)

    async def test_with_no_company_named_it_takes_the_acting_companys(self):
        card = await get_model("GiftCard").create(code="CUR-HOME", initial_balance=50.0)
        acting = await get_user_company(None)
        await acting.fetch_related("currency")
        await card.fetch_related("currency")
        self.assertEqual(card.currency.id, acting.currency.id)

    async def test_a_promotion_takes_its_own_companys_currency(self):
        company, currency = await self._foreign_company()
        promotion = await get_model("Promotion").create(
            name="Foreign Promo", code="CUR-PROMO", company=company.id, discount_type="Fixed Amount",
            discount_amount=5.0,
        )
        await promotion.fetch_related("currency")
        self.assertEqual(promotion.currency.id, currency.id)

    async def test_the_helper_reads_a_persisted_records_own_company(self):
        """What an upgrade's backfill relies on: evaluated against an EXISTING row, the
        default answers with that row's company, not with whoever is acting."""
        company, currency = await self._foreign_company()
        card = await get_model("GiftCard").create(
            code="CUR-BACKFILL", initial_balance=10.0, company=company.id
        )
        reread = await get_model("GiftCard").filter(id=card.id).first()
        self.assertEqual((await get_company_currency(reread)).id, currency.id)
