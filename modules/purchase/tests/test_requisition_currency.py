# SPDX-License-Identifier: Apache-2.0
"""A requisition's estimate is in the REQUISITION's currency, from the vendor's own.

A vendor price list carries its own currency — vendors quote in theirs, which is the whole
point of the field — while `estimated_price` is Monetary in `requisition__currency`. Copying
one to the other put the vendor's number on an estimate denominated in another currency, and
an estimate is what a buyer approves a spend against.

The rate is deliberately 0.5 ("1 foreign = 0.5 home"), so a home figure DOUBLES: a ratio no
rounding produces by accident, so this cannot pass because the conversion quietly did nothing.

Run with:
    ./fullfinity-server -c config.yaml test --module purchase -k test_requisition_currency
"""

from datetime import date

from fullfinity.engine.base import elevate, get_model, get_user_company
from fullfinity.engine.testing import TestCase


class RequisitionCurrencyTest(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")

        cls.company = await get_user_company(None)
        await cls.company.fetch_related("currency")
        cls.home = cls.company.currency
        with elevate():
            cls.foreign = await (
                Currency.filter(name__neq=cls.home.name).include_archived().first()
            )
            if cls.foreign and not cls.foreign.active:
                await cls.foreign.update(active=True)
            existing = await CurrencyRate.filter(
                currency=cls.foreign.id, company=cls.company.id, date=date.today()
            ).first()
            if existing:
                await existing.update(rate=0.5)
            else:
                await CurrencyRate.create(
                    currency=cls.foreign.id, company=cls.company.id,
                    rate=0.5, date=date.today(),
                )

        vendor = (await get_model("Contact").create(
            name="Requisition FX Vendor", is_vendor=True
        ))[0]
        product = (await get_model("Product").create(
            name="Requisition FX Item", track_inventory=False
        ))[0]
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()
        # The vendor quotes 100 in the HOME currency.
        await get_model("ProductVendor").create(
            vendor=vendor.id, product=product.id, price=100.0, currency=cls.home.id,
        )

    async def test_the_estimate_is_stated_in_the_requisitions_currency(self):
        Requisition = get_model("PurchaseRequisition")
        Line = get_model("PurchaseRequisitionLine")

        req = (await Requisition.create(name="REQ-FX", currency=self.foreign.id))[0]
        line = (await Line.create(
            requisition=req.id, product_variant=self.variant.id, quantity=1.0,
        ))[0]

        # No form involved: the estimate is the line's own derivation.
        self.assertEqual(
            line.estimated_price, 200.0,
            "100.0 here means the vendor's quote was copied onto an estimate denominated in "
            "a different currency",
        )
