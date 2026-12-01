# SPDX-License-Identifier: Apache-2.0
"""Buying assembly from a vendor is one commercial document with a production record
behind it.

Naming an assembler on a bill used to mean nothing outside manufacturing: no order
reached them, no components were shipped to them, and receiving the goods they built
told nobody that the parts on their bench had been used. The purchase order is the only
document either side agreed to, so it is the one that starts the work and, on receipt,
records what the work consumed.
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class SubcontractPurchaseBase(TestCase):
    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")
        Currency = get_model("Currency")
        Contact = get_model("Contact")
        StockLevel = get_model("StockLevel")

        self.currency = await Currency.filter(name="USD").first()
        if not self.currency:
            self.currency = (await Currency.create(name="USD", symbol="$", rounding=0.01))[0]
        self.company = (await Company.create(
            name="Subcontracting Co", currency=self.currency
        ))[0]
        # The warehouse a company is given on creation — creating a second one by hand
        # collides with its auto-derived code ("Subcontracting Co Warehouse" -> SCW).
        self.warehouse = await Warehouse.filter(company=self.company.id).first()
        await self.warehouse.fetch_related("location_stock")
        self.stock_location = self.warehouse.location_stock

        self.assembler = (await Contact.create(name="Bench Assembly Ltd", is_vendor=True))[0]

        self.component = (await Product.create(
            name="Sub Component", track_inventory=True, company=self.company
        ))[0]
        self.component_variant = await ProductVariant.filter(
            product=self.component, active=True
        ).first()
        await StockLevel.create(
            product_variant=self.component_variant.id,
            location=self.stock_location.id,
            quantity=100.0,
        )

        self.assembled = (await Product.create(
            name="Bench Assembled Unit",
            track_inventory=True,
            purchase_allowed=True,
            company=self.company,
        ))[0]
        self.assembled_variant = await ProductVariant.filter(
            product=self.assembled, active=True
        ).first()
        self.bom = (await Bom.create(
            product=self.assembled, quantity=1.0, subcontractor=self.assembler
        ))[0]
        await BomLine.create(
            bom=self.bom.id, component_variant=self.component_variant.id, quantity=2.0
        )

    async def _order(self, quantity=5.0):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        TransferType = get_model("TransferType")

        receipt_type = await TransferType.filter(
            direction="Inbound", warehouse=self.warehouse.id
        ).first()
        po = (await PurchaseOrder.create(
            vendor=self.assembler.id,
            company=self.company.id,
            currency=self.currency.id,
            operation_type=receipt_type.id if receipt_type else None,
        ))[0]
        await PurchaseOrderLine.create(
            order=po.id,
            product_variant=self.assembled_variant.id,
            description=self.assembled.name,
            quantity=quantity,
            unit_price=25.0,
        )
        return await PurchaseOrder.filter(id=po.id).first()

    async def _subcontract_orders(self, po):
        ManufacturingOrder = get_model("ManufacturingOrder")
        return await ManufacturingOrder.filter(
            subcontract_purchase_order=po.id
        ).order_by("id ASC").all()

    async def _on_hand(self, variant, location=None):
        StockLevel = get_model("StockLevel")
        return (
            await StockLevel.filter(
                product_variant=variant.id,
                location=(location or self.stock_location).id,
            ).sum("quantity")
            or 0
        )


class TestConfirmingTheOrderStartsTheWork(SubcontractPurchaseBase):

    async def test_confirming_raises_the_production_the_vendor_will_do(self):
        po = await self._order(quantity=5.0)
        await po.action_confirm()

        orders = await self._subcontract_orders(po)
        self.assertEqual(len(orders), 1, "the order the assembler is building was not raised")
        self.assertEqual(orders[0].quantity, 5.0)
        self.assertEqual(orders[0].subcontractor_id, self.assembler.id)
        self.assertEqual(orders[0].state, "Confirmed")

    async def test_the_components_are_shipped_to_the_assembler(self):
        """The parts have to reach their bench before they can build anything, and the
        buyer has no reason to know that location exists."""
        Location = get_model("Location")
        po = await self._order(quantity=5.0)
        await po.action_confirm()

        order = (await self._subcontract_orders(po))[0]
        site = await Location.resolve_subcontracting(self.assembler, self.warehouse)
        await order.fetch_related("picking_transfer")
        resupply = order.picking_transfer
        await resupply.fetch_related("dest_location")
        self.assertEqual(resupply.dest_location_id, site.id)

    async def test_confirming_twice_does_not_order_the_work_twice(self):
        po = await self._order(quantity=5.0)
        await po.action_confirm()
        await po._create_subcontract_orders()
        self.assertEqual(len(await self._subcontract_orders(po)), 1)

    async def test_a_product_the_vendor_does_not_build_raises_nothing(self):
        """Only a bill naming THIS vendor is subcontracted to them — an ordinary bought
        part on the same order is just a bought part."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        TransferType = get_model("TransferType")
        receipt_type = await TransferType.filter(
            direction="Inbound", warehouse=self.warehouse.id
        ).first()
        po = (await PurchaseOrder.create(
            vendor=self.assembler.id,
            company=self.company.id,
            currency=self.currency.id,
            operation_type=receipt_type.id if receipt_type else None,
        ))[0]
        await PurchaseOrderLine.create(
            order=po.id,
            product_variant=self.component_variant.id,
            description=self.component.name,
            quantity=10.0,
            unit_price=1.0,
        )
        po = await PurchaseOrder.filter(id=po.id).first()
        await po.action_confirm()
        self.assertEqual(len(await self._subcontract_orders(po)), 0)

    async def test_cancelling_the_order_stops_the_work(self):
        po = await self._order(quantity=5.0)
        await po.action_confirm()
        await po.action_cancel()

        order = (await self._subcontract_orders(po))[0]
        ManufacturingOrder = get_model("ManufacturingOrder")
        order = await ManufacturingOrder.filter(id=order.id).first()
        self.assertEqual(order.state, "Cancelled")


class TestReceivingRecordsWhatTheyUsed(SubcontractPurchaseBase):

    async def _ship_components(self, order):
        await order.fetch_related("picking_transfer")
        resupply = order.picking_transfer
        for line in await get_model("TransferLine").filter(transfer=resupply.id).all():
            await line.update(done_qty=line.planned_qty or 0)
        await resupply.action_validate()

    async def _receive(self, po, quantity=None):
        Transfer = get_model("Transfer")
        receipt = await Transfer.filter(purchase_order=po.id).first()
        self.assertIsNotNone(receipt, "confirming the purchase should raise a receipt")
        for line in await get_model("TransferLine").filter(transfer=receipt.id).all():
            await line.update(
                done_qty=quantity if quantity is not None else (line.planned_qty or 0)
            )
        # A short delivery is accepted with a backorder for the rest — the receipt is
        # only Done, and therefore only "received", once that decision is made.
        await receipt.with_ctx(create_backorder=True).action_validate()
        return receipt

    async def test_receiving_consumes_the_parts_on_their_bench(self):
        Location = get_model("Location")
        ManufacturingOrder = get_model("ManufacturingOrder")

        po = await self._order(quantity=5.0)
        await po.action_confirm()
        order = (await self._subcontract_orders(po))[0]
        site = await Location.resolve_subcontracting(self.assembler, self.warehouse)

        await self._ship_components(order)
        self.assertEqual(
            await self._on_hand(self.component_variant, site), 10.0,
            "the parts we sent should be sitting at the assembler, still ours",
        )

        await self._receive(po)

        order = await ManufacturingOrder.filter(id=order.id).first()
        self.assertEqual(order.state, "Done")
        self.assertEqual(
            await self._on_hand(self.component_variant, site), 0.0,
            "receiving their delivery is the evidence the parts were used",
        )

    async def test_the_finished_goods_are_counted_once(self):
        """The vendor's delivery IS the inbound. Producing the order as well would
        conjure a second set of units out of nothing."""
        po = await self._order(quantity=5.0)
        await po.action_confirm()
        order = (await self._subcontract_orders(po))[0]
        await self._ship_components(order)
        await self._receive(po)

        self.assertEqual(await self._on_hand(self.assembled_variant), 5.0)

    async def test_the_production_record_says_it_does_not_deliver_its_own_output(self):
        po = await self._order(quantity=5.0)
        await po.action_confirm()
        order = (await self._subcontract_orders(po))[0]
        self.assertFalse(await order.delivers_own_finished_goods())

    async def test_a_short_delivery_records_only_what_arrived(self):
        """Half a delivery is half the consumption — the parts for the rest are still on
        their bench, exactly as half-producing an order in our own factory."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        Location = get_model("Location")

        po = await self._order(quantity=5.0)
        await po.action_confirm()
        order = (await self._subcontract_orders(po))[0]
        site = await Location.resolve_subcontracting(self.assembler, self.warehouse)

        await self._ship_components(order)
        await self._receive(po, quantity=2.0)

        order = await ManufacturingOrder.filter(id=order.id).first()
        self.assertEqual(order.qty_produced, 2.0)
        self.assertEqual(
            await self._on_hand(self.component_variant, site), 6.0,
            "only the parts for the units they actually delivered are used up",
        )
