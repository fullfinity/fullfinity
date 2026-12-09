# SPDX-License-Identifier: Apache-2.0
"""A landed cost applied to purchase orders is spread over every receipt completed on
them — the order is what a buyer remembers, the receipts follow from it.

Driven through the real buttons: the order is confirmed and its receipt validated, so the
receipts are found through the link the order itself writes, not one the test made up.
"""

from fullfinity.engine.base import UserError, get_model, get_user_company
from fullfinity.engine.testing import TestCase


class TestLandedCostPurchase(TestCase):
    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        self.company = await get_user_company(self.env.user)
        await self.company.fetch_related("currency")
        self.vendor = await get_model("Contact").create(name="LCP Vendor")
        self.desk = await Product.create(name="LCP Desk", track_inventory=True, tracking="None")
        self.desk_variant = await ProductVariant.filter(product=self.desk).first()
        self.lamp = await Product.create(name="LCP Lamp", track_inventory=True, tracking="None")
        self.lamp_variant = await ProductVariant.filter(product=self.lamp).first()
        self.freight = await Product.create(name="LCP Freight", track_inventory=False, is_landed_cost=True)

    async def _order(self, lines):
        order = await get_model("PurchaseOrder").create(vendor=self.vendor.id)
        for variant, qty, price in lines:
            await get_model("PurchaseOrderLine").create(
                order=order.id,
                display_type="Product",
                description=variant.display_name or "Line",
                product_variant=variant.id,
                quantity=qty,
                unit_price=price,
            )
        await order.action_confirm()
        return order

    async def _receive(self, order, share=1.0):
        """Validate the order's open receipt for `share` of each line (rest backordered)."""
        Transfer = get_model("Transfer")
        ids = await order._receipt_transfer_ids()
        receipt = (
            await Transfer.filter(id__in=ids, state__in=["Ready", "In Progress", "Waiting"])
            .prefetch_related("lines")
            .first()
        )
        for line in receipt.lines or []:
            await line.update(done_qty=line.planned_qty * share)
        receipt = await Transfer.filter(id=receipt.id).first()
        await receipt.with_ctx(skip_validate_wizard=True, create_backorder=True).action_validate()

    async def _landed_cost(self, amount, **vals):
        landed_cost = await get_model("LandedCost").create(
            company=self.company.id, currency=self.company.currency.id, **vals
        )
        await get_model("LandedCostLine").create(
            landed_cost=landed_cost.id,
            product=self.freight.id,
            description="Freight",
            amount=amount,
            split_method="By Value",
        )
        return await get_model("LandedCost").filter(id=landed_cost.id).first()

    async def _added(self, landed_cost, variant):
        rows = await get_model("LandedCostAllocation").filter(
            landed_cost=landed_cost.id, product_variant=variant.id
        ).all()
        return round(sum(row.additional_cost for row in rows), 2)

    async def test_new_landed_cost_starts_on_purchase_orders(self):
        landed_cost = await get_model("LandedCost").create(company=self.company.id)
        self.assertEqual(landed_cost.applies_to, "Purchase Orders")

    async def test_spread_over_every_receipt_of_the_order(self):
        # Desks 300, lamps 100 ordered; half arrives, then the backorder brings the rest.
        order = await self._order([(self.desk_variant, 10, 30.0), (self.lamp_variant, 10, 10.0)])
        await self._receive(order, share=0.5)
        await self._receive(order, share=1.0)

        landed_cost = await self._landed_cost(
            100.0, applies_to="Purchase Orders", purchase_orders=[["link", [order.id]]]
        )
        await landed_cost.action_compute()

        # Both receipts carry their share — by value, desks 3/4 and lamps 1/4.
        self.assertAlmostEqual(await self._added(landed_cost, self.desk_variant), 75.0, places=2)
        self.assertAlmostEqual(await self._added(landed_cost, self.lamp_variant), 25.0, places=2)
        allocations = await get_model("LandedCostAllocation").filter(landed_cost=landed_cost.id).all()
        self.assertEqual(len({row.transfer_id for row in allocations}), 2)

    async def test_an_order_not_received_yet_has_nothing_to_carry(self):
        order = await self._order([(self.desk_variant, 5, 30.0)])
        landed_cost = await self._landed_cost(
            50.0, applies_to="Purchase Orders", purchase_orders=[["link", [order.id]]]
        )
        with self.assertRaises(UserError):
            await landed_cost.action_validate()

    async def test_choosing_receipts_drops_the_orders_picked_before(self):
        order = await self._order([(self.desk_variant, 4, 25.0)])
        await self._receive(order)
        landed_cost = await self._landed_cost(
            20.0, applies_to="Purchase Orders", purchase_orders=[["link", [order.id]]]
        )
        receipt_ids = await order._receipt_transfer_ids()
        await landed_cost.update(applies_to="Receipts", transfers=[["link", receipt_ids[:1]]])
        await landed_cost.action_compute()

        landed_cost = await get_model("LandedCost").filter(id=landed_cost.id).first()
        await landed_cost.fetch_related("purchase_orders", "transfers")
        self.assertEqual(list(landed_cost.purchase_orders or []), [])
        self.assertEqual(len(landed_cost.transfers or []), 1)
        self.assertAlmostEqual(await self._added(landed_cost, self.desk_variant), 20.0, places=2)
