# SPDX-License-Identifier: Apache-2.0
"""Tests the landed_cost_mrp bridge: a landed cost can target a manufacturing order
and distributes charges over the value of its finished goods.

Run with:
    ./fullfinity-server -c config.yaml -db <db> test --module landed_cost_mrp
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestLandedCostMrp(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Currency = get_model("Currency")
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        ManufacturingOrder = get_model("ManufacturingOrder")
        TransferMove = get_model("TransferMove")

        self.company = await Company.create(name="LCM Co")
        self.currency = await Currency.filter(name="USD").first() or await Currency.filter().first()
        self.production = await Location.create(name="LCM Production", location_type="Production")
        self.stock = await Location.create(name="LCM Stock", location_type="Storage")
        self.warehouse = await Warehouse.create(name="LCM WH", code="LCMWH", company=self.company)

        self.finished = await Product.create(name="LCM Finished", track_inventory=True, tracking="None", cost_price=20.0)
        self.finished_variant = await ProductVariant.filter(product=self.finished).first()
        self.freight = await Product.create(name="LCM Freight", track_inventory=False, is_landed_cost=True)

        self.bom = await Bom.create(product=self.finished.id, quantity=1)
        self.mo = await ManufacturingOrder.create(
            product_variant=self.finished_variant.id,
            bom=self.bom.id,
            quantity=5,
            warehouse=self.warehouse.id,
        )

        # Simulate producing the finished goods into stock (Production -> Stock),
        # tagged with the MO name exactly as the produce flow does.
        await TransferMove.record(
            product_variant=self.finished_variant,
            quantity=5,
            source_location=self.production,
            dest_location=self.stock,
            move_type="Internal",
            origin=self.mo.name,
            unit_cost=20.0,
            skip_stock_level_update=True,
        )

    async def test_landed_cost_targets_manufacturing_order(self):
        LandedCost = get_model("LandedCost")
        LandedCostLine = get_model("LandedCostLine")

        lc = await LandedCost.create(company=self.company, currency=self.currency, applies_to="Manufacturing Orders")
        await lc.update(manufacturing_orders=[["link", self.mo.id]])
        await LandedCostLine.create(
            landed_cost=lc.id, product=self.freight.id, description="Freight", amount=100.0, split_method="By Value"
        )

        await lc.action_validate()

        lc = await LandedCost.filter(id=lc.id).prefetch_related(
            "allocations", "allocations__manufacturing_order", "allocations__product_variant"
        ).first()
        self.assertEqual(lc.state, "Posted")
        allocs = lc.allocations or []
        self.assertEqual(len(allocs), 1)
        alloc = allocs[0]
        self.assertAlmostEqual(alloc.additional_cost, 100.0, places=2)
        self.assertIsNotNone(alloc.manufacturing_order)
        self.assertEqual(alloc.manufacturing_order.id, self.mo.id)
        self.assertEqual(alloc.product_variant.id, self.finished_variant.id)

    async def test_ledger_data_1_a_landed_cost_on_orders_applies_to_orders(self):
        """A landed cost listing manufacturing orders and no receipts applies to
        Manufacturing Orders after the upgrade; one with nothing listed stays on Receipts."""
        from fullfinity.engine.context import env_ctx
        from fullfinity.engine.models import Model
        from fullfinity.modules.landed_cost_mrp.migrations import landed_costs_on_orders_apply_to_orders

        LandedCost = get_model("LandedCost")
        on_orders = await LandedCost.create(company=self.company, currency=self.currency, applies_to="Receipts")
        await on_orders.update(manufacturing_orders=[["link", self.mo.id]])
        empty = await LandedCost.create(company=self.company, currency=self.currency, applies_to="Receipts")
        await Model.flush()

        await landed_costs_on_orders_apply_to_orders(env_ctx.get())
        conn = env_ctx.get().conn
        moved = await conn.fetchrow("SELECT applies_to FROM landedcost WHERE id = $1", on_orders.id)
        kept = await conn.fetchrow("SELECT applies_to FROM landedcost WHERE id = $1", empty.id)
        self.assertEqual(moved["applies_to"], "Manufacturing Orders")
        self.assertEqual(kept["applies_to"], "Receipts")


class TestLandedCostMrpStandard(TestCase):
    """A charge on what a manufacturing order made: folded into goods carried at actual
    cost, and — for goods held at a standard cost — booked as a production variance, the
    account the run's own difference from standard goes to. Stock stays at standard."""

    async def setUp(self):
        Account = get_model("Account")
        CompanyConfig = get_model("CompanyConfig")
        self.currency = await get_model("Currency").filter(name="USD").first()
        self.company = await get_model("Company").create(name="LCMS Co", currency=self.currency.id)
        cid = self.company.id
        self.valuation = await Account.create(name="LCMS Valuation", code="LCMS-VAL", type="Current Assets")
        self.variance = await Account.create(name="LCMS Production Variance", code="LCMS-PV", type="Cost of Revenue")
        self.ppv = await Account.create(name="LCMS Price Variance", code="LCMS-PPV", type="Cost of Revenue")
        self.freight_account = await Account.create(name="LCMS Freight", code="LCMS-FRT", type="Current Liability")
        for account in (self.valuation, self.variance, self.ppv, self.freight_account):
            await account.update(companies=[["link", cid]])
        Mapping = get_model("AccountRoleMapping")
        await Mapping.set_account("production_variance", self.variance, cid)
        await Mapping.set_account("purchase_price_variance", self.ppv, cid)
        sequence = await get_model("Sequence").create(name="LCMS Seq", prefix="LCMS-", next_number=1, size=5)
        journal = await get_model("Journal").create(
            name="LCMS Inventory", type="Miscellaneous", company=cid, currency=self.currency.id,
            numbering_sequence=sequence.id,
        )
        await CompanyConfig.set_value("inventory_journal", journal.id, cid)
        await CompanyConfig.set_value("perpetual_inventory", True, cid)

        self.production = await get_model("Location").create(name="LCMS Production", location_type="Production")
        self.warehouse = await get_model("Warehouse").create(name="LCMS WH", code="LCMS", company=self.company)
        await self.warehouse.fetch_related("location_stock")
        self.stock = self.warehouse.location_stock
        self.freight = await get_model("Product").create(
            name="LCMS Freight", track_inventory=False, is_landed_cost=True
        )

    async def _made(self, method):
        """Five units of a product made by a manufacturing order at 20 each, into stock."""
        category = await get_model("ProductCategory").create(name=f"LCMS {method}", costing_method=method)
        await category.update(stock_valuation_account=self.valuation.id)
        product = await get_model("Product").create(
            name=f"LCMS {method} Finished", track_inventory=True, tracking="None",
            category=category.id, cost_price=20.0,
        )
        variant = await get_model("ProductVariant").filter(product=product).first()
        bom = await get_model("Bom").create(product=product.id, quantity=1)
        mo = await get_model("ManufacturingOrder").create(
            product_variant=variant.id, bom=bom.id, quantity=5, warehouse=self.warehouse.id,
        )
        await get_model("TransferMove").record(
            product_variant=variant, quantity=5, source_location=self.production,
            dest_location=self.stock, move_type="Internal", origin=mo.name, unit_cost=20.0,
            skip_stock_level_update=True,
        )
        return variant, mo

    async def _landed_cost(self, mo, amount):
        lc = await get_model("LandedCost").create(company=self.company, currency=self.currency, applies_to="Manufacturing Orders")
        await lc.update(manufacturing_orders=[["link", mo.id]])
        await get_model("LandedCostLine").create(
            landed_cost=lc.id, product=self.freight.id, description="Freight", amount=amount,
            split_method="By Value", account=self.freight_account.id,
        )
        await lc.action_validate()
        return lc

    async def _gl(self, account):
        lines = await get_model("JournalEntryLine").filter(account=account.id).prefetch_related("entry").all()
        return round(sum(l.debit - l.credit for l in lines if l.entry and l.entry.state == "Posted"), 2)

    async def _open_value(self, variant):
        rows = await get_model("CostLayer").filter(
            product_variant=variant, company=self.company, remaining_qty__gt=0
        ).values_list("remaining_value", flat=True).all()
        return round(sum(float(v or 0) for v in rows), 2)

    async def test_standard_made_goods_book_a_production_variance(self):
        variant, mo = await self._made("Standard")
        before = await self._gl(self.valuation)
        lc = await self._landed_cost(mo, 30.0)
        await lc.fetch_related("allocations")
        self.assertTrue(all(a.booked_as_variance for a in lc.allocations))
        self.assertEqual(await self._open_value(variant), 100.0)  # 5 × standard 20
        self.assertEqual(await self._gl(self.valuation), before)
        self.assertEqual(await self._gl(self.variance), 30.0)
        self.assertEqual(await self._gl(self.ppv), 0.0)

        await lc.action_cancel()
        self.assertEqual(await self._gl(self.variance), 0.0)
        self.assertEqual(await self._open_value(variant), 100.0)

    async def test_fifo_made_goods_absorb_the_charge(self):
        variant, mo = await self._made("FIFO")
        before = await self._gl(self.valuation)
        lc = await self._landed_cost(mo, 30.0)
        await lc.fetch_related("allocations")
        self.assertFalse(any(a.booked_as_variance for a in lc.allocations))
        self.assertEqual(await self._open_value(variant), 130.0)
        self.assertEqual(round(await self._gl(self.valuation) - before, 2), 30.0)
        self.assertEqual(await self._gl(self.variance), 0.0)

