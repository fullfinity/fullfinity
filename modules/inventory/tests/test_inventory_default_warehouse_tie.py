# SPDX-License-Identifier: Apache-2.0
"""A new record defaults to the company's MAIN warehouse when two share a sequence.

The demo ships Main Warehouse and East Coast Depot both at sequence 10. Every default that
picked "lowest sequence" by hand left that tie to the database, and the database is free to
answer with the depot — so a scrap or a count opened against a location holding none of the
stock. `Warehouse.main_for_company` breaks the tie on the OLDEST warehouse; these pin that
the user-facing defaults go through it.
"""
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import as_company, get_model


async def stage_tied_warehouses(name):
    """A fresh company whose main warehouse is tied on sequence with a newer depot.

    The main warehouse is re-coded after the depot exists — an indexed column, so a new
    tuple and new index entries — which puts its live row AFTER the depot's: an `ORDER BY
    sequence LIMIT 1` that leaves the tie to the database then meets the depot first. So a hand-written default fails here
    deterministically instead of passing on insertion order. Returns (company, main)."""
    Warehouse = get_model("Warehouse")
    company = await get_model("Company").create(name=name)
    main = await Warehouse.main_for_company(company.id)
    if main is None:
        main = await Warehouse.create(name=f"{name} Main", code="TIEM", company=company.id)
    await Warehouse.create(name="Aardvark Depot", code="TIED", company=company.id, sequence=main.sequence)
    await main.update(code="ZMAIN")
    await main.fetch_related("location_stock")
    return company, main


class TestDefaultWarehouseTie(TestCase):

    async def test_the_resolver_picks_the_oldest(self):
        company, main = await stage_tied_warehouses("Tie Co Resolver")
        self.assertEqual((await get_model("Warehouse").main_for_company(company.id)).id, main.id)

    async def test_scrap_defaults_to_the_main_warehouse_stock(self):
        company, main = await stage_tied_warehouses("Tie Co Scrap")
        with as_company(company.id):
            scrap = await get_model("ScrapOrder").new({})
        self.assertEqual(scrap.source_location.id, main.location_stock.id)

    async def test_count_defaults_to_the_main_warehouse_stock(self):
        company, main = await stage_tied_warehouses("Tie Co Count")
        with as_company(company.id):
            count = await get_model("InventoryCount").new({})
        self.assertEqual(count.location.id, main.location_stock.id)

    async def test_batch_defaults_to_the_main_warehouse(self):
        company, main = await stage_tied_warehouses("Tie Co Batch")
        with as_company(company.id):
            batch = await get_model("PickingBatch").new({})
        self.assertEqual(batch.warehouse.id, main.id)
