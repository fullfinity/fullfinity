# SPDX-License-Identifier: Apache-2.0
"""Vendor lead time driving the Expected Date on a purchase order.

Run with:
    ./fullfinity-server -c config.yaml test --module purchase -k lead_time
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from datetime import date, timedelta
import uuid


class VendorLeadTimeTestBase(TestCase):
    async def _vendor(self, name="Lead Time Vendor"):
        return await get_model("Contact").create(name=f"{name} {uuid.uuid4().hex[:6]}")

    async def _product_from(self, vendor, lead_days, price=10.0, min_qty=1.0):
        Product = get_model("Product")
        ProductVendor = get_model("ProductVendor")

        product = await Product.create(name=f"Lead Part {uuid.uuid4().hex[:6]}", purchase_allowed=True)
        await ProductVendor.create(
            product=product.id,
            vendor=vendor.id,
            price=price,
            min_qty=min_qty,
            lead_time=lead_days,
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        return product, variant

    async def _order(self, vendor, lines):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")

        order = await PurchaseOrder.create(vendor=vendor.id, date=date.today())
        for variant, qty in lines:
            await PurchaseOrderLine.create(
                order=order.id,
                display_type="Product",
                description="Lead Time Line",
                product_variant=variant.id,
                quantity=qty,
                unit_price=10.0,
            )
        return await PurchaseOrder.filter(id=order.id).first()


class TestExpectedDateFromVendorLeadTime(VendorLeadTimeTestBase):
    async def test_slowest_line_sets_the_receipt_date(self):
        """One receipt cannot arrive before its slowest line."""
        vendor = await self._vendor()
        _, fast = await self._product_from(vendor, lead_days=3)
        _, slow = await self._product_from(vendor, lead_days=21)

        # Lines added through the API — no form — date the order all the same.
        order = await self._order(vendor, [(fast, 1.0), (slow, 1.0)])

        self.assertEqual(order.expected_date, date.today() + timedelta(days=21))

    async def test_quantity_picks_up_the_matching_price_tier_lead(self):
        """A bulk tier can carry its own lead time, and ordering into it must use it."""
        ProductVendor = get_model("ProductVendor")
        vendor = await self._vendor()
        product, variant = await self._product_from(vendor, lead_days=5, min_qty=1.0)
        await ProductVendor.create(
            product=product.id,
            vendor=vendor.id,
            price=8.0,
            min_qty=100.0,
            lead_time=30,
        )

        small = await self._order(vendor, [(variant, 1.0)])
        self.assertEqual(small.expected_date, date.today() + timedelta(days=5))

        bulk = await self._order(vendor, [(variant, 250.0)])
        self.assertEqual(bulk.expected_date, date.today() + timedelta(days=30))

    async def test_a_date_the_buyer_agreed_is_not_overruled(self):
        """A real date from the vendor beats a pricelist estimate."""
        vendor = await self._vendor()
        _, variant = await self._product_from(vendor, lead_days=5)

        order = await self._order(vendor, [(variant, 1.0)])
        agreed = date.today() + timedelta(days=40)
        await order.update(expected_date=agreed)
        # Another line moves what the order depends on; the agreed date still stands.
        await get_model("PurchaseOrderLine").create(
            order=order.id, product_variant=variant.id, quantity=2.0,
        )
        order = await get_model("PurchaseOrder").filter(id=order.id).first()

        self.assertEqual(order.expected_date, agreed)

    async def test_a_slower_line_pushes_an_earlier_date_out(self):
        vendor = await self._vendor()
        _, fast = await self._product_from(vendor, lead_days=2)
        _, slow = await self._product_from(vendor, lead_days=15)
        order = await self._order(vendor, [(fast, 1.0)])
        self.assertEqual(order.expected_date, date.today() + timedelta(days=2))

        await get_model("PurchaseOrderLine").create(
            order=order.id, product_variant=slow.id, quantity=1.0,
        )
        order = await get_model("PurchaseOrder").filter(id=order.id).first()
        self.assertEqual(order.expected_date, date.today() + timedelta(days=15))

    async def test_an_order_created_in_one_call_is_dated(self):
        vendor = await self._vendor()
        _, variant = await self._product_from(vendor, lead_days=6)
        order = (await get_model("PurchaseOrder").create(
            vendor=vendor.id, date=date.today(),
            lines=[["create", {"product_variant": variant.id, "quantity": 1.0}]],
        ))[0]
        order = await get_model("PurchaseOrder").filter(id=order.id).first()
        self.assertEqual(order.expected_date, date.today() + timedelta(days=6))

    async def test_the_form_dates_the_order_as_its_vendor_is_picked(self):
        first = await self._vendor("Quick Vendor")
        slow = await self._vendor("Slow Vendor")
        product, variant = await self._product_from(first, lead_days=1)
        await get_model("ProductVendor").create(
            product=product.id, vendor=slow.id, price=10.0, min_qty=1.0, lead_time=25,
        )
        order = await self._order(first, [(variant, 1.0)])
        self.assertEqual(order.expected_date, date.today() + timedelta(days=1))

        on_form = await get_model("PurchaseOrder").new(
            {"id": order.id, "vendor": slow.id, "date": date.today().isoformat()}, False
        )
        on_form, changed = await on_form.trigger_ui_effects("vendor")
        self.assertEqual(on_form.expected_date, date.today() + timedelta(days=25))
        self.assertIn("expected_date", changed)

    async def test_receipt_buffer_is_added_on_top(self):
        CompanyConfig = get_model("CompanyConfig")
        vendor = await self._vendor()
        _, variant = await self._product_from(vendor, lead_days=5)
        order = await self._order(vendor, [(variant, 1.0)])

        await CompanyConfig.set_value("purchase_receipt_buffer_days", 2, order.company_id)
        # The next change to what the date is worked out from picks the buffer up.
        await order.update(date=date.today())
        await get_model("PurchaseOrderLine").create(
            order=order.id, product_variant=variant.id, quantity=1.0,
        )
        order = await get_model("PurchaseOrder").filter(id=order.id).first()

        self.assertEqual(order.expected_date, date.today() + timedelta(days=7))
