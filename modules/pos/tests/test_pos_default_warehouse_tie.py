# SPDX-License-Identifier: Apache-2.0
"""A new register sells from the company's MAIN warehouse when two share a sequence."""
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import as_company, get_model


class TestRegisterDefaultWarehouseTie(TestCase):

    async def test_new_register_defaults_to_the_oldest_of_tied_warehouses(self):
        Warehouse = get_model("Warehouse")
        company = await get_model("Company").create(name="Tie Co POS")
        main = await Warehouse.main_for_company(company.id)
        if main is None:
            main = await Warehouse.create(name="Tie Main", code="TIEM", company=company.id)
        await Warehouse.create(name="Aardvark Depot", code="TIED", company=company.id, sequence=main.sequence)
        # Re-coding the main warehouse after the depot exists gives its live row a later
        # position (an indexed column, so a new tuple and new index entries) — an ORDER BY
        # that leaves the tie to the database then meets the depot first.
        await main.update(code="ZMAIN")

        with as_company(company.id):
            register = await get_model("PosRegister").new({})
        self.assertEqual(register.warehouse.id, main.id)
