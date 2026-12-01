# SPDX-License-Identifier: Apache-2.0
"""A partly delivered order is finished by closing it short, never by cancelling it."""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestCloseShort(TestCase):
    async def _confirmed_order(self, quantity=10, policy="Ordered Quantities"):
        Product = get_model("Product")
        product = await Product.create(name="Short Widget", track_inventory=True, tracking="None")
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        vendor = await get_model("Contact").create(name="Short Vendor", is_vendor=True)
        po = await get_model("PurchaseOrder").create(vendor=vendor.id, bill_policy=policy)
        await get_model("PurchaseOrderLine").create(
            order=po.id, display_type="Product", description="Short line",
            product_variant=variant.id, quantity=quantity, unit_price=8.0,
        )
        await po.action_confirm()
        return await self._reread(po)

    async def _reread(self, po):
        return await get_model("PurchaseOrder").filter(id=po.id).first()

    async def _receive(self, po, qty):
        Transfer = get_model("Transfer")
        receipt = await Transfer.filter(purchase_order=po.id, state__nin=["Done", "Cancelled"]).first()
        for tline in await get_model("TransferLine").filter(transfer=receipt).all():
            await tline.update(done_qty=qty)
        await receipt.with_ctx(skip_validate_wizard=True).action_validate()

    async def _bill(self, po, qty):
        """Bill `qty` of the order's line and post it."""
        line = await get_model("PurchaseOrderLine").filter(order=po.id, display_type="Product").first()
        wizard = await get_model("CreateBillWizard").new({"order": po.id, "bill_date": date.today()})
        await wizard.action_create_bill()
        line = await get_model("PurchaseOrderLine").filter(id=line.id).prefetch_related(
            "bill_lines", "bill_lines__financial_document"
        ).first()
        for bill_line in line.bill_lines or []:
            if bill_line.financial_document.state == "Draft":
                await bill_line.update(quantity=qty)
                await bill_line.financial_document.post()

    async def test_cancel_refused_once_goods_arrived(self):
        po = await self._confirmed_order()
        await self._receive(po, 4)
        po = await self._reread(po)
        with self.assertRaises(UserError) as ctx:
            await po.action_cancel()
        self.assertIn("Close Short", str(ctx.exception))
        po = await self._reread(po)
        self.assertEqual(po.state, "Purchase Order")
        # The refusal came before the teardown: the backorder for the rest is still open.
        open_receipts = await get_model("Transfer").filter(
            purchase_order=po.id, state__nin=["Done", "Cancelled"]
        ).count()
        self.assertGreater(open_receipts, 0)

    async def test_close_short_finishes_a_partly_delivered_billed_order(self):
        if not await get_model("Journal").filter(type="Purchase").first():
            self.skipTest("no purchase journal seeded")
        po = await self._confirmed_order(quantity=10, policy="Ordered Quantities")
        await self._receive(po, 4)
        po = await self._reread(po)
        self.assertEqual(po.receipt_status, "Partially Received")

        # Nothing billed yet: closing would strand what the vendor is owed.
        with self.assertRaises(UserError):
            await po.action_close_short()

        await self._bill(po, 4)
        po = await self._reread(po)
        result = await po.action_close_short()
        self.assertEqual(result["type"], "notify")

        po = await self._reread(po)
        self.assertEqual(po.state, "Done")
        self.assertTrue(po.closed_short)
        # What arrived is all the vendor may bill now — so the order is fully billed.
        self.assertEqual(po.bill_status, "Fully Billed")
        line = await get_model("PurchaseOrderLine").filter(order=po.id, display_type="Product").first()
        self.assertAlmostEqual(line.qty_to_bill, 0.0, places=2)
        # The receipt for the six that will not come is withdrawn.
        open_receipts = await get_model("Transfer").filter(
            purchase_order=po.id, state__nin=["Done", "Cancelled"]
        ).count()
        self.assertEqual(open_receipts, 0)

    async def test_close_short_needs_something_received(self):
        po = await self._confirmed_order()
        with self.assertRaises(UserError):
            await po.action_close_short()
