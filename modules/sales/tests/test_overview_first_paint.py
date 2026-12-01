# SPDX-License-Identifier: Apache-2.0
"""An Overview's first paint carries what a new record holds — field defaults included.

The action payload a transient screen first draws from was built from `_default_get` alone,
while the endpoint that re-reads it ran the full new-record path. A value given as a field
`default=` (the Overview's currency) reached one and not the other, and every amount on the
first paint rendered with no symbol.

Run: ./fullfinity-server -c config.yaml test --module sales -k test_overview_first_paint
"""

from fullfinity.engine.action_builder import get_action
from fullfinity.engine.base import get_user_company_currency
from fullfinity.engine.testing import TestCase


class OverviewFirstPaintTest(TestCase):
    async def test_the_first_paint_carries_the_currency_and_the_figures(self):
        action = await get_action(identifier="sales_overview_action")
        defaults = action["defaults"]
        currency = defaults.get("currency") or {}
        expected = await get_user_company_currency(None)
        self.assertEqual(currency.get("id"), expected.id)
        # The tiles format from the currency's own symbol and rounding.
        self.assertEqual(currency.get("symbol"), expected.symbol)
        self.assertIn("quotation_value", defaults)
