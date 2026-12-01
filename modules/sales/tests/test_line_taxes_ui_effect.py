# SPDX-License-Identifier: Apache-2.0
"""Picking a product on a QUOTE line must populate its taxes, and report them back.

`SaleOrderLine.on_product_change` reads the product's `sale_taxes` and assigns them —
but the browser only shows what the effect REPORTS as changed. A tax derived on the
server and never reported leaves the quote untaxed on screen, and the customer is quoted
a price without the VAT they will be charged. The invoicing side already pins this for
its own line; the sale order had no equivalent.

Drives the real form path (`new()` + `trigger_ui_effects`), like the invoicing test.
"""

import uuid
from datetime import date

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.utils import serialize

from fullfinity.modules.sales.tests.test_sales import SalesTestBase


class TestLineTaxesUiEffect(SalesTestBase):
    async def _taxed_product(self, rate=20.0):
        Product = get_model("Product")
        Tax = get_model("Tax")
        tag = uuid.uuid4().hex[:6]
        tax = await Tax.create(name=f"Quote VAT {tag}", rate=rate)
        product = await Product.create(
            name=f"Quote Taxed {tag}",
            sale_price=100.0,
            sale_allowed=True,
            track_inventory=False,
            sale_taxes=[["link", [tax.id]]],
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        return product, variant, tax

    async def _line_after_product_pick(self, order, variant):
        SaleOrderLine = get_model("SaleOrderLine")
        line = await SaleOrderLine.new(
            {"order": order.id, "product_variant": variant.id}, False
        )
        return await line.trigger_ui_effects("product_variant")

    async def test_a_quote_line_takes_the_products_sale_tax(self):
        _p, variant, tax = await self._taxed_product()
        order = await get_model("SaleOrder").create(contact=self.customer.id)

        line, changed = await self._line_after_product_pick(order, variant)

        self.assertEqual([t.id for t in (line.taxes or [])], [tax.id])
        self.assertIn(
            "taxes", changed,
            "the tax was derived but never reported to the browser — the quote shows none",
        )

    async def test_the_tax_survives_a_customer_on_their_own_pricelist(self):
        """The reported shape: a customer carrying a pricelist quoted with no VAT at all,
        while the same product at the till was taxed.

        The pricelist is in the company's OWN currency on purpose — a conversion is a
        separate variable, and this is asking whether repricing a line strips its tax.
        """
        Pricelist = get_model("Pricelist")
        Contact = get_model("Contact")

        _p, variant, tax = await self._taxed_product()
        await self.company_a.fetch_related("currency")
        pricelist = await Pricelist.create(
            name=f"Quote Account {uuid.uuid4().hex[:6]}",
            currency=self.company_a.currency.id,
        )
        contact = await Contact.create(
            name=f"Account Customer {uuid.uuid4().hex[:6]}",
            is_customer=True,
            pricelist=pricelist.id,
        )
        order = await get_model("SaleOrder").create(
            contact=contact.id, pricelist=pricelist.id, company=self.company_a.id
        )

        line, changed = await self._line_after_product_pick(order, variant)

        self.assertEqual(
            [t.id for t in (line.taxes or [])], [tax.id],
            "the customer's pricelist stripped the line's tax",
        )
        self.assertIn("taxes", changed)

    async def test_the_tax_survives_a_foreign_currency_pricelist(self):
        """The reported case exactly: a customer on a EUR pricelist against a company that
        books in another currency, so the line price goes through an FX conversion.

        The conversion resolves against the COMPANY BEING ACTED FOR, so the whole thing
        runs inside `as_company` — filing rates against one company while the ambient one
        is another is why an earlier version of this test failed on a missing rate rather
        than on the behaviour it was asking about.
        """
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")
        Contact = get_model("Contact")
        CurrencyRate = get_model("CurrencyRate")

        _p, variant, tax = await self._taxed_product()
        foreign = await Currency.filter(name__eq="EUR").include_archived().first()
        if not foreign:
            foreign = await Currency.create(name="EUR", symbol="€", rounding=0.01, active=True)

        await self.company_a.fetch_related("currency")
        with as_company(self.company_a.id):
            for ccy, rate in ((self.company_a.currency, 1.0), (foreign, 1.1663)):
                existing = await CurrencyRate.filter(
                    currency=ccy.id, company=self.company_a.id, date=date.today()
                ).first()
                if not existing:
                    await CurrencyRate.create(
                        currency=ccy.id, company=self.company_a.id,
                        date=date.today(), rate=rate,
                    )

            pricelist = await Pricelist.create(
                name=f"Quote FX {uuid.uuid4().hex[:6]}", currency=foreign.id
            )
            contact = await Contact.create(
                name=f"FX Customer {uuid.uuid4().hex[:6]}",
                is_customer=True,
                pricelist=pricelist.id,
            )
            order = await get_model("SaleOrder").create(
                contact=contact.id, pricelist=pricelist.id, company=self.company_a.id
            )

            line, changed = await self._line_after_product_pick(order, variant)

        self.assertEqual(
            [t.id for t in (line.taxes or [])], [tax.id],
            "a foreign-currency pricelist stripped the line's tax — the quote shows no VAT",
        )
        self.assertIn("taxes", changed, "the tax was derived but never reported to the browser")

    async def test_the_browser_is_sent_the_tax_not_just_the_server_holding_it(self):
        """The step the other tests skip: what the ENDPOINT serializes back.

        `trigger_ui_effects` returning the right value on the server is not the same as
        the browser being told. The ui-effect route serializes the changed fields and the
        form merges THAT — so a tax derived correctly and serialized into nothing leaves
        the quote showing no VAT, which is exactly what a user sees.
        """
        _p, variant, tax = await self._taxed_product()
        order = await get_model("SaleOrder").create(contact=self.customer.id)

        line, changed = await self._line_after_product_pick(order, variant)
        self.assertIn("taxes", changed)

        # Mirror the route: serialize the changed fields off the in-memory line.
        payload = await serialize(line, list(changed))

        self.assertIn("taxes", payload, "the response carries no taxes key at all")
        self.assertTrue(
            payload["taxes"],
            f"the tax serialized to nothing — the browser is told {payload['taxes']!r}, "
            "so the Taxes cell stays empty",
        )

    async def test_the_tax_lands_even_when_the_row_arrives_carrying_an_empty_one(self):
        """What the BROWSER actually posts.

        The form sends the whole row back with the changed field — including the cell the
        user is looking at, `taxes: []`. So the field already exists, and empty, before the
        effect runs. Every other test here builds the line without it, which is why they
        pass while a real quote comes back `"taxes": []` and shows no VAT.
        """
        _p, variant, tax = await self._taxed_product()
        order = await get_model("SaleOrder").create(contact=self.customer.id)

        SaleOrderLine = get_model("SaleOrderLine")
        line = await SaleOrderLine.new(
            {"order": order.id, "product_variant": variant.id, "taxes": []}, False
        )
        line, changed = await line.trigger_ui_effects("product_variant")

        self.assertEqual(
            [t.id for t in (line.taxes or [])], [tax.id],
            "an incoming empty taxes cell survived the effect that should have filled it",
        )
        self.assertIn("taxes", changed, "the tax was never reported as changed")

        payload = await serialize(line, list(changed))
        self.assertTrue(
            payload.get("taxes"),
            f"the browser is sent {payload.get('taxes')!r} — the Taxes cell stays empty",
        )

    async def test_the_tax_lands_when_the_client_sends_a_hydrated_product(self):
        """What the BROWSER actually posts: the whole product_variant as a nested dict.

        The form holds the picked record and sends it back hydrated — and the `product`
        dict inside it carries name, code and price but NOT `sale_taxes`, because the
        picker never fetched them. Every other test here passes a bare id, so the server
        loads the real row and the taxes are there. That is why they pass while a real
        quote comes back `"taxes": []`.

        The relation the effect reads has to come from the DATABASE, not from whatever
        subset of it the client happened to be holding.
        """
        product, variant, tax = await self._taxed_product()
        order = await get_model("SaleOrder").create(contact=self.customer.id)

        SaleOrderLine = get_model("SaleOrderLine")
        line = await SaleOrderLine.new(
            {
                "order": order.id,
                # Shaped like the real payload: id present, product nested, no sale_taxes.
                "product_variant": {
                    "id": variant.id,
                    "name": product.name,
                    "default_code": product.default_code or "",
                    "product": {
                        "id": product.id,
                        "name": product.name,
                        "sale_price": 100.0,
                        "display_name": product.name,
                    },
                },
            },
            False,
        )
        line, changed = await line.trigger_ui_effects("product_variant")

        self.assertEqual(
            [t.id for t in (line.taxes or [])], [tax.id],
            "the product arrived hydrated from the client and its taxes were read as none",
        )

    async def test_a_derived_collection_survives_the_form_row_id(self):
        """The real failure, and the reason every other test here passed.

        A form mints its own handle for a row it has not saved — a NEGATIVE id — and sends
        it back with the effect request. The engine pins an assigned collection on an
        unsaved row so a later fetch cannot re-read it away, but it recognised "unsaved"
        only as `None`/`0`. A negative id fell through: `compute_amounts` fetched `taxes`
        for the children of row -2, got nothing, and emptied what the effect had just set.

        Every other test builds the line without an id, which is exactly the case that was
        already handled — so they all passed while a real quote showed no VAT.
        """
        _p, variant, tax = await self._taxed_product()
        order = await get_model("SaleOrder").create(contact=self.customer.id)

        SaleOrderLine = get_model("SaleOrderLine")
        line = await SaleOrderLine.new(
            {"id": -2, "order": order.id, "product_variant": variant.id, "quantity": 1},
            False,
        )
        line, changed = await line.trigger_ui_effects("product_variant")

        self.assertEqual(
            [t.id for t in (line.taxes or [])], [tax.id],
            "the derived tax was emptied by a fetch against the form's own row id",
        )
        payload = await serialize(line, list(changed))
        self.assertTrue(payload.get("taxes"), "the browser is sent an empty Taxes cell")
