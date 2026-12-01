# SPDX-License-Identifier: Apache-2.0
"""A quote template line is priced in the TEMPLATE's currency, not the product's.

`SaleQuoteTemplateLine.unit_price` is Monetary in `template__company__currency`, and the
product carries its price in whatever currency it was priced in. Taking one straight onto the
other put the product's number on a line labelled in a different currency — and a template is
the worst place for that, because every quotation built from it inherits the figure.

The rate is deliberately 0.5 ("1 foreign = 0.5 home"), so a home-priced figure DOUBLES: a
ratio no rounding produces by accident, so this cannot pass because the conversion quietly
did nothing.

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k test_quote_template_currency
"""

from datetime import date

from fullfinity.engine.base import elevate, get_model, get_user_company
from fullfinity.engine.testing import TestCase


class QuoteTemplateCurrencyTest(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")

        cls.company = await get_user_company(None)
        await cls.company.fetch_related("currency")
        with elevate():
            cls.foreign = await (
                Currency.filter(name__neq=cls.company.currency.name).include_archived().first()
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

        # Priced in the FOREIGN currency, while the template's company books in the home one —
        # so the line must convert the other way, 100 foreign -> 50 home.
        product = (await get_model("Product").create(
            name="Template FX Item", sale_price=100.0,
            currency=cls.foreign.id, track_inventory=False,
        ))[0]
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()

    async def test_the_line_price_is_in_the_templates_currency(self):
        Template = get_model("SaleQuoteTemplate")
        Line = get_model("SaleQuoteTemplateLine")

        template = (await Template.create(name="FX Template", company=self.company.id))[0]
        # Created with no price, as an import or the API would: the line prices itself.
        line = (await Line.create(
            template=template.id, product_variant=self.variant.id,
            description="Template FX Item", quantity=1.0,
        ))[0]

        self.assertEqual(
            line.unit_price, 50.0,
            "100 foreign units is 50 home — 100.0 here means the product's figure was copied "
            "onto a line denominated in another currency",
        )
