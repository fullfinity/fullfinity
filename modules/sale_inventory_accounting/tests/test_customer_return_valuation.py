# SPDX-License-Identifier: Apache-2.0
"""Customer returns and sale units of measure against Deferred COGS.

A customer return is received on an ordinary inbound transfer, and was booked like a
purchase — Dr Stock / Cr GR/IR at today's cost — so the delivery's Deferred COGS was
never cleared and GR/IR carried a liability nobody owed. Recognition multiplied a
per-unit layer cost by a quantity in the unit the line was SOLD in, so a dozen sold
recognized the cost of one unit.

Run with:
    ./fullfinity-server -c config.yaml test --module sale_inventory_accounting -k test_customer_return_valuation
"""

from fullfinity.engine.base import get_model

from fullfinity.modules.sale_inventory_accounting.tests.test_deferred_cogs import DeferredCogsBase


class TestCustomerReturnValuation(DeferredCogsBase):
    async def _return_all(self, order):
        SaleReturn = get_model("SaleReturn")
        TransferLine = get_model("TransferLine")
        await order._create_return_draft()
        ret = await SaleReturn.filter(sale_order=order).first()
        await ret.action_confirm()
        await ret.fetch_related("receipt")
        receipt = ret.receipt
        self.assertIsNotNone(receipt)
        for line in await TransferLine.filter(transfer=receipt).all():
            await line.update(done_qty=line.planned_qty)
        await receipt.action_validate()
        return receipt

    async def test_return_of_an_uninvoiced_delivery_clears_deferred_cogs(self):
        order = await self._order(qty=4)
        await self._deliver(order)
        self.assertAlmostEqual(await self._balance(self.deferred), 40.0, places=2)
        # The standard moves on before the goods come back. They return at what they
        # shipped at — so the Deferred COGS the delivery booked is cleared exactly — and are
        # then restated at the standard now in force: the 4 × 2 is a revaluation.
        await self.product.update(cost_price=12.0)

        await self._return_all(order)

        self.assertAlmostEqual(await self._balance(self.valuation), 8.0, places=2)
        self.assertAlmostEqual(await self._balance(self.deferred), 0.0, places=2)
        self.assertAlmostEqual(await self._balance(self.grni), 0.0, places=2)
        self.assertAlmostEqual(await self._balance(self.cogs), 0.0, places=2)
        self.assertAlmostEqual(await self._balance(self.adjustment), -8.0, places=2)
        CostLayer = get_model("CostLayer")
        held = await CostLayer.filter(product_variant=self.variant, remaining_qty__gt=0).all()
        self.assertEqual(
            [(l.remaining_qty, l.remaining_value) for l in held], [(4.0, 48.0)],
            "returned stock is carried at the standard in force",
        )

    async def test_return_of_an_invoiced_delivery_unwinds_cogs(self):
        order = await self._order(qty=4)
        await self._deliver(order)
        await self._invoice(order)
        self.assertAlmostEqual(await self._balance(self.cogs), 40.0, places=2)

        await self._return_all(order)

        self.assertAlmostEqual(await self._balance(self.valuation), 0.0, places=2)
        self.assertAlmostEqual(await self._balance(self.deferred), 0.0, places=2)
        self.assertAlmostEqual(await self._balance(self.cogs), 0.0, places=2)
        self.assertAlmostEqual(await self._balance(self.grni), 0.0, places=2)


class TestRecognitionUnitOfMeasure(DeferredCogsBase):
    async def test_a_dozen_sold_recognizes_twelve_units_of_cost(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        dozen = await get_model("UoM").filter(identifier="uom_dozen").first()
        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="DC Widget dozen",
            product_variant=self.variant.id, quantity=1, uom=dozen.id, unit_price=200.0,
        )
        await order.action_confirm()
        order = await SaleOrder.filter(id=order.id).first()
        await self._deliver(order)
        self.assertAlmostEqual(await self._balance(self.deferred), 120.0, places=2)

        await self._invoice(order)

        self.assertAlmostEqual(await self._balance(self.cogs), 120.0, places=2)
        self.assertAlmostEqual(await self._balance(self.deferred), 0.0, places=2)

    async def test_half_a_dozen_returned_is_six_units(self):
        """A return states its quantity in the order line's unit: half a dozen of a line
        sold by the dozen is six units coming back, at what they shipped at. The receipt
        used to ask for half of one unit (found by the independent costing proof's
        unit-of-measure scenarios, tests/book_proofs.py `costing_math`)."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        SaleReturn = get_model("SaleReturn")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")
        dozen = await get_model("UoM").filter(identifier="uom_dozen").first()
        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        line = await SaleOrderLine.create(
            order=order.id, display_type="Product", description="DC Widget dozen",
            product_variant=self.variant.id, quantity=1, uom=dozen.id, unit_price=200.0,
        )
        await order.action_confirm()
        order = await SaleOrder.filter(id=order.id).first()
        await self._deliver(order)
        before = await StockLevel.filter(product_variant=self.variant).sum("quantity")
        self.assertAlmostEqual(await self._balance(self.deferred), 120.0, places=2)

        await order._create_return_draft(line_qty_map={line.id: 0.5})
        ret = await SaleReturn.filter(sale_order=order).first()
        await ret.action_confirm()
        await ret.fetch_related("receipt")
        for tl in await TransferLine.filter(transfer=ret.receipt).all():
            await tl.update(done_qty=tl.planned_qty)
        await ret.receipt.action_validate()

        after = await StockLevel.filter(product_variant=self.variant).sum("quantity")
        self.assertAlmostEqual(float(after) - float(before), 6.0, places=3)
        self.assertAlmostEqual(await self._balance(self.deferred), 60.0, places=2)

    async def test_return_wizard_counts_in_the_order_lines_unit(self):
        """The Return Items grid counts a dozen-sold line in dozens — and says so."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        dozen = await get_model("UoM").filter(identifier="uom_dozen").first()
        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="DC Widget dozen",
            product_variant=self.variant.id, quantity=1, uom=dozen.id, unit_price=200.0,
        )
        await order.action_confirm()
        order = await SaleOrder.filter(id=order.id).first()
        await self._deliver(order)
        wizard = await get_model("SaleReturnWizard").new({}, ctx={"active_id": order.id})
        row = wizard.lines[0]
        self.assertAlmostEqual(row.returnable, 1.0, places=3)
        await row.fetch_related("uom")
        self.assertEqual(row.uom.id, dozen.id)
