# SPDX-License-Identifier: Apache-2.0
"""What a repair bills, and when it lets stock and invoices move.

Each test pins a bug that raised nothing when it happened:

- **Under Warranty changed nothing.** Its hint promised non-billable lines, but `billable`
  was a plain `default=True` and nothing read the flag — a warranty repair invoiced the
  customer in full unless every line was unticked by hand. `Bill Labor by Default` was read
  by nobody at all.
- **The invoice dropped the line discount**, billing the full price while the repair's own
  total showed the discounted one.
- **A second Create Invoice billed everything again** while the first invoice was still a
  draft (invoiced quantity follows posted documents only).
- **An invoiced repair could be cancelled**, putting the parts back on the shelf with the
  customer's invoice still standing.
- **End Repair ran its own stock check** on one arbitrary quant row, refusing a part the
  product's own policy allows to go negative.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, get_user_company, UserError


class TestRepairBilling(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.warehouse = await get_model("Warehouse").filter().first()
        await cls.warehouse.fetch_related("location_stock")
        cls.stock_loc = cls.warehouse.location_stock
        cls.customer = await get_model("Contact").filter(is_customer=True, parent__isnull=True).first()
        if not cls.customer:
            cls.customer = (await get_model("Contact").create(name="Repair Billing Customer", is_customer=True))[0]

    async def _order(self, **vals):
        base = dict(contact=self.customer, repair_kind="Job Work", product_description="Item",
                    warehouse=self.warehouse, source_location=self.stock_loc)
        base.update(vals)
        return (await get_model("RepairOrder").create(**base))[0]

    async def _line(self, order, **vals):
        base = dict(repair_order=order.id, display_type="Labor", description="Bench time",
                    quantity=1.0, unit_price=50.0)
        base.update(vals)
        return (await get_model("RepairOrderLine").create(**base))[0]

    async def _reload_line(self, line):
        return await get_model("RepairOrderLine").filter(id=line.id).first()

    async def _product(self, name, **vals):
        product = (await get_model("Product").create(name=name, track_inventory=True, **vals))[0]
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def _repaired(self, order):
        await order.action_confirm()
        await order.action_start_repair()
        await order.action_end_repair()
        return await get_model("RepairOrder").filter(id=order.id).first()

    # ── warranty and the labor setting decide what is billed ──
    async def test_warranty_repair_lines_are_not_billed(self):
        order = await self._order(under_warranty=True)
        labor = await self._line(order)
        part = await self._line(order, display_type="Part", description="Spare")
        self.assertFalse((await self._reload_line(labor)).billable)
        self.assertFalse((await self._reload_line(part)).billable)
        order = await get_model("RepairOrder").filter(id=order.id).first()
        self.assertEqual(order.invoice_status, "No Charge")

    async def test_clearing_warranty_bills_the_lines_again(self):
        order = await self._order(under_warranty=True)
        labor = await self._line(order)
        await order.update(under_warranty=False)
        self.assertTrue((await self._reload_line(labor)).billable)

    async def test_a_line_marked_billable_on_a_warranty_repair_stays_billable(self):
        order = await self._order(under_warranty=True)
        extra = await self._line(order, description="Not covered: cosmetic damage", billable=True)
        self.assertTrue((await self._reload_line(extra)).billable)

    async def test_labor_follows_bill_labor_by_default(self):
        company = await get_user_company(None)
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("repair_invoice_labor", False, company.id)
        try:
            order = await self._order()
            labor = await self._line(order)
            part = await self._line(order, display_type="Part", description="Spare")
            self.assertFalse((await self._reload_line(labor)).billable)
            self.assertTrue((await self._reload_line(part)).billable)
        finally:
            await CompanyConfig.set_value("repair_invoice_labor", True, company.id)

    # ── invoicing ──
    async def test_invoice_carries_the_line_discount(self):
        order = await self._repaired(await self._order_with_labor(discount=10.0))
        await order.action_create_invoice()
        inv_line = await self._only_invoice_line(order)
        self.assertAlmostEqual(inv_line.discount, 10.0, places=2)
        self.assertAlmostEqual(inv_line.subtotal, 90.0, places=2)

    async def test_second_create_invoice_does_not_bill_a_draft_again(self):
        order = await self._repaired(await self._order_with_labor())
        await order.action_create_invoice()
        with self.assertRaises(UserError):
            await order.action_create_invoice()
        order = await get_model("RepairOrder").filter(id=order.id).first()
        self.assertEqual(order.invoices_count, 1)

    async def test_invoice_is_dated_by_the_company_day(self):
        """The invoice is dated by its company's day, not the server's: with only the company's
        clock moved, a server-date invoice would carry the real date and miss the period."""
        from datetime import date

        from fullfinity.engine.base import company_today

        order = await self._repaired(await self._order_with_labor())
        with self.move_clock(days=3):
            await order.action_create_invoice()
            today = await company_today(order.company_id)
        self.assertNotEqual(today, date.today())
        ids = await order._invoice_ids()
        invoice = await get_model("FinancialDocument").filter(id__in=list(ids)).first()
        self.assertEqual(invoice.date, today)

    async def test_an_invoiced_repair_cannot_be_cancelled(self):
        order = await self._repaired(await self._order_with_labor())
        await order.action_create_invoice()
        with self.assertRaises(UserError):
            await order.action_cancel()
        order = await get_model("RepairOrder").filter(id=order.id).first()
        self.assertEqual(order.state, "Repaired")

    async def _order_with_labor(self, **line_vals):
        order = await self._order()
        await self._line(order, quantity=1.0, unit_price=100.0, **line_vals)
        return order

    async def _only_invoice_line(self, order):
        ids = await order._invoice_ids()
        self.assertEqual(len(ids), 1)
        lines = await get_model("FinancialDocumentLine").filter(financial_document__id__in=list(ids)).all()
        product_lines = [l for l in lines if l.display_type in (None, "Product")]
        self.assertEqual(len(product_lines), 1)
        return product_lines[0]

    # ── stock: the move's own guard decides ──
    async def test_end_repair_follows_allow_negative_stock(self):
        variant = await self._product("Repair Negative OK Part", allow_negative_stock=True)
        order = await self._order()
        await self._line(order, display_type="Part", product_variant=variant.id, description="Part")
        order = await self._repaired(order)
        self.assertEqual(order.state, "Repaired")

    async def test_end_repair_refuses_a_part_that_is_not_in_stock(self):
        variant = await self._product("Repair Strict Part", allow_negative_stock=False)
        order = await self._order()
        await self._line(order, display_type="Part", product_variant=variant.id, description="Part")
        await order.action_confirm()
        await order.action_start_repair()
        with self.assertRaises(UserError):
            await order.action_end_repair()

    async def test_warranty_cannot_change_once_invoiced(self):
        """Changing the warranty re-derives Billable on every line, so once an invoice
        stands the change is refused instead of rewriting billed lines."""
        order = await self._repaired(await self._order_with_labor())
        await order.action_create_invoice()
        with self.assertRaises(UserError):
            await order.update(under_warranty=True)

    async def test_a_line_marked_not_billable_stays_so_through_invoicing(self):
        order = await self._order()
        await self._line(order, description="Billed", unit_price=100.0)
        goodwill = await self._line(order, description="Goodwill", billable=False)
        order = await self._repaired(order)
        await order.action_create_invoice()
        self.assertFalse((await self._reload_line(goodwill)).billable)
        self.assertEqual(len(await order._invoice_ids()), 1)
