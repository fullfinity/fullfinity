# SPDX-License-Identifier: Apache-2.0
"""Vendor returns and purchase units of measure, valued end to end.

A vendor return used to be recorded as a value-neutral relocation: the goods left the
shelf but not the books — GL valuation, GR/IR and the cost pool all still counted them,
and a layer was written at the vendor's location. A purchase bought by the dozen was
valued at the per-dozen price times the number of UNITS received.

Run with:
    ./fullfinity-server -c config.yaml test --module purchase_inventory_accounting -k test_return_and_uom_valuation
"""

from fullfinity.engine.base import as_company, get_model

from fullfinity.modules.inventory_accounting.tests.test_valuation_integrity import ValuationAuditBase


class TestVendorReturnValuation(ValuationAuditBase):
    async def _return_to_vendor(self, qty):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseReturn = get_model("PurchaseReturn")
        po = await PurchaseOrder.filter(vendor=self.vendor.id).order_by("id DESC").first()
        await po._create_return_draft()
        ret = await PurchaseReturn.filter(purchase_order=po).prefetch_related("lines").first()
        line = [l for l in ret.lines if l.quantity][0]
        await line.update(quantity=qty)
        await ret.action_confirm()
        await ret.fetch_related("shipment")
        await self._validate(ret.shipment)
        return ret.shipment

    async def test_vendor_return_leaves_the_books_against_grir(self):
        CostLayer = get_model("CostLayer")
        await self._receive_po(10, unit_price=8.0)  # Standard 10 → 100 in stock
        valuation_before = await self._gl(self.valuation)
        grir_before = await self._gl(self.grir)

        shipment = await self._return_to_vendor(3)

        self.assertEqual(await self._onhand(), 7.0)
        self.assertEqual(await self._sub(), (70.0, 7.0))
        self.assertEqual(round(await self._gl(self.valuation) - valuation_before, 2), -30.0)
        self.assertEqual(round(await self._gl(self.grir) - grir_before, 2), 30.0)
        self.assertEqual(await self._gl(self.valuation), 70.0)
        # No layer is ever written where the company holds no stock.
        await shipment.fetch_related("dest_location")
        self.assertEqual(shipment.dest_location.location_type, "Supplier")
        self.assertFalse(
            await CostLayer.filter(product_variant=self.variant, location=shipment.dest_location).exists()
        )

    async def test_vendor_return_goes_back_at_the_receipt_cost_under_average(self):
        await self._variant("Average", cost=10.0)
        await self._receive_po(10, unit_price=8.0)   # 10 @ 8
        await self._receive_po(10, unit_price=12.0)  # 10 @ 12 → average 10
        await self._return_to_vendor(5)              # the 12s go back at 12

        self.assertEqual(await self._sub(), (140.0, 15.0))
        self.assertEqual(await self._gl(self.valuation), 140.0)
        self.assertEqual(await self._gl(self.grir), -140.0)


class TestPurchaseUnitOfMeasure(ValuationAuditBase):
    async def test_a_dozen_bought_at_120_is_worth_120(self):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Transfer = get_model("Transfer")
        await self._variant("Average", cost=10.0)
        dozen = await get_model("UoM").filter(identifier="uom_dozen").first()
        po = await PurchaseOrder.create(
            vendor=self.vendor.id, company=self.company.id, operation_type=self.receipt_type.id,
        )
        await PurchaseOrderLine.create(
            order=po.id, display_type="Product", description="dz",
            product_variant=self.variant.id, quantity=1, uom=dozen.id, unit_price=120.0,
        )
        await po.action_confirm()
        await self._validate(await Transfer.filter(origin=po.name).first())

        self.assertEqual(await self._onhand(), 12.0)
        self.assertEqual(await self._sub(), (120.0, 12.0))
        self.assertEqual(await self._gl(self.valuation), 120.0)
        with as_company(self.company.id):
            self.assertAlmostEqual(float(await self.variant.get_cost_price()), 10.0, places=2)

    async def test_half_a_dozen_sent_back_is_six_units(self):
        """A return states its quantity in the order line's unit. Half a dozen of a line
        bought by the dozen is six units going back — the shipment used to ask for half of
        one unit, the dozen's quantity under the product's unit (found by the independent
        costing proof's unit-of-measure scenarios, tests/book_proofs.py `costing_math`)."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        PurchaseReturn = get_model("PurchaseReturn")
        Transfer = get_model("Transfer")
        await self._variant("FIFO", cost=10.0)
        dozen = await get_model("UoM").filter(identifier="uom_dozen").first()
        po = await PurchaseOrder.create(
            vendor=self.vendor.id, company=self.company.id, operation_type=self.receipt_type.id,
        )
        line = await PurchaseOrderLine.create(
            order=po.id, display_type="Product", description="dz",
            product_variant=self.variant.id, quantity=2, uom=dozen.id, unit_price=120.0,
        )
        await po.action_confirm()
        await self._validate(await Transfer.filter(origin=po.name).first())
        self.assertEqual(await self._onhand(), 24.0)

        await po._create_return_draft(line_qty_map={line.id: 0.5})
        ret = await PurchaseReturn.filter(purchase_order=po).first()
        await ret.action_confirm()
        await ret.fetch_related("shipment")
        await self._validate(ret.shipment)

        self.assertEqual(await self._onhand(), 18.0)
        self.assertEqual(await self._sub(), (180.0, 18.0))  # six units back at 10 each

    async def test_return_wizard_counts_in_the_order_lines_unit(self):
        """The Return Items grid counts a line bought by the dozen in dozens — and says so."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Transfer = get_model("Transfer")
        await self._variant("FIFO", cost=10.0)
        dozen = await get_model("UoM").filter(identifier="uom_dozen").first()
        po = await PurchaseOrder.create(
            vendor=self.vendor.id, company=self.company.id, operation_type=self.receipt_type.id,
        )
        await PurchaseOrderLine.create(
            order=po.id, display_type="Product", description="dz",
            product_variant=self.variant.id, quantity=2, uom=dozen.id, unit_price=120.0,
        )
        await po.action_confirm()
        await self._validate(await Transfer.filter(origin=po.name).first())
        wizard = await get_model("PurchaseReturnWizard").new({}, ctx={"active_id": po.id})
        row = wizard.lines[0]
        self.assertAlmostEqual(row.returnable, 2.0, places=3)
        await row.fetch_related("uom")
        self.assertEqual(row.uom.id, dozen.id)

    async def test_half_a_pack_goes_back_while_the_rest_is_reserved(self):
        """A vendor return reserves what it sends back. It used to reserve nothing (every
        return was treated as goods coming IN, with no stock to hold), so a delivery
        confirmed after it promised the same units and the return could never ship — "12
        units are reserved for other documents" (found by the year-end simulation, on half a
        pack of six). The return's three units are its own; the delivery gets the other nine."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        PurchaseReturn = get_model("PurchaseReturn")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        UoM = get_model("UoM")
        await self._variant("Average", cost=10.0)
        unit = await UoM.filter(identifier="uom_unit").first()
        pack = (await UoM.create(name="Pack of 6 (test)", category=unit.category_id, factor=6.0, rounding=0.01))[0]
        po = await PurchaseOrder.create(
            vendor=self.vendor.id, company=self.company.id, operation_type=self.receipt_type.id,
        )
        line = await PurchaseOrderLine.create(
            order=po.id, display_type="Product", description="pk",
            product_variant=self.variant.id, quantity=2, uom=pack.id, unit_price=60.0,
        )
        await po.action_confirm()
        await self._validate(await Transfer.filter(origin=po.name).first())
        self.assertEqual(await self._onhand(), 12.0)

        await po._create_return_draft(line_qty_map={line.id: 0.5})
        ret = await PurchaseReturn.filter(purchase_order=po).first()
        await ret.action_confirm()
        await ret.fetch_related("shipment")
        # Everything else on hand goes to a customer delivery, reserved now.
        delivery = (await Transfer.create(
            transfer_type=self.delivery_type.id, warehouse=self.warehouse.id, origin="other demand",
        ))[0]
        await TransferPlan.create(transfer=delivery.id, product_variant=self.variant.id, quantity=12)
        await delivery.action_confirm()

        await self._validate(ret.shipment)
        self.assertEqual(await self._onhand(), 9.0)
