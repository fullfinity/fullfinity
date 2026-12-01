# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A delivery between two companies of the database fills in the buyer's receipt.

Pinned here: validating the seller's delivery puts the shipped quantity on the receipt of the
buyer's purchase order, without validating it; a second delivery adds only itself; and a
purchase order confirmed after the goods were already shipped gets a receipt that already
says so.

Run: ./fullfinity-server -c config.yaml test --module intercompany_inventory
"""

from fullfinity.engine.base import as_company, get_model
# ABSOLUTE: the runner loads a test file with no parent package.
from fullfinity.enterprise.intercompany_orders.tests.test_intercompany_orders import OrderFixture


class ReceiptFixture(OrderFixture):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await get_model("Product").update([cls.product], track_inventory=True)
        with as_company(cls.seller.id):
            warehouse = await get_model("Warehouse").filter(company=cls.seller.id).prefetch_related("location_stock").first()
            await get_model("StockLevel").update_quantity(
                product_variant=cls.variant, location=warehouse.location_stock, quantity_change=100,
            )

    async def _deliver(self, sale, quantity):
        """Ship `quantity` of the sale's open delivery, leaving the rest as a backorder."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        with as_company(self.seller.id):
            sale_line = await get_model("SaleOrderLine").filter(order=sale.id, display_type="Product").first()
            line = await TransferLine.filter(
                sale_line=sale_line.id, transfer__state__nin=["Done", "Cancelled"],
            ).first()
            transfer = await Transfer.filter(id=line.transfer_id).first()
            if transfer.state not in ("Ready", "In Progress"):
                await transfer.action_reserve_stock()
                transfer = await Transfer.filter(id=transfer.id).first()
            await line.update(done_qty=quantity)
            await transfer.with_ctx(skip_validate_wizard=True, create_backorder=True).action_validate()

    async def _receipt_done_qty(self, purchase):
        TransferLine = get_model("TransferLine")
        with as_company(self.buyer.id):
            purchase_line = await get_model("PurchaseOrderLine").filter(order=purchase.id, display_type="Product").first()
            rows = await TransferLine.filter(
                purchase_line=purchase_line.id, transfer__state__nin=["Cancelled"],
            ).prefetch_related("transfer").all()
        return sum(row.done_qty for row in rows), {row.transfer.state for row in rows}


class DeliveryFillsReceiptTest(ReceiptFixture):

    async def test_a_delivery_fills_the_buyers_receipt_without_validating_it(self):
        sale = await self._sale(quantity=5.0)
        purchase = await self._purchase_of(sale)
        with as_company(self.buyer.id):
            await purchase.action_confirm()
        await self._deliver(sale, 5.0)
        done, states = await self._receipt_done_qty(purchase)
        self.assertAlmostEqual(done, 5.0)
        self.assertNotIn("Done", states, "the buyer validates its own receipt")

    async def test_a_second_delivery_adds_only_itself(self):
        sale = await self._sale(quantity=5.0)
        purchase = await self._purchase_of(sale)
        with as_company(self.buyer.id):
            await purchase.action_confirm()
        await self._deliver(sale, 2.0)
        self.assertAlmostEqual((await self._receipt_done_qty(purchase))[0], 2.0)
        await self._deliver(sale, 3.0)
        self.assertAlmostEqual((await self._receipt_done_qty(purchase))[0], 5.0)

    async def test_confirming_after_the_goods_shipped_prefills_the_receipt(self):
        sale = await self._sale(quantity=4.0)
        await self._deliver(sale, 4.0)
        purchase = await self._purchase_of(sale)
        with as_company(self.buyer.id):
            await purchase.action_confirm()
        self.assertAlmostEqual((await self._receipt_done_qty(purchase))[0], 4.0)

