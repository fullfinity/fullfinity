# SPDX-License-Identifier: Apache-2.0
"""A shopper's cart carries their account's payment terms and tax rule.

The cart is created by the storefront, never through the order form, so it used to carry
neither: a zero-rated trade customer checked out with ordinary tax. The pricelist stays
the storefront's own choice (see test_storefront_pricelist_selection).
"""

from fullfinity.engine.base import get_model, get_user_company
from fullfinity.engine.testing import TestCase


class TestCartCarriesTheCustomersTerms(TestCase):
    async def test_a_new_cart(self):
        company = await get_user_company(None)
        terms = await get_model("PaymentTerm").create(name="Trade Terms")
        rule = await get_model("TaxRule").create(name="Trade Zero Rating", company=company.id)
        account = await get_model("Contact").create(
            name="Trade Account Ltd",
            entity_type="Company",
            customer_payment_terms=terms.id,
            tax_rule=rule.id,
        )
        shopper = (
            await get_model("Contact").create(
                name="Trade Shopper",
                email="trade_shopper@example.com",
                entity_type="Person",
                parent=account.id,
            )
        )[0]

        cart = await get_model("SaleOrder").resolve_cart(
            session_id="terms-sess-001", contact=shopper, create=True
        )

        self.assertEqual((cart.payment_terms_id, cart.tax_rule_id), (terms.id, rule.id))
