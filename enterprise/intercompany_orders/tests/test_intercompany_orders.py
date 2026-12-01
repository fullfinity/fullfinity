# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A confirmed order between two companies of the database creates the other side's order.

Pinned here: a sale creates the buyer's draft purchase order, and a purchase the seller's
draft quotation, each with the lines it came from; the created order never sends one back;
cancelling cancels the counterpart, and one the other company has billed stays and both
orders say why; confirming again after a reset brings the same counterpart back; and the
bill created from the seller's invoice is billed against the buyer's purchase order.

Run: ./fullfinity-server -c config.yaml test --module intercompany_orders
"""

from datetime import date

from fullfinity.engine.base import as_company, get_model
# ABSOLUTE: the runner loads a test file with no parent package.
from fullfinity.enterprise.intercompany.tests.test_intercompany_invoices import IntercompanyFixture


class OrderFixture(IntercompanyFixture):

    async def _sale(self, quantity=4.0, price=25.0, confirm=True):
        SaleOrder = get_model("SaleOrder")
        with as_company(self.seller.id):
            order = (await SaleOrder.create(contact=self.buyer_contact.id, company=self.seller.id))[0]
            await get_model("SaleOrderLine").create(
                order=order.id, display_type="Product", description="IC line",
                product_variant=self.variant.id, quantity=quantity, unit_price=price,
            )
            order = await SaleOrder.filter(id=order.id).first()
            if confirm:
                await order.action_confirm()
            return await SaleOrder.filter(id=order.id).first()

    async def _purchase(self, quantity=3.0, price=12.0, confirm=True):
        PurchaseOrder = get_model("PurchaseOrder")
        with as_company(self.buyer.id):
            order = (await PurchaseOrder.create(vendor=self.seller_contact.id, company=self.buyer.id))[0]
            await get_model("PurchaseOrderLine").create(
                order=order.id, display_type="Product", description="IC line",
                product=self.product.id, product_variant=self.variant.id, quantity=quantity, unit_price=price,
            )
            order = await PurchaseOrder.filter(id=order.id).first()
            if confirm:
                await order.action_confirm()
            return await PurchaseOrder.filter(id=order.id).first()

    async def _link(self, **kwargs):
        return await get_model("IntercompanyOrderLink").filter(**kwargs).first()

    async def _purchase_of(self, sale):
        link = await self._link(sale_order=sale.id)
        if not link:
            return None
        with as_company(self.buyer.id):
            return await get_model("PurchaseOrder").filter(id=link.purchase_order_id).prefetch_related("lines").first()

    async def _sale_of(self, purchase):
        link = await self._link(purchase_order=purchase.id)
        if not link:
            return None
        with as_company(self.seller.id):
            return await get_model("SaleOrder").filter(id=link.sale_order_id).prefetch_related("lines").first()

    async def _notes(self, model, record_id):
        return [
            m.content for m in await get_model("Message").filter(
                model=model, document=record_id, message_type="Note",
            ).all()
        ]


class SaleCreatesPurchaseTest(OrderFixture):

    async def test_confirming_a_sale_creates_the_buyers_draft_purchase_order(self):
        sale = await self._sale(quantity=4.0, price=25.0)
        purchase = await self._purchase_of(sale)
        self.assertIsNotNone(purchase)
        self.assertEqual(purchase.state, "RFQ")
        self.assertEqual(purchase.company_id, self.buyer.id)
        self.assertEqual(purchase.vendor_id, self.seller_contact.id)
        self.assertEqual(purchase.vendor_reference, sale.name)
        lines = [line for line in purchase.lines if line.display_type == "Product"]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].product_variant_id, self.variant.id)
        self.assertAlmostEqual(lines[0].quantity, 4.0)
        self.assertAlmostEqual(lines[0].unit_price, 25.0)
        with as_company(self.seller.id):
            sale_line = await get_model("SaleOrderLine").filter(order=sale.id, display_type="Product").first()
        self.assertEqual(lines[0].intercompany_line, sale_line.id)

    async def test_confirming_the_created_purchase_order_sends_nothing_back(self):
        sale = await self._sale()
        purchase = await self._purchase_of(sale)
        with as_company(self.buyer.id):
            await purchase.action_confirm()
        self.assertEqual(await get_model("IntercompanyOrderLink").filter(purchase_order=purchase.id).count(), 1)

    async def test_a_buyer_that_takes_no_orders_gets_none(self):
        await get_model("Company").update([self.buyer], intercompany_receive_orders=False)
        sale = await self._sale()
        self.assertIsNone(await self._purchase_of(sale))

    async def test_each_order_names_the_other(self):
        sale = await self._sale()
        purchase = await self._purchase_of(sale)
        with as_company(self.seller.id):
            seen = await get_model("SaleOrder").filter(id=sale.id).first()
            self.assertEqual(seen.intercompany_order, f"{purchase.name} in {self.buyer.name}")
        with as_company(self.buyer.id):
            seen = await get_model("PurchaseOrder").filter(id=purchase.id).first()
            self.assertEqual(seen.intercompany_order, f"{sale.name} in {self.seller.name}")


class PurchaseCreatesSaleTest(OrderFixture):

    async def test_confirming_a_purchase_creates_the_sellers_draft_quotation(self):
        purchase = await self._purchase(quantity=3.0, price=12.0)
        sale = await self._sale_of(purchase)
        self.assertIsNotNone(sale)
        self.assertEqual(sale.state, "Quote")
        self.assertEqual(sale.company_id, self.seller.id)
        self.assertEqual(sale.contact_id, self.buyer_contact.id)
        lines = [line for line in sale.lines if line.display_type == "Product"]
        self.assertEqual([(line.quantity, line.unit_price) for line in lines], [(3.0, 12.0)])


class CancellingOrdersTest(OrderFixture):

    async def test_cancelling_the_sale_cancels_the_draft_purchase_order(self):
        sale = await self._sale()
        with as_company(self.seller.id):
            await sale.action_cancel()
        self.assertEqual((await self._purchase_of(sale)).state, "Cancelled")

    async def test_a_billed_purchase_order_stays_and_both_orders_say_why(self):
        sale = await self._sale()
        purchase = await self._purchase_of(sale)
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        FinancialDocument = get_model("FinancialDocument")
        with as_company(self.buyer.id):
            await purchase.action_confirm()
            line = await PurchaseOrderLine.filter(order=purchase.id, display_type="Product").first()
            bill = (await FinancialDocument.create(
                type="Vendor Bill", contact=self.seller_contact.id, company=self.buyer.id, date=date.today(),
            ))[0]
            await bill.update(lines=[["create", {
                "product": self.variant.id, "quantity": line.quantity, "unit_price": line.unit_price,
                "purchase_lines": [["link", [line.id]]],
            }]])
            await bill.post()
        with as_company(self.seller.id):
            await sale.action_cancel()
        kept = await self._purchase_of(sale)
        self.assertEqual(kept.state, "Purchase Order")
        self.assertTrue(await self._notes("PurchaseOrder", purchase.id))
        self.assertTrue(any("could not be cancelled" in (n or "") for n in await self._notes("SaleOrder", sale.id)))

    async def test_confirming_again_after_a_reset_brings_the_same_order_back(self):
        sale = await self._sale(quantity=2.0)
        first = await self._purchase_of(sale)
        SaleOrder = get_model("SaleOrder")
        with as_company(self.seller.id):
            await sale.action_cancel()
            sale = await SaleOrder.filter(id=sale.id).first()
            await sale.action_reset_draft()
            line = await get_model("SaleOrderLine").filter(order=sale.id, display_type="Product").first()
            await line.update(quantity=6.0)
            sale = await SaleOrder.filter(id=sale.id).first()
            await sale.action_confirm()
        again = await self._purchase_of(sale)
        self.assertEqual(again.id, first.id)
        self.assertEqual(again.state, "RFQ")
        self.assertEqual([line.quantity for line in again.lines if line.display_type == "Product"], [6.0])
        self.assertEqual(await get_model("IntercompanyOrderLink").filter(sale_order=sale.id).count(), 1)


class BillAgainstThePurchaseOrderTest(OrderFixture):

    async def test_the_bill_from_the_sellers_invoice_bills_the_buyers_purchase_order(self):
        sale = await self._sale(quantity=2.0, price=30.0)
        purchase = await self._purchase_of(sale)
        with as_company(self.buyer.id):
            await purchase.action_confirm()
        SaleOrderLine = get_model("SaleOrderLine")
        FinancialDocument = get_model("FinancialDocument")
        with as_company(self.seller.id):
            sale_line = await SaleOrderLine.filter(order=sale.id, display_type="Product").first()
            invoice = (await FinancialDocument.create(
                type="Customer Invoice", contact=self.buyer_contact.id, company=self.seller.id, date=date.today(),
            ))[0]
            await invoice.update(lines=[["create", {
                "product": self.variant.id, "quantity": 2.0, "unit_price": 30.0,
                "sale_lines": [["link", [sale_line.id]]],
            }]])
            await invoice.post()
        bill = await self._mirror_of(invoice)
        with as_company(self.buyer.id):
            bill_line = await get_model("FinancialDocumentLine").filter(
                financial_document=bill.id, display_type="Product",
            ).prefetch_related("purchase_lines").first()
            purchase_line = await get_model("PurchaseOrderLine").filter(order=purchase.id, display_type="Product").first()
            self.assertEqual([line.id for line in bill_line.purchase_lines], [purchase_line.id])
            await bill.post()
            purchase_line = await get_model("PurchaseOrderLine").filter(id=purchase_line.id).bypass_cache().first()
        self.assertAlmostEqual(purchase_line.qty_billed, 2.0)
