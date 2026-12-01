# SPDX-License-Identifier: Apache-2.0
"""Releasing a make-to-order delivery when its supply arrives is all-or-nothing.

The release reserves plan by plan, writing as it goes. A failure part-way used to leave the
earlier plans' reservations to commit with the supply document's validation — a half-reserved
delivery. Now the failed delivery is rolled back to exactly how it was, and the supply
document still validates.

Run with:
    ./fullfinity-server -c config.yaml test --module sale_inventory -k test_mto_release_is_atomic
"""

import uuid
from unittest.mock import patch

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestMtoReleaseIsAtomic(TestCase):
    async def test_a_failed_release_leaves_the_delivery_as_it_was(self):
        SaleOrder = get_model("SaleOrder")
        Transfer = get_model("Transfer")
        Contact = get_model("Contact")
        currency = await get_model("Currency").filter().first()
        pricelist = await get_model("Pricelist").filter(active=True).first()
        if not pricelist:
            pricelist = (await get_model("Pricelist").create(name="Default", currency=currency))[0]
        product = (await get_model("Product").create(name="MTO release probe", track_inventory=True))[0]
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        customer = (await Contact.create(name="MTO release customer"))[0]
        order = (await SaleOrder.create(contact=customer.id, pricelist=pricelist.id))[0]
        await get_model("SaleOrderLine").create(
            order=order.id, display_type="Product", description="MTO release probe",
            product_variant=variant.id, quantity=3, unit_price=10.0,
        )
        await order.action_confirm()

        marker = f"half-reserved {uuid.uuid4().hex[:8]}"
        attempted = []

        async def reserve(self, supply_arrived=False):
            attempted.append(self.id)
            await Contact.create(name=marker)  # a write made before the failure
            raise RuntimeError("reservation failed on a later plan")

        with patch.object(Transfer, "reserve_available_stock", reserve):
            await order.reserve_pending_deliveries()  # never raised: it must not block supply

        self.assertTrue(attempted, "no pending delivery was released — the test proves nothing")
        self.assertEqual(await Contact.filter(name=marker).count(), 0,
                         "the failed release's partial work was committed")
