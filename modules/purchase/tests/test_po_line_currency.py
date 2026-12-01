# SPDX-License-Identifier: Apache-2.0
"""A PO line's auto-populated unit price is expressed in the ORDER's currency.

When a product is dropped on a foreign-currency PO, its price source — the vendor
price-list entry (in that entry's own currency) or the variant cost (in company
currency) — used to land verbatim in the line, so a EUR PO showed a USD-magnitude
number. The line's price (`PurchaseOrderLine.price_terms`) now converts the source price
into the order currency at the order-date rate — on every path, so these tests create the
line the way an import or the API does, without a price, and read what it derived.

Uses a dedicated company with a known base currency (the bare test install leaves
the base company currency unset) so the conversion has a stable USD->EUR rate.

Run with:
    ./fullfinity-server -c config.yaml test --module purchase -k currency_into
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, as_company


class PoLineCurrencyTest(TestCase):
    RATE = 1.35  # 1 EUR = 1.35 USD (company currency)
    COST = 135.0

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Product = get_model("Product")

        cls.usd = await Currency.filter(name="USD").include_archived().first()
        if cls.usd is None:
            cls.usd = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)
        cls.eur = await Currency.filter(name="EUR").include_archived().first()
        if cls.eur is None:
            cls.eur = await Currency.create(name="EUR", symbol="€", rounding=0.01, active=True)

        # A dedicated company with a known base currency (USD), so we control the rate.
        cls.company = await Company.create(name="FX PO Test Co", currency=cls.usd.id)
        await get_model("CurrencyRate").create(
            currency=cls.eur.id, company=cls.company.id, date=date.today(), rate=cls.RATE
        )

        cls.vendor = await Contact.create(name="FX PO Vendor", is_vendor=True)
        # Cost is stored in company currency; get_cost_price falls back to product.cost_price.
        cls.product = await Product.create(
            name="FX PO Product", track_inventory=False, cost_price=cls.COST
        )
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()

    async def _line_on(self, currency):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        with as_company(self.company.id):
            po = await PurchaseOrder.create(
                vendor=self.vendor.id,
                currency=currency.id,
                company=self.company.id,
                date=date.today(),
            )
            line = await PurchaseOrderLine.create(
                order=po.id,
                display_type="Product",
                product_variant=self.variant.id,
                quantity=1,
            )
        return line

    async def test_cost_fallback_stays_at_par_in_company_currency(self):
        line = await self._line_on(self.usd)
        self.assertAlmostEqual(line.unit_price, self.COST, places=2)

    async def test_cost_fallback_converts_into_foreign_currency(self):
        line = await self._line_on(self.eur)
        # 135 USD / 1.35 = 100 EUR
        self.assertAlmostEqual(line.unit_price, self.COST / self.RATE, places=2)

    async def test_vendor_price_in_order_currency_is_untouched(self):
        ProductVendor = get_model("ProductVendor")
        await ProductVendor.create(
            product=self.product.id,
            vendor=self.vendor.id,
            price=200.0,
            currency=self.eur.id,
        )
        line = await self._line_on(self.eur)
        # Vendor price already in EUR, PO in EUR -> no conversion.
        self.assertAlmostEqual(line.unit_price, 200.0, places=2)
