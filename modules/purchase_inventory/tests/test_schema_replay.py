# SPDX-License-Identifier: Apache-2.0
"""Fixture for the purchase_inventory data migrations (schema_changes.yaml).

Run with:
    ./fullfinity-server -c config.yaml test --module purchase_inventory -k replay
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx

from fullfinity.modules.purchase_inventory.migrations import (
    attribute_existing_receipts_to_their_purchase_order,
)


class TestReceiptAttributionReplay(TestCase):
    """A receipt raised before `Transfer.purchase_order` existed must still be attributed.

    Which transfers belong to an order used to be reconstructed by walking the chain from
    the order's own move lines. It is now a foreign key, so a database upgraded into that
    field holds NULL on every row that predates it — and every purchase order would report
    no receipts at all until this hook fills them in.
    """

    async def _confirmed_order_with_receipt(self):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Contact = get_model("Contact")

        vendor = await Contact.create(name="Replay Vendor", is_vendor=True)
        product = await Product.create(name="Replay Received Product", track_inventory=True)
        variant = await ProductVariant.filter(product=product.id).first()

        order = await PurchaseOrder.create(vendor=vendor.id)
        await PurchaseOrderLine.create(
            order=order.id,
            product_variant=variant.id,
            description="Replay Received Product",
            quantity=3,
            unit_price=5.0,
        )
        await order.action_confirm()
        return await PurchaseOrder.filter(id=order.id).first()

    async def test_replay_fills_the_key_on_rows_that_predate_it(self):
        Transfer = get_model("Transfer")
        order = await self._confirmed_order_with_receipt()

        receipts = await Transfer.filter(purchase_order=order.id).all()
        self.assertTrue(receipts, "the fixture must raise a receipt or this proves nothing")
        receipt_ids = sorted(t.id for t in receipts)

        # Put the database back into its un-migrated shape: the rows exist, the key does not.
        env = env_ctx.get()
        await env.conn.execute(
            "UPDATE transfer SET purchase_order_id = NULL WHERE id = ANY($1::bigint[])",
            receipt_ids,
        )
        stripped = await Transfer.filter(id__in=receipt_ids).bypass_cache().all()
        self.assertTrue(all(t.purchase_order_id is None for t in stripped))

        await attribute_existing_receipts_to_their_purchase_order(env)

        restored = await Transfer.filter(id__in=receipt_ids).bypass_cache().all()
        self.assertEqual(
            sorted(t.id for t in restored if t.purchase_order_id == order.id),
            receipt_ids,
            "every leg the walk would have found must come back attributed to the order",
        )

    async def test_replaying_twice_changes_nothing(self):
        """The id clock runs a hook once, but a partial run must be safe to finish."""
        Transfer = get_model("Transfer")
        order = await self._confirmed_order_with_receipt()
        env = env_ctx.get()

        await attribute_existing_receipts_to_their_purchase_order(env)
        first = {t.id: t.purchase_order_id for t in await Transfer.filter(purchase_order=order.id).all()}
        await attribute_existing_receipts_to_their_purchase_order(env)
        second = {t.id: t.purchase_order_id for t in await Transfer.filter(purchase_order=order.id).all()}
        self.assertEqual(first, second)
