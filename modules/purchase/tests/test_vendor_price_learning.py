# SPDX-License-Identifier: Apache-2.0
"""Confirmed purchase orders teaching the vendor price list (fullfinity/fullfinity#57).

Run with:
    ./fullfinity-server -c config.yaml test --module purchase -k vendor_price_learning
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from datetime import date, timedelta
import uuid


class TestVendorPriceLearning(TestCase):
    async def setUp(self):
        await super().setUp()
        Contact = get_model("Contact")
        self.incumbent = await Contact.create(name=f"Incumbent {uuid.uuid4().hex[:6]}", is_vendor=True)
        self.newcomer = await Contact.create(name=f"Newcomer {uuid.uuid4().hex[:6]}", is_vendor=True)
        self.product = await get_model("Product").create(
            name=f"Learned Part {uuid.uuid4().hex[:6]}", purchase_allowed=True
        )
        self.variant = await get_model("ProductVariant").filter(product=self.product.id).first()
        self.agreed = await get_model("ProductVendor").create(
            product=self.product.id, vendor=self.incumbent.id, price=20.0, min_qty=1.0,
        )

    async def _set_mode(self, mode, company_id):
        await get_model("CompanyConfig").set_value("purchase_vendor_price_learning", mode, company_id)

    async def _order(self, vendor, price, qty=5.0, discount=0.0, expected_in=None):
        PurchaseOrder = get_model("PurchaseOrder")
        order = await PurchaseOrder.create(vendor=vendor.id, date=date.today())
        await get_model("PurchaseOrderLine").create(
            order=order.id, display_type="Product", description="Part",
            product_variant=self.variant.id, quantity=qty, unit_price=price, discount=discount,
        )
        if expected_in is not None:
            await order.update(expected_date=date.today() + timedelta(days=expected_in))
        return await PurchaseOrder.filter(id=order.id).first()

    async def _entries(self, vendor):
        return await get_model("ProductVendor").filter(
            product=self.product.id, vendor=vendor.id
        ).all()

    async def _notes(self, order):
        return await get_model("Message").filter(
            model="PurchaseOrder", document=order.id, message_type="Note"
        ).all()

    async def test_first_purchase_adds_the_vendor_without_taking_over(self):
        """A vendor bought from for the first time joins the list — behind the incumbent,
        with no minimum, at the order's net price and lead time."""
        order = await self._order(self.newcomer, price=15.0, qty=40.0, discount=10.0, expected_in=9)
        await order.action_confirm()

        learned = await self._entries(self.newcomer)
        self.assertEqual(len(learned), 1)
        entry = learned[0]
        self.assertAlmostEqual(entry.price, 13.5)
        self.assertEqual(entry.min_qty, 0.0)
        self.assertEqual(entry.lead_time, 9)
        self.assertEqual(entry.currency_id, order.currency_id)
        self.assertGreater(entry.sequence, self.agreed.sequence)

        # The cheaper newcomer does not become the vendor replenishment picks.
        best = await get_model("ProductVendor").get_best_vendor(self.product, quantity=40.0)
        self.assertEqual(best.vendor_id, self.incumbent.id)

        # A minimum of 0 sets no floor: a small order to this vendor still confirms.
        small = await self._order(self.newcomer, price=15.0, qty=1.0)
        await small.action_confirm()
        self.assertEqual((await get_model("PurchaseOrder").filter(id=small.id).first()).state, "Purchase Order")

        self.assertEqual(len(await self._notes(order)), 1)

    async def test_default_never_overwrites_the_agreed_price(self):
        order = await self._order(self.incumbent, price=17.0)
        await order.action_confirm()

        entries = await self._entries(self.incumbent)
        self.assertEqual(len(entries), 1)
        self.assertAlmostEqual(entries[0].price, 20.0)
        self.assertEqual(await self._notes(order), [])

    async def test_update_mode_moves_the_price_once(self):
        order = await self._order(self.incumbent, price=18.0)
        await self._set_mode("Add and Update Prices", order.company_id)
        await order.action_confirm()

        entry = await get_model("ProductVendor").filter(id=self.agreed.id).first()
        self.assertAlmostEqual(entry.price, 18.0)
        self.assertEqual(len(await self._notes(order)), 1)

        # Learning again from the same order changes nothing and says nothing.
        await get_model("ProductVendor").learn_from_orders([order])
        self.assertEqual(len(await self._entries(self.incumbent)), 1)
        self.assertEqual(len(await self._notes(order)), 1)

    async def test_update_mode_leaves_a_contract_price_alone(self):
        await self.agreed.update(date_end=date.today() + timedelta(days=30))
        order = await self._order(self.incumbent, price=18.0)
        await self._set_mode("Add and Update Prices", order.company_id)
        await order.action_confirm()

        entry = await get_model("ProductVendor").filter(id=self.agreed.id).first()
        self.assertAlmostEqual(entry.price, 20.0)

    async def test_off_learns_nothing(self):
        order = await self._order(self.newcomer, price=15.0)
        await self._set_mode("Off", order.company_id)
        await order.action_confirm()
        self.assertEqual(await self._entries(self.newcomer), [])

    async def test_last_purchase_price_reads_confirmed_orders(self):
        draft = await self._order(self.incumbent, price=11.0)
        confirmed = await self._order(self.incumbent, price=19.0, discount=50.0)
        await confirmed.action_confirm()

        entry = await get_model("ProductVendor").filter(id=self.agreed.id).first()
        self.assertAlmostEqual(entry.last_purchase_price, 9.5)
        self.assertEqual(entry.last_purchase_currency.id, confirmed.currency_id)
        self.assertEqual(entry.last_purchase_date, confirmed.date)
        self.assertNotEqual(draft.state, "Purchase Order")
