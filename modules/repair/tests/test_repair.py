# SPDX-License-Identifier: Apache-2.0
"""
Repair order tests.

Covers both shapes of the app:
- a "For Sold Product" repair (traceable to a product/serial/sale order), and
- a "Job Work" repair of a customer-owned item,

plus the mechanics they share: part consumption/return through stock on end-repair,
warranty-aware billing, invoice generation, and stock reversal on cancel.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestRepairOrder(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.warehouse = await get_model("Warehouse").filter().first()
        cls.stock_loc = None
        if cls.warehouse:
            await cls.warehouse.fetch_related("location_stock")
            cls.stock_loc = cls.warehouse.location_stock
        cls.variant = await get_model("ProductVariant").filter().first()
        cls.customer = await cls._ensure_customer()

    @classmethod
    async def _ensure_customer(cls):
        Contact = get_model("Contact")
        c = await Contact.filter(is_customer=True).first()
        if not c:
            c = await Contact.create(name="Repair Test Customer", is_customer=True)
        return c

    async def _seed_stock(self, variant, qty):
        """Put `qty` of `variant` into the warehouse stock location."""
        TransferMove = get_model("TransferMove")
        await TransferMove.record(
            product_variant=variant,
            quantity=qty,
            dest_location=self.stock_loc,
            move_type="Receipt",
            origin="repair-test-seed",
        )

    async def _on_hand(self, variant):
        StockLevel = get_model("StockLevel")
        level = await StockLevel.filter(product_variant=variant, location=self.stock_loc).first()
        return level.quantity if level else 0.0

    async def _reload(self, order):
        return await get_model("RepairOrder").filter(id=order.id).first()

    # ------------------------------------------------------------------ basics
    async def test_sequence_reference(self):
        if not self.customer:
            self.skipTest("no customer fixture")
        order = await get_model("RepairOrder").create(
            contact=self.customer,
            repair_kind="Job Work",
            product_description="A gadget",
        )
        self.assertTrue(order.name.startswith("REP-"), f"unexpected reference {order.name!r}")

    async def test_confirm_requires_item(self):
        RepairOrder = get_model("RepairOrder")
        if not self.customer:
            self.skipTest("no customer fixture")
        # Job Work needs a description.
        job = await RepairOrder.create(contact=self.customer, repair_kind="Job Work")
        with self.assertRaises(UserError):
            await job.action_confirm()
        # For Sold Product needs a product.
        sold = await RepairOrder.create(contact=self.customer, repair_kind="For Sold Product")
        with self.assertRaises(UserError):
            await sold.action_confirm()

    # ------------------------------------------------------- stock consumption
    async def test_end_repair_consumes_part(self):
        if not (self.warehouse and self.stock_loc and self.variant and self.customer):
            self.skipTest("missing stock/product/customer fixtures")
        RepairOrder = get_model("RepairOrder")
        RepairOrderLine = get_model("RepairOrderLine")

        await self._seed_stock(self.variant, 5.0)
        before = await self._on_hand(self.variant)

        order = await RepairOrder.create(
            contact=self.customer,
            repair_kind="Job Work",
            product_description="Consumes a part",
            warehouse=self.warehouse,
            source_location=self.stock_loc,
        )
        line = await RepairOrderLine.create(
            repair_order=order,
            display_type="Part",
            operation="Add",
            product_variant=self.variant,
            description="Spare",
            quantity=2.0,
        )
        await order.action_confirm()
        await order.action_start_repair()
        await order.action_end_repair()

        order = await self._reload(order)
        self.assertEqual(order.state, "Repaired")
        line = await get_model("RepairOrderLine").filter(id=line.id).first()
        self.assertTrue(line.move_done, "part line should be marked moved")
        self.assertIsNotNone(line.transfer_move_id, "a stock move should be recorded")
        after = await self._on_hand(self.variant)
        self.assertAlmostEqual(after, before - 2.0, places=2)

    async def test_remove_part_returns_to_stock(self):
        if not (self.warehouse and self.stock_loc and self.variant and self.customer):
            self.skipTest("missing fixtures")
        RepairOrder = get_model("RepairOrder")
        RepairOrderLine = get_model("RepairOrderLine")

        before = await self._on_hand(self.variant)
        order = await RepairOrder.create(
            contact=self.customer,
            repair_kind="Job Work",
            product_description="Salvages a part",
            warehouse=self.warehouse,
            source_location=self.stock_loc,
        )
        await RepairOrderLine.create(
            repair_order=order,
            display_type="Part",
            operation="Remove",
            product_variant=self.variant,
            description="Salvaged part",
            quantity=1.0,
        )
        await order.action_confirm()
        await order.action_start_repair()
        await order.action_end_repair()
        after = await self._on_hand(self.variant)
        self.assertAlmostEqual(after, before + 1.0, places=2)

    async def test_cancel_reverses_consumption(self):
        if not (self.warehouse and self.stock_loc and self.variant and self.customer):
            self.skipTest("missing fixtures")
        RepairOrder = get_model("RepairOrder")
        RepairOrderLine = get_model("RepairOrderLine")

        await self._seed_stock(self.variant, 5.0)
        before = await self._on_hand(self.variant)
        order = await RepairOrder.create(
            contact=self.customer,
            repair_kind="Job Work",
            product_description="Cancel restores stock",
            warehouse=self.warehouse,
            source_location=self.stock_loc,
        )
        await RepairOrderLine.create(
            repair_order=order,
            display_type="Part",
            operation="Add",
            product_variant=self.variant,
            description="Spare",
            quantity=2.0,
        )
        await order.action_confirm()
        await order.action_start_repair()
        await order.action_end_repair()
        self.assertAlmostEqual(await self._on_hand(self.variant), before - 2.0, places=2)
        await order.action_cancel()
        order = await self._reload(order)
        self.assertEqual(order.state, "Cancelled")
        self.assertAlmostEqual(await self._on_hand(self.variant), before, places=2)

    # -------------------------------------------------------------- invoicing
    async def test_warranty_lines_not_billable_status(self):
        if not self.customer:
            self.skipTest("no customer fixture")
        RepairOrder = get_model("RepairOrder")
        RepairOrderLine = get_model("RepairOrderLine")
        order = await RepairOrder.create(
            contact=self.customer,
            repair_kind="Job Work",
            product_description="Warranty job",
        )
        await RepairOrderLine.create(
            repair_order=order,
            display_type="Labor",
            description="Covered labor",
            quantity=1.0,
            unit_price=50.0,
            billable=False,
        )
        order = await self._reload(order)
        self.assertEqual(order.invoice_status, "No Charge")

    async def test_totals_compute(self):
        if not self.customer:
            self.skipTest("no customer fixture")
        RepairOrder = get_model("RepairOrder")
        RepairOrderLine = get_model("RepairOrderLine")
        order = await RepairOrder.create(
            contact=self.customer,
            repair_kind="Job Work",
            product_description="Totals",
        )
        await RepairOrderLine.create(
            repair_order=order,
            display_type="Labor",
            description="Labor",
            quantity=2.0,
            unit_price=30.0,
            billable=True,
        )
        order = await self._reload(order)
        self.assertAlmostEqual(order.untaxed_amount, 60.0, places=2)
        self.assertEqual(order.invoice_status, "Nothing to Invoice")

    async def test_invoice_bills_only_billable_lines(self):
        """A repaired order invoices its billable lines onto a customer invoice and
        excludes non-billable (warranty) lines."""
        if not (self.warehouse and self.stock_loc and self.variant and self.customer):
            self.skipTest("missing fixtures")
        Journal = get_model("Journal")
        journal = await Journal.filter(type="Sale").first()
        if not journal:
            self.skipTest("no sales journal in this DB")

        RepairOrder = get_model("RepairOrder")
        RepairOrderLine = get_model("RepairOrderLine")
        await self._seed_stock(self.variant, 5.0)

        order = await RepairOrder.create(
            contact=self.customer,
            repair_kind="Job Work",
            product_description="Billable job",
            warehouse=self.warehouse,
            source_location=self.stock_loc,
        )
        await RepairOrderLine.create(
            repair_order=order, display_type="Part", operation="Add",
            product_variant=self.variant, description="Billable part",
            quantity=1.0, unit_price=100.0, billable=True,
        )
        await RepairOrderLine.create(
            repair_order=order, display_type="Labor", description="Warranty labor",
            quantity=1.0, unit_price=40.0, billable=False,
        )
        await order.action_confirm()
        await order.action_start_repair()
        await order.action_end_repair()

        try:
            await order.action_create_invoice()
        except UserError as e:
            # No income account configured in a bare DB — acceptable, skip.
            self.skipTest(f"invoicing prerequisites missing: {e}")

        # A draft invoice now exists; only the billable line was carried over.
        order = await self._reload(order)
        self.assertEqual(order.invoices_count, 1)
        invoice_ids = await order._invoice_ids()
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        inv_lines = await FinancialDocumentLine.filter(
            financial_document__id__in=list(invoice_ids)
        ).all()
        product_lines = [l for l in inv_lines if l.display_type in (None, "Product")]
        self.assertEqual(len(product_lines), 1)
        self.assertAlmostEqual(product_lines[0].unit_price, 100.0, places=2)

        # Post the invoice → the repair reads as Fully Invoiced (invoiced qty tracks
        # posted documents only, like the sales pipeline).
        invoice = await FinancialDocument.filter(id=list(invoice_ids)[0]).first()
        try:
            await invoice.post()
        except Exception as e:
            self.skipTest(f"cannot post invoice in this DB: {e}")
        order = await self._reload(order)
        self.assertEqual(order.invoice_status, "Fully Invoiced")

    # --------------------------------------------------------------- warranty
    async def test_order_for_a_covered_serial_is_under_warranty(self):
        """A repair for a serial the customer received within its warranty is marked Under
        Warranty by itself; another customer's order for it is not, and a caller who says
        otherwise is listened to."""
        if not (self.warehouse and self.stock_loc):
            self.skipTest("missing warehouse fixture")
        Product = get_model("Product")
        product = await Product.create(
            name="Warranty Drill", track_inventory=True, tracking="Serial", warranty_months=24
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        serial = await get_model("Lot").create(name="DRILL-0001", product=product.id, lot_type="Serial")
        await get_model("StockLevel").update_quantity(
            product_variant=variant, location=self.stock_loc, quantity_change=1, lot=serial
        )
        customer = await get_model("Contact").create(name="Drill Owner", is_customer=True)
        delivery_type = await get_model("TransferType").filter(
            warehouse=self.warehouse.id, move_type="Delivery"
        ).first()
        customers = await get_model("Location").filter(location_type="Customer").first()
        transfer = await get_model("Transfer").create(
            transfer_type=delivery_type, warehouse=self.warehouse, source_location=self.stock_loc,
            dest_location=customers, contact=customer,
        )
        await get_model("TransferPlan").create(
            transfer=transfer, product_variant=variant, quantity=1, lot=serial,
        )
        await transfer.action_confirm()
        for line in await get_model("TransferLine").filter(transfer=transfer).all():
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()

        RepairOrder = get_model("RepairOrder")
        covered = await RepairOrder.create(
            contact=customer, repair_kind="For Sold Product", product_variant=variant, lot=serial,
        )
        self.assertTrue(covered.under_warranty)
        other = await RepairOrder.create(
            contact=self.customer, repair_kind="For Sold Product", product_variant=variant, lot=serial,
        )
        self.assertFalse(other.under_warranty)
        declined = await RepairOrder.create(
            contact=customer, repair_kind="For Sold Product", product_variant=variant, lot=serial,
            under_warranty=False,
        )
        self.assertFalse(declined.under_warranty)

