# SPDX-License-Identifier: Apache-2.0
"""An invoice / credit note raised from a sales order carries the real rate.

`exchange_rate` is filled by a ui_effect on the invoice form, which never runs when a
document is minted by a wizard — so a foreign-currency order used to produce an invoice
at a rate of 1.0, translating the whole document into the company's books at par. The
rate is now resolved in FinancialDocument.create().

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k exchange_rate
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, get_user_company


class InvoiceExchangeRateTest(TestCase):
    RATE = 1.25

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")

        cls.company = await get_user_company(None)
        await cls.company.fetch_related("currency")
        cls.company_currency = cls.company.currency or await Currency.filter(name="USD").first()

        cls.foreign = await Currency.filter(name="EUR").include_archived().first()
        if cls.foreign and cls.company_currency and cls.foreign.id == cls.company_currency.id:
            cls.foreign = await Currency.filter(name="GBP").include_archived().first()

        if cls.foreign:
            # Upserted, not inserted: (currency, company, date) is unique and today's row for
            # the seeded company is contended — the sibling exchange-rate suite in another
            # module pins the same one. Which currency each picks as "foreign" depends on the
            # company's own, so a fixture elsewhere changing that quietly steers both onto the
            # same key, and whichever class ran second died in setUpClass on a constraint that
            # named nothing about either test.
            _existing = await get_model("CurrencyRate").filter(
                currency=cls.foreign.id, company=cls.company.id, date=date.today()
            ).first()
            if _existing:
                await _existing.update(rate=cls.RATE)
            else:
                await get_model("CurrencyRate").create(
                    currency=cls.foreign.id,
                    company=cls.company.id,
                    date=date.today(),
                    rate=cls.RATE,
                )

        cls.contact = await Contact.create(name="FX Invoice Customer", is_customer=True)
        cls.foreign_pricelist = await Pricelist.create(
            name="FX Pricelist", currency=(cls.foreign or cls.company_currency).id
        )
        cls.home_pricelist = await Pricelist.create(name="Home Pricelist", currency=cls.company_currency.id)
        cls.product = await Product.create(name="FX Sold Product", track_inventory=False)
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()

    async def _confirmed_order(self, pricelist, qty=1, price=405.0):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=pricelist.id,
            invoice_policy="Ordered Quantities",
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="FX widget",
            product_variant=self.variant.id,
            quantity=qty,
            unit_price=price,
        )
        await order.action_confirm()
        return await SaleOrder.filter(id=order.id).first()

    async def _invoice_of(self, order):
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        wizard = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        await wizard.action_create_invoice()
        await order.fetch_related("lines")
        line_ids = [line.id for line in order.lines or []]
        invoice_lines = (
            await get_model("FinancialDocumentLine")
            .filter(sale_lines__id__in=line_ids)
            .prefetch_related("financial_document")
            .all()
        )
        for il in invoice_lines:
            if il.financial_document:
                return il.financial_document
        return None

    async def test_invoice_from_foreign_currency_order_uses_rate(self):
        if not self.foreign:
            self.skipTest("no second currency available to test against")
        order = await self._confirmed_order(self.foreign_pricelist)
        invoice = await self._invoice_of(order)
        self.assertIsNotNone(invoice, "invoicing the order should produce an invoice")
        self.assertAlmostEqual(invoice.exchange_rate, self.RATE, places=6)

    async def test_invoice_in_company_currency_stays_at_par(self):
        order = await self._confirmed_order(self.home_pricelist)
        invoice = await self._invoice_of(order)
        self.assertIsNotNone(invoice)
        self.assertAlmostEqual(invoice.exchange_rate, 1.0, places=6)

    async def test_credit_note_from_return_uses_rate(self):
        """The return door mints its credit note through the same create()."""
        if not self.foreign:
            self.skipTest("no second currency available to test against")
        order = await self._confirmed_order(self.foreign_pricelist, qty=2)
        invoice = await self._invoice_of(order)
        if invoice.state == "Draft":
            await invoice.post()

        sale_return = await order._create_return_draft()
        await sale_return.action_confirm()
        await sale_return.fetch_related("credit_note")
        self.assertIsNotNone(sale_return.credit_note, "confirming a return should issue a credit note")
        self.assertAlmostEqual(sale_return.credit_note.exchange_rate, self.RATE, places=6)
