# SPDX-License-Identifier: Apache-2.0
"""A vendor bill / debit note raised from a purchase order carries the real rate.

`exchange_rate` is filled by a ui_effect on the invoice form, which never runs when
a document is minted by a wizard — so a foreign-currency PO used to produce a bill
at a rate of 1.0 and book the wrong amount into the company's books. The rate is now
resolved in FinancialDocument.create().

Run with:
    ./fullfinity-server -c config.yaml test --module purchase -k exchange_rate
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, get_user_company


class BillExchangeRateTest(TestCase):
    RATE = 1.35

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        Contact = get_model("Contact")
        Product = get_model("Product")

        cls.company = await get_user_company(None)
        await cls.company.fetch_related("currency")
        cls.company_currency = cls.company.currency
        if cls.company_currency is None:
            # A bare test install (no country_code at DB create) leaves the base company
            # without a currency, so a "company currency" par case has nothing to book in.
            usd = await Currency.filter(name="USD").include_archived().first()
            if usd is None:
                usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)
            await cls.company.update(currency=usd.id)
            await cls.company.fetch_related("currency")
            cls.company_currency = cls.company.currency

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

        cls.vendor = await Contact.create(name="FX Bill Vendor", is_vendor=True)
        cls.product = await Product.create(name="FX Purchased Product", track_inventory=False)
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()

    async def _confirmed_po(self, currency, qty=3, price=135.0):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        po = await PurchaseOrder.create(vendor=self.vendor.id, currency=currency.id, date=date.today())
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="FX widget",
            product_variant=self.variant.id,
            quantity=qty,
            unit_price=price,
        )
        await po.action_confirm()
        return await PurchaseOrder.filter(id=po.id).first()

    async def _bill_of(self, po):
        CreateBillWizard = get_model("CreateBillWizard")
        wizard = await CreateBillWizard.new({"order": po.id, "bill_date": date.today()})
        await wizard.action_create_bill()
        await po.fetch_related("lines")
        line_ids = [line.id for line in po.lines or []]
        bill_lines = (
            await get_model("FinancialDocumentLine")
            .filter(purchase_lines__id__in=line_ids)
            .prefetch_related("financial_document")
            .all()
        )
        for bl in bill_lines:
            if bl.financial_document:
                return bl.financial_document
        return None

    async def test_bill_from_foreign_currency_po_uses_rate(self):
        if not self.foreign:
            self.skipTest("no second currency available to test against")
        po = await self._confirmed_po(self.foreign)
        bill = await self._bill_of(po)
        self.assertIsNotNone(bill, "billing the PO should produce a vendor bill")
        self.assertAlmostEqual(bill.exchange_rate, self.RATE, places=6)

    async def test_bill_in_company_currency_stays_at_par(self):
        po = await self._confirmed_po(self.company_currency)
        bill = await self._bill_of(po)
        self.assertIsNotNone(bill)
        self.assertAlmostEqual(bill.exchange_rate, 1.0, places=6)
