# SPDX-License-Identifier: Apache-2.0
"""The stock ledger and the general ledger tell the same story — to the cent.

Each test drives a flow that used to leave the subledger (Σ cost-layer value) and the stock
valuation account disagreeing with each other or with the goods actually on hand, and
asserts the correct figures. `ValuationAuditBase` is shared with the bridges' own tests
(purchase, sale, landed cost), which drive the flows they own.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory_accounting -k test_valuation_integrity
"""

from fullfinity.engine.base import as_company, get_model

from fullfinity.modules.inventory_accounting.tests.test_perpetual_e2e import PerpetualE2EBase


class ValuationAuditBase(PerpetualE2EBase):
    async def _gl(self, account):
        """Posted balance (debit − credit) of an account."""
        JournalEntryLine = get_model("JournalEntryLine")
        lines = await JournalEntryLine.filter(account=account.id).prefetch_related("entry").all()
        return round(
            sum(line.debit - line.credit for line in lines if line.entry and line.entry.state == "Posted"), 2
        )

    async def _sub(self, variant=None, company=None):
        """(Σ layer value, Σ open quantity) for a variant in a company."""
        CostLayer = get_model("CostLayer")
        rows = await CostLayer.filter(
            product_variant=variant or self.variant, company=company or self.company
        ).values_list("total_cost", "remaining_qty").all()
        return (
            round(sum(float(r[0] or 0) for r in rows), 2),
            round(sum(float(r[1] or 0) for r in rows), 3),
        )

    async def _onhand(self, variant=None):
        StockLevel = get_model("StockLevel")
        return (
            await StockLevel.filter(
                product_variant=variant or self.variant, location__location_type="Storage"
            ).sum("quantity")
        ) or 0.0

    async def _variant(self, method, cost=10.0, **product_vals):
        """A fresh product whose category runs ``method``, posting to the test accounts."""
        ProductCategory = get_model("ProductCategory")
        Product = get_model("Product")
        category = await ProductCategory.create(name=f"Audit {method}", costing_method=method)
        await category.update(
            stock_valuation_account=self.valuation.id, grni_account=self.grir.id,
            stock_adjustment_account=self.adjustment.id, expense_account=self.cogs.id,
            deferred_cogs_account=self.deferred.id,
        )
        product = await Product.create(
            name=f"Audit {method} item", track_inventory=True, tracking="None",
            category=category.id, cost_price=cost, **product_vals,
        )
        self.variant = await get_model("ProductVariant").filter(product=product).first()
        return self.variant


class TestValuationIntegrity(ValuationAuditBase):
    async def test_average_cost_is_kept_per_company(self):
        """Company A's average must not move when company B buys the same product dearer —
        nor depend on which companies the person recording the move has selected."""
        Company = get_model("Company")
        Warehouse = get_model("Warehouse")
        TransferMove = get_model("TransferMove")
        CompanyConfig = get_model("CompanyConfig")
        await self._variant("Average", cost=10.0)

        company_b = await Company.create(name="Audit B Co")
        await company_b.update(currency=self.currency.id)
        await CompanyConfig.set_value("perpetual_inventory", True, company_b.id)
        await CompanyConfig.set_value("inventory_journal", self.journal.id, company_b.id)
        for account in (self.valuation, self.grir, self.cogs, self.deferred, self.adjustment):
            await account.update(companies=[["link", company_b.id]])
        warehouse_b = await Warehouse.create(name="Audit B WH", code="ABW", company=company_b)
        await warehouse_b.fetch_related("location_stock")

        await TransferMove.record(
            product_variant=self.variant, quantity=10, source_location=self.supplier_loc,
            dest_location=self.stock_loc, move_type="Receipt", unit_cost=10.0,
        )
        await TransferMove.record(
            product_variant=self.variant, quantity=10, source_location=self.supplier_loc,
            dest_location=warehouse_b.location_stock, move_type="Receipt", unit_cost=30.0,
        )
        await TransferMove.record(
            product_variant=self.variant, quantity=10, source_location=self.stock_loc,
            dest_location=self.customer_loc, move_type="Delivery",
        )
        self.assertEqual(await self._sub(company=self.company), (0.0, 0.0))
        self.assertEqual(await self._sub(company=company_b), (300.0, 10.0))

    async def test_receipt_after_negative_stock_settles_the_shortfall(self):
        """10 @ 10 in, 12 out (2 short, issued at 10), 5 @ 20 in: the first 2 of the 5 fill
        the hole, so 3 are on hand at 20 = 60, and the 20 the short units really cost
        beyond what they were issued at is cost of sales."""
        TransferMove = get_model("TransferMove")
        await self._variant("Average", cost=10.0, allow_negative_stock=True)
        await TransferMove.record(
            product_variant=self.variant, quantity=10, source_location=self.supplier_loc,
            dest_location=self.stock_loc, move_type="Receipt", unit_cost=10.0,
        )
        await TransferMove.record(
            product_variant=self.variant, quantity=12, source_location=self.stock_loc,
            dest_location=self.customer_loc, move_type="Delivery", allow_negative=True,
        )
        await TransferMove.record(
            product_variant=self.variant, quantity=5, source_location=self.supplier_loc,
            dest_location=self.stock_loc, move_type="Receipt", unit_cost=20.0,
        )
        self.assertEqual(await self._onhand(), 3.0)
        self.assertEqual(await self._sub(), (60.0, 3.0))
        self.assertEqual(await self._gl(self.valuation), 60.0)
        self.assertEqual(await self._gl(self.cogs), 140.0)
        # The average is the company's own — read it as that company.
        with as_company(self.company.id):
            self.assertAlmostEqual(float(await self.variant.get_cost_price()), 20.0, places=2)

    async def test_fully_consumed_layer_leaves_no_cent_behind(self):
        """3 units bought for 10.00 and sold one at a time under FIFO: nothing is left."""
        TransferMove = get_model("TransferMove")
        await self._variant("FIFO", cost=10.0)
        await TransferMove.record(
            product_variant=self.variant, quantity=3, source_location=self.supplier_loc,
            dest_location=self.stock_loc, move_type="Receipt", unit_cost=10.0 / 3,
        )
        for _ in range(3):
            await TransferMove.record(
                product_variant=self.variant, quantity=1, source_location=self.stock_loc,
                dest_location=self.customer_loc, move_type="Delivery",
            )
        self.assertEqual(await self._sub(), (0.0, 0.0))
        self.assertEqual(await self._gl(self.valuation), 0.0)
        self.assertEqual(await self._gl(self.cogs), 10.0)

    async def test_average_pool_emptied_leaves_no_cent_behind(self):
        TransferMove = get_model("TransferMove")
        await self._variant("Average", cost=10.0)
        await TransferMove.record(
            product_variant=self.variant, quantity=3, source_location=self.supplier_loc,
            dest_location=self.stock_loc, move_type="Receipt", unit_cost=10.0 / 3,
        )
        for _ in range(3):
            await TransferMove.record(
                product_variant=self.variant, quantity=1, source_location=self.stock_loc,
                dest_location=self.customer_loc, move_type="Delivery",
            )
        self.assertEqual(await self._sub(), (0.0, 0.0))
        self.assertEqual(await self._gl(self.valuation), 0.0)


class TestNegativeStockThroughARelocation(ValuationAuditBase):
    async def test_put_away_into_a_location_below_zero_fills_the_hole(self):
        """Picked before any were there (5 out of stock, to packing, then shipped at the
        standing cost of 10), then 8 received at 12 into the input zone and put away into
        stock. The put-away fills the 5-unit hole like a receipt straight into stock would:
        3 are on hand at 12 = 36, and the 10 the shipped units really cost beyond what they
        were issued at is cost of sales. Mirrored as a plain relocation, the put-away
        reopened all 8 units — open layers held 8 while 3 were on hand — and the issue was
        never trued up."""
        TransferMove = get_model("TransferMove")
        Location = get_model("Location")
        await self._variant("FIFO", cost=10.0, allow_negative_stock=True)
        # Packing and input zones of the same warehouse, as a three-step route has.
        pack = await Location.create(name="E2E Pack", location_type="Storage", parent=self.stock_loc.parent_id,
                                     warehouse=self.warehouse.id)
        dock = await Location.create(name="E2E Input", location_type="Storage", parent=self.stock_loc.parent_id,
                                     warehouse=self.warehouse.id)
        await TransferMove.record(
            product_variant=self.variant, quantity=5, source_location=self.stock_loc,
            dest_location=pack, move_type="Internal", allow_negative=True,
        )
        await TransferMove.record(
            product_variant=self.variant, quantity=5, source_location=pack,
            dest_location=self.customer_loc, move_type="Delivery",
        )
        await TransferMove.record(
            product_variant=self.variant, quantity=8, source_location=self.supplier_loc,
            dest_location=dock, move_type="Receipt", unit_cost=12.0,
        )
        await TransferMove.record(
            product_variant=self.variant, quantity=8, source_location=dock,
            dest_location=self.stock_loc, move_type="Internal",
        )
        layers = [
            (l.move_type, l.location_id, l.quantity, l.total_cost, l.remaining_qty, l.remaining_value, l.company_id)
            for l in await get_model("CostLayer").filter(product_variant=self.variant).order_by("id").all()
        ]
        self.assertEqual(await self._onhand(), 3.0, layers)
        self.assertEqual(await self._sub(), (36.0, 3.0), layers)
        self.assertEqual(await self._gl(self.valuation), 36.0)
        self.assertEqual(await self._gl(self.cogs), 60.0)
