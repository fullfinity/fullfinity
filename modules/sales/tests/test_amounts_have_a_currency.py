# SPDX-License-Identifier: Apache-2.0
"""Every amount sales shows reaches the browser WITH its currency.

A Monetary takes its symbol and its rounding from its currency; one that arrives without it
renders as a bare number at two decimals, with no error anywhere. These open each screen the
way the browser does — through the wizard endpoint, which serializes what the client gets —
and check the currency is in the payload, not merely declared on the model.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_user_company_currency
from fullfinity.engine.api.api import _get_wizard_metadata

from fullfinity.modules.sales.tests.test_sale_return import SaleReturnTestBase


def _currency_id(value):
    return value.get("id") if isinstance(value, dict) else value


class TestReturnWizardAmounts(SaleReturnTestBase):
    async def test_the_return_wizard_and_its_lines_carry_the_orders_currency(self):
        order = await self._confirmed_order()
        await self._mark_delivered(order, 5)
        await order.fetch_related("currency")
        meta = await _get_wizard_metadata("SaleReturnWizard", {"active_id": order.id})
        defaults = meta["defaults"]
        self.assertEqual(_currency_id(defaults.get("currency")), order.currency.id)
        lines = defaults.get("lines") or []
        self.assertTrue(lines, "a confirmed order has a returnable line")
        for line in lines:
            self.assertEqual(
                _currency_id(line.get("currency")), order.currency.id,
                "each line's unit price is in the order's currency",
            )


class TestSalesOverviewAmounts(TestCase):
    async def test_the_overview_opens_in_the_acting_companys_currency(self):
        meta = await _get_wizard_metadata("SalesOverview", {})
        expected = await get_user_company_currency(None)
        self.assertEqual(_currency_id(meta["defaults"].get("currency")), expected.id)
