# SPDX-License-Identifier: Apache-2.0
"""Rental → Reports groups lines by the order's date and agent, which a pivot can only do
through stored columns — so the line carries both, and they follow the order.

Run with:
    ./fullfinity-server -c config.yaml test --module rental -k test_rental_reports
"""
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.modules.rental.tests.test_rental_lifecycle import RentalTestBase


class RentalReportsTest(RentalTestBase):
    async def test_a_line_reports_under_its_orders_date_and_agent(self):
        order, _variant = await self._order()
        line = await self._line(order)
        self.assertEqual(line.order_date, order.date)
        self.assertEqual(line.order_user_id, order.user_id)

        await order.update(date=date(2026, 3, 2))
        line = await self._line(order)
        self.assertEqual(line.order_date, date(2026, 3, 2))

    async def test_the_report_actions_open(self):
        from fullfinity.engine.action_builder import get_action

        for identifier in ("rental_reports_action", "rental_order_reports_action"):
            action = await get_action(identifier=identifier)
            self.assertTrue(action, identifier)

