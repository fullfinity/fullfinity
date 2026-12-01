# SPDX-License-Identifier: Apache-2.0
"""A new sales order ships from the company's MAIN warehouse when two share a sequence.

Found by a screenshot rebuild: the demo's Main Warehouse and East Coast Depot are both at
sequence 10, the order's default left the tie to the database, and an order shipped from the
depot — which held none of the stock — while the stock sat in Main.
"""
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import as_company, get_model


class TestSaleOrderDefaultWarehouseTie(TestCase):

    async def test_new_order_defaults_to_the_oldest_of_tied_warehouses(self):
        Warehouse = get_model("Warehouse")
        company = await get_model("Company").create(name="Tie Co Sales")
        main = await Warehouse.main_for_company(company.id)
        if main is None:
            main = await Warehouse.create(name="Tie Main", code="TIEM", company=company.id)
        await Warehouse.create(name="Aardvark Depot", code="TIED", company=company.id, sequence=main.sequence)
        # Re-coding the main warehouse after the depot exists gives its live row a later
        # position (an indexed column, so a new tuple and new index entries) — an ORDER BY
        # that leaves the tie to the database then meets the depot first.
        await main.update(code="ZMAIN")

        with as_company(company.id):
            order = await get_model("SaleOrder").new({})
        self.assertEqual(order.warehouse.id, main.id)
