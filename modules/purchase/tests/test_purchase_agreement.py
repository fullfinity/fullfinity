# SPDX-License-Identifier: Apache-2.0
"""Blanket purchase agreements: call-offs draw the agreed quantity down at the agreed price."""

from datetime import date, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError


class TestPurchaseAgreement(TestCase):
    async def _setup(self, quantity=100, price=7.5, confirm=True, **agreement_vals):
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        PurchaseAgreement = get_model("PurchaseAgreement")
        PurchaseAgreementLine = get_model("PurchaseAgreementLine")

        vendor = await Contact.create(name="Agreement Vendor", is_vendor=True)
        product = await Product.create(name="Agreement Widget", track_inventory=False)
        variant = await ProductVariant.filter(product=product.id).first()
        vals = {"name": "BO-2026-STEEL", "vendor": vendor, "date_start": date.today()}
        vals.update(agreement_vals)
        agreement = (await PurchaseAgreement.create(**vals))[0]
        item = (await PurchaseAgreementLine.create(
            agreement=agreement, product_variant=variant, quantity=quantity, unit_price=price,
        ))[0]
        if confirm:
            await agreement.action_confirm()
        return vendor, variant, agreement, item

    async def _reload(self, model, record):
        return await get_model(model).filter(id=record.id).first()

    async def _counts(self, item):
        """(ordered, remaining) as the agreement's grid shows them."""
        row = await (
            get_model("PurchaseAgreementLine").filter(id=item.id)
            .with_fields("quantity", "qty_ordered", "qty_remaining").first()
        )
        return row.qty_ordered, row.qty_remaining

    async def _call_off(self, agreement):
        """Run New Order and return the RFQ it created."""
        await agreement.action_create_order()
        return await get_model("PurchaseOrder").filter(agreement=agreement.id).order_by("id DESC").first()

    async def _lines(self, order):
        return await get_model("PurchaseOrderLine").filter(order=order.id, display_type="Product").all()

    # -- call-offs ------------------------------------------------------------

    async def test_new_order_needs_a_confirmed_agreement(self):
        _vendor, _variant, agreement, _item = await self._setup(confirm=False)
        with self.assertRaises(UserError):
            await agreement.action_create_order()

    async def test_confirm_needs_lines(self):
        Agreement = get_model("PurchaseAgreement")
        vendor = await get_model("Contact").create(name="Empty Vendor", is_vendor=True)
        agreement = (await Agreement.create(name="BO-EMPTY", vendor=vendor))[0]
        with self.assertRaises(UserError):
            await agreement.action_confirm()

    async def test_call_off_uses_agreed_price_and_links_the_line(self):
        _vendor, _variant, agreement, item = await self._setup()
        order = await self._call_off(agreement)

        lines = await self._lines(order)
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].quantity, 100)
        self.assertEqual(lines[0].unit_price, 7.5)
        self.assertEqual(lines[0].agreement_line_id, item.id)

        agreement = await self._reload("PurchaseAgreement", agreement)
        self.assertEqual(agreement.order_count, 1)

    async def test_call_offs_draw_the_quantity_down(self):
        _vendor, _variant, agreement, item = await self._setup(quantity=100)

        first = await self._call_off(agreement)
        line = (await self._lines(first))[0]
        await line.update(quantity=30)
        await first.action_confirm()

        self.assertEqual(await self._counts(item), (30, 70))

        # The second call-off offers only what is left — not the full 100 again.
        second = await self._call_off(agreement)
        self.assertEqual((await self._lines(second))[0].quantity, 70)

    async def test_open_rfqs_reserve_quantity(self):
        _vendor, _variant, agreement, _item = await self._setup(quantity=50)
        await self._call_off(agreement)
        # The open RFQ already claims all 50: there is nothing left to call off.
        with self.assertRaises(UserError):
            await agreement.action_create_order()

    async def test_cancelled_order_gives_its_quantity_back(self):
        _vendor, _variant, agreement, item = await self._setup(quantity=50)
        order = await self._call_off(agreement)
        await order.action_cancel()
        self.assertEqual(await self._counts(item), (0, 50))

    async def test_confirm_refuses_more_than_is_left(self):
        _vendor, _variant, agreement, _item = await self._setup(quantity=40)
        order = await self._call_off(agreement)
        line = (await self._lines(order))[0]
        await line.update(quantity=60)
        with self.assertRaises(UserError):
            await order.action_confirm()

    async def test_call_off_refused_after_expiry(self):
        today = date.today()
        _vendor, _variant, agreement, _item = await self._setup(
            date_start=today - timedelta(days=30), date_end=today - timedelta(days=1)
        )
        with self.assertRaises(UserError):
            await agreement.action_create_order()

    async def test_expired_agreements_close_themselves(self):
        Agreement = get_model("PurchaseAgreement")
        today = date.today()
        _v, _p, expired, _i = await self._setup(
            date_start=today - timedelta(days=30), date_end=today - timedelta(days=1)
        )
        _v, _p, running, _i = await self._setup(date_end=today + timedelta(days=30))

        await Agreement.close_expired()

        self.assertEqual((await self._reload("PurchaseAgreement", expired)).state, "Closed")
        self.assertEqual((await self._reload("PurchaseAgreement", running)).state, "Confirmed")

    # -- the agreement prices ordinary orders ---------------------------------

    async def test_find_applicable_respects_vendor_dates_and_remaining(self):
        AgreementLine = get_model("PurchaseAgreementLine")
        today = date.today()
        vendor, variant, agreement, item = await self._setup(quantity=10)

        found = await AgreementLine.find_applicable(vendor=vendor, variant=variant)
        self.assertEqual(found.id, item.id)

        other = await get_model("Contact").create(name="Someone Else", is_vendor=True)
        self.assertIsNone(await AgreementLine.find_applicable(vendor=other, variant=variant))
        self.assertIsNone(
            await AgreementLine.find_applicable(
                vendor=vendor, variant=variant, as_of_date=today - timedelta(days=5)
            )
        )

        # Used up → no longer applicable.
        order = await self._call_off(agreement)
        self.assertIsNotNone(order)
        self.assertIsNone(await AgreementLine.find_applicable(vendor=vendor, variant=variant))

    async def test_ordinary_order_is_priced_and_linked_by_agreement(self):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        vendor, variant, agreement, item = await self._setup(quantity=100, price=7.5)

        order = (await PurchaseOrder.create(vendor=vendor))[0]
        terms = await PurchaseOrderLine.agreement_terms(order, variant)
        self.assertIsNotNone(terms)
        self.assertEqual(terms["agreement_line"].id, item.id)
        self.assertEqual(terms["unit_price"], 7.5)

        # Saving a line drawn against the agreement names the agreement on the header.
        await PurchaseOrderLine.create(
            order=order, display_type="Product", product_variant=variant,
            description="Widget", quantity=5, unit_price=terms["unit_price"],
            agreement_line=terms["agreement_line"],
        )
        order = await self._reload("PurchaseOrder", order)
        self.assertEqual(order.agreement_id, agreement.id)

    async def test_vendor_switch_drops_the_agreement(self):
        Contact = get_model("Contact")
        _vendor, _variant, agreement, item = await self._setup(quantity=100)
        order = await self._call_off(agreement)

        other = (await Contact.create(name="Switched Vendor", is_vendor=True))[0]
        await order.update(vendor=other)

        order = await self._reload("PurchaseOrder", order)
        self.assertIsNone(order.agreement_id)
        line = (await self._lines(order))[0]
        self.assertIsNone(line.agreement_line_id)
        self.assertEqual(await self._counts(item), (0, 100))

    # -- history is protected -------------------------------------------------

    async def test_ordered_items_cannot_be_rewritten(self):
        _vendor, _variant, agreement, item = await self._setup(quantity=100)
        order = await self._call_off(agreement)
        line = (await self._lines(order))[0]
        await line.update(quantity=60)

        item = await self._reload("PurchaseAgreementLine", item)
        with self.assertRaises(UserError):
            await item.update(quantity=50)
        with self.assertRaises(UserError):
            await item.delete()

        other = (await get_model("Contact").create(name="New Vendor", is_vendor=True))[0]
        agreement = await self._reload("PurchaseAgreement", agreement)
        with self.assertRaises(UserError):
            await agreement.update(vendor=other)

    async def test_dates_must_be_in_order(self):
        today = date.today()
        with self.assertRaises(ValidationError):
            await self._setup(
                confirm=False, date_start=today, date_end=today - timedelta(days=1)
            )
