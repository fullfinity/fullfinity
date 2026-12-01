# SPDX-License-Identifier: Apache-2.0
"""Gift cards sold and spent on sales orders reach the books, on one account.

Two shipped faults these pin:
- a line selling 2 gift cards at 50 minted two cards of 100 (each card took the whole line);
- a gift card spent on an order drew the card down and booked nothing: the invoice raised
  from the order stayed open for the card's share, and the liability was never relieved.
  A card SOLD on an order was invoiced to revenue rather than to that liability.
"""

import uuid

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.testing import TestCase


class TestGiftCardBooks(TestCase):
    @classmethod
    async def setUpClass(cls):
        Contact = get_model("Contact")
        Product = get_model("Product")
        u = uuid.uuid4().hex[:6]
        cls.contact = await Contact.create(name=f"Gift Customer {u}", is_customer=True)
        # A sale tax on the card product: selling the card must still charge none of it.
        cls.vat = (await get_model("Tax").create(
            name=f"VAT 10 {u}", rate=10.0, computation_method="Exclusive", applies_on="Both",
        ))[0]
        card_product = await Product.create(name=f"Gift Card {u}", track_inventory=False, is_gift_card=True)
        await card_product.update(sale_taxes=[["link", cls.vat.id]])
        goods = await Product.create(name=f"Goods {u}", track_inventory=False)
        Variant = get_model("ProductVariant")
        cls.card_variant = await Variant.filter(product=card_product.id).first()
        cls.goods_variant = await Variant.filter(product=goods.id).first()

    async def _order(self, variant, qty, price):
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(contact=self.contact.id, invoice_policy="Ordered Quantities")
        await get_model("SaleOrderLine").create(
            order=order.id, display_type="Product", description="Line",
            product_variant=variant.id, quantity=qty, unit_price=price,
        )
        return await SaleOrder.filter(id=order.id).first()

    async def _invoice(self, order):
        wizard = await get_model("CreateInvoiceWizard").new({"order": order.id, "invoice_type": "Regular"})
        await wizard.action_create_invoice()
        await order.fetch_related("lines")
        line = await get_model("FinancialDocumentLine").filter(
            sale_lines__id__in=[line.id for line in order.lines]).prefetch_related("financial_document").first()
        invoice = await get_model("FinancialDocument").filter(id=line.financial_document_id).first()
        await invoice.post()
        return await get_model("FinancialDocument").filter(id=invoice.id).first()

    async def test_two_cards_sold_are_worth_one_unit_each(self):
        with elevate():
            order = await self._order(self.card_variant, 2, 50.0)
            await order.action_confirm()
            await order.fetch_related("lines")
            cards = await get_model("GiftCard").filter(source_line=order.lines[0].id).all()
        self.assertEqual(sorted(float(card.initial_balance) for card in cards), [50.0, 50.0])

    async def test_unit_values_add_up_to_what_was_paid(self):
        values = get_model("GiftCard").unit_values(100.0, 3, 0.01)
        self.assertEqual(len(values), 3)
        self.assertAlmostEqual(sum(values), 100.0, places=2)

    async def test_a_card_sold_on_an_order_is_invoiced_to_the_liability(self):
        with elevate():
            order = await self._order(self.card_variant, 1, 50.0)
            await order.action_confirm()
            invoice = await self._invoice(order)
            await invoice.fetch_related("lines")
            liability = await get_model("GiftCard").liability_account(order.company_id)
        self.assertEqual([line.account_id for line in invoice.lines if line.display_type == "Product"],
                         [liability.id])

    async def test_a_card_spent_on_an_order_settles_the_invoice_from_the_liability(self):
        GiftCard = get_model("GiftCard")
        with elevate():
            order = await self._order(self.goods_variant, 1, 80.0)
            card = (await GiftCard.create(
                code=f"GC-T{uuid.uuid4().hex[:8].upper()}", initial_balance=30.0, state="Active",
                company=order.company_id, currency=order.currency_id,
            ))[0]
            await order.action_apply_coupon(card.code)
            await order.action_confirm()
            invoice = await self._invoice(order)

            application = await get_model("SaleOrderGiftCard").filter(order=order.id).first()
            payment = await get_model("Payment").filter(id=application.payment_id).first()
            await payment.fetch_related("entry", "entry__lines")
            liability = await GiftCard.liability_account(order.company_id)

        self.assertEqual(payment.state, "Posted")
        debit = [line for line in payment.entry.lines if line.debit]
        self.assertEqual([(line.account_id, float(line.debit)) for line in debit], [(liability.id, 30.0)])
        # The invoice raised from the order is settled by the card's share, not left open.
        self.assertAlmostEqual(float(invoice.total_due), 50.0, places=2)

    async def test_spending_a_card_is_booked_once(self):
        with elevate():
            order = await self._order(self.goods_variant, 1, 40.0)
            card = (await get_model("GiftCard").create(
                code=f"GC-T{uuid.uuid4().hex[:8].upper()}", initial_balance=40.0, state="Active",
                company=order.company_id, currency=order.currency_id,
            ))[0]
            await order.action_apply_coupon(card.code)
            await order.action_confirm()
            application = await get_model("SaleOrderGiftCard").filter(order=order.id).first()
            first = application.payment_id
            await application.record_payment()
            application = await get_model("SaleOrderGiftCard").filter(order=order.id).first()
        self.assertEqual(application.payment_id, first)

    async def test_a_card_sold_on_an_order_is_untaxed_as_at_the_register(self):
        """Regression: the order charged the card product's taxes; the register charged none."""
        with elevate():
            order = await self._order(self.card_variant, 1, 50.0)
            await order.fetch_related("lines", "lines__taxes")
            self.assertEqual(list(order.lines[0].taxes or []), [])
            self.assertAlmostEqual(float(order.total), 50.0, places=2)
            # The one answer every line model asks.
            self.assertEqual(await get_model("TaxRule").line_taxes(self.card_variant, "Sale"), [])
            self.assertTrue(await get_model("GiftCard").sells_a_card(self.card_variant))
            self.assertFalse(await get_model("GiftCard").sells_a_card(self.goods_variant))

    async def _spend(self, price, balance):
        order = await self._order(self.goods_variant, 1, price)
        card = (await get_model("GiftCard").create(
            code=f"GC-T{uuid.uuid4().hex[:8].upper()}", initial_balance=balance, state="Active",
            company=order.company_id, currency=order.currency_id,
        ))[0]
        await order.action_apply_coupon(card.code)
        await order.action_confirm()
        return await get_model("SaleOrder").filter(id=order.id).first(), card

    async def _balance(self, card):
        card = await get_model("GiftCard").filter(id=card.id).first()
        return float(card.current_balance)

    async def test_cancelling_the_order_puts_the_card_back_and_voids_its_payment(self):
        """Regression: cancelling an order left its gift card spent — and, once the spend was
        booked, the amount would also have sat on the customer's account as a credit."""
        with elevate():
            order, card = await self._spend(80.0, 30.0)
            self.assertAlmostEqual(await self._balance(card), 0.0, places=2)
            application = await get_model("SaleOrderGiftCard").filter(order=order.id).first()
            payment_id = application.payment_id

            await order.action_cancel()

            self.assertAlmostEqual(await self._balance(card), 30.0, places=2)
            payment = await get_model("Payment").filter(id=payment_id).first()
            self.assertEqual(payment.state, "Cancelled")
            application = await get_model("SaleOrderGiftCard").filter(order=order.id).first()
            self.assertIsNone(application.payment_id)
            # Running the way back again changes nothing.
            await application.reverse_payment()
            self.assertAlmostEqual(await self._balance(card), 30.0, places=2)

    async def test_a_cancelled_order_confirmed_again_spends_the_card_again(self):
        with elevate():
            order, card = await self._spend(80.0, 30.0)
            await order.action_cancel()
            order = await get_model("SaleOrder").filter(id=order.id).first()
            await order.action_reset_draft()
            order = await get_model("SaleOrder").filter(id=order.id).first()
            await order.action_confirm()
            application = await get_model("SaleOrderGiftCard").filter(order=order.id).first()
        self.assertAlmostEqual(await self._balance(card), 0.0, places=2)
        self.assertIsNotNone(application.payment_id)

    async def test_an_order_whose_card_already_paid_an_invoice_cannot_be_cancelled(self):
        """The card's payment is a customer credit; once it has paid an invoice the value is
        spent on a posted document, and the way back is a credit note."""
        from fullfinity.engine.base import UserError

        with elevate():
            order, card = await self._spend(80.0, 30.0)
            other = await self._order(self.goods_variant, 1, 40.0)
            await other.action_confirm()
            invoice = await self._invoice(other)
            application = await get_model("SaleOrderGiftCard").filter(order=order.id).first()
            payment = await get_model("Payment").filter(id=application.payment_id).first()
            await payment.apply_to_document(invoice)
            with self.assertRaises(UserError):
                await order.action_cancel()
        self.assertAlmostEqual(await self._balance(card), 0.0, places=2)
