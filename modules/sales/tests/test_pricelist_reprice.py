# SPDX-License-Identifier: Apache-2.0
"""Changing an order's pricelist has to carry its lines across — currency AND price.

`SaleOrder.currency` is `related_field="pricelist__currency"` and `SaleOrderLine.currency`
follows `order__currency`, so switching pricelist already re-labelled every line's money in
the new currency. Nothing re-fetched the prices, so the same numbers came back asserting a
different amount — and the order total, the taxes and the invoice all inherited it.

The second half is the pricelist itself: a price it DERIVES from the product (the no-rule
fallback, a percentage off the list price, a formula over `list_price`/`cost`) starts life
in the product's currency, so a euro pricelist over a sterling catalogue used to hand back
the sterling figure with a euro sign in front. A Fixed Price rule is authored in the
pricelist's own currency and must stay untouched.

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k "test_pricelist_reprice"
"""

from datetime import date

from fullfinity.engine.base import elevate, get_model, get_user_company
from fullfinity.engine.testing import TestCase


class PricelistRepriceTestBase(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")

        cls.company = await get_user_company(None)
        await cls.company.fetch_related("currency")
        cls.home_currency = cls.company.currency

        # A second, genuinely foreign currency to price in. Non-base currencies ship
        # inactive; enable it the way assigning one as a base currency would.
        with elevate():
            cls.foreign_currency = await (
                Currency.filter(name__neq=cls.home_currency.name).include_archived().first()
            )
            if cls.foreign_currency and not cls.foreign_currency.active:
                await cls.foreign_currency.update(active=True)

            # 1 foreign unit = 0.5 home units, i.e. a home price doubles when quoted in it.
            # `get_rate` reads "1 unit of this currency = N units of the COMPANY's", and the
            # company's own currency is always 1.0.
            await CurrencyRate.create(
                currency=cls.foreign_currency.id,
                company=cls.company.id,
                rate=0.5,
                date=date(2000, 1, 1),
            )

        cls.contact = await Contact.create(name="Reprice Test Customer")

        cls.product = await Product.create(
            name="Reprice Test Product",
            sale_price=100.0,
            currency=cls.home_currency.id,
            track_inventory=False,
        )
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()

        cls.home_list = await Pricelist.create(name="Reprice Home", currency=cls.home_currency.id)
        cls.foreign_list = await Pricelist.create(
            name="Reprice Foreign", currency=cls.foreign_currency.id
        )

    async def _order(self, pricelist, **line_vals):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(contact=self.contact.id, pricelist=pricelist.id)
        vals = {
            "order": order.id,
            "display_type": "Product",
            "description": "Reprice Test Product",
            "product_variant": self.variant.id,
            "quantity": 1.0,
            "unit_price": 100.0,
            "price_unit_original": 100.0,
        }
        vals.update(line_vals)
        line = await SaleOrderLine.create(**vals)
        return order, line[0]

    async def _reload(self, line):
        return await get_model("SaleOrderLine").filter(id=line.id).first()


class PricelistCurrencyConversionTest(PricelistRepriceTestBase):
    """The price a pricelist hands back is denominated in ITS currency."""

    async def test_unruled_foreign_pricelist_converts_the_product_price(self):
        """The reported bug: a euro pricelist over a sterling catalogue.

        With no rule to match, the price is the product's own — which is quoted in the
        product's currency, not the pricelist's. It used to be returned verbatim, so the
        quote showed the home-currency number wearing a foreign sign.
        """
        price = await self.foreign_list.get_product_price(
            self.variant, company_id=self.company.id
        )
        assert price == 200.0, (
            f"100 home units at 1 foreign = 0.5 home is 200 foreign units, got {price} — "
            "an unconverted price is the home figure relabelled"
        )

    async def test_home_pricelist_is_untouched(self):
        """Same currency: nothing to convert, and no rate is consulted."""
        price = await self.home_list.get_product_price(self.variant, company_id=self.company.id)
        assert price == 100.0, f"expected the product's own price, got {price}"

    async def test_discount_rule_takes_its_percentage_off_the_CONVERTED_list_price(self):
        """A rule reads what it says: 10% off a foreign list price, in that currency."""
        PricelistItem = get_model("PricelistItem")
        item = await PricelistItem.create(
            pricelist=self.foreign_list.id,
            applied_on="Variant",
            product_variant=self.variant.id,
            rule_type="Discount",
            discount_pct=10.0,
        )
        try:
            price = await self.foreign_list.get_product_price(
                self.variant, company_id=self.company.id
            )
            assert price == 180.0, (
                f"10% off 200 foreign units is 180, got {price} — converting the RESULT "
                "instead of the input would give 90 home units read as foreign"
            )
        finally:
            await item.delete()

    async def test_a_fixed_price_rule_is_authored_in_the_pricelists_currency(self):
        """The one rule type that must NOT be converted — it is already in that currency."""
        PricelistItem = get_model("PricelistItem")
        item = await PricelistItem.create(
            pricelist=self.foreign_list.id,
            applied_on="Variant",
            product_variant=self.variant.id,
            rule_type="Fixed Price",
            fixed_price=75.0,
        )
        try:
            price = await self.foreign_list.get_product_price(
                self.variant, company_id=self.company.id
            )
            assert price == 75.0, (
                f"a Fixed Price is the price, in the pricelist's own currency; got {price}"
            )
        finally:
            await item.delete()


class RepriceOnPricelistChangeTest(PricelistRepriceTestBase):
    """Switching an order's pricelist re-fetches its lines' prices."""

    async def test_switching_pricelist_reprices_the_lines(self):
        order, line = await self._order(self.home_list)
        assert line.unit_price == 100.0

        await order.update(pricelist=self.foreign_list.id)

        line = await self._reload(line)
        assert line.unit_price == 200.0, (
            f"the line should carry the foreign-list price, got {line.unit_price} — the "
            "old number relabelled is the bug"
        )
        assert line.price_unit_original == 200.0, (
            "the 'before discount' figure has to move with it, or a discount is expressed "
            "against a price in the currency the order just left"
        )
        order = await get_model("SaleOrder").filter(id=order.id).first()
        assert order.currency_id == self.foreign_currency.id

    async def test_a_manual_discount_survives_the_reprice(self):
        """A negotiated concession is not a pricelist output — the new base carries it."""
        order, line = await self._order(self.home_list, discount=25.0)

        await order.update(pricelist=self.foreign_list.id)

        line = await self._reload(line)
        assert line.discount == 25.0, f"the hand-entered discount was lost ({line.discount})"
        assert line.unit_price == 200.0

    async def test_an_option_surcharge_rides_on_the_new_base(self):
        """`option_price_extra` is authored per configurator option, not per pricelist."""
        order, line = await self._order(self.home_list, option_price_extra=15.0, unit_price=115.0)

        await order.update(pricelist=self.foreign_list.id)

        line = await self._reload(line)
        assert line.unit_price == 215.0, (
            f"expected the new base (200) plus the option surcharge (15), got {line.unit_price}"
        )
        assert line.price_unit_original == 200.0, "the surcharge is not part of the list price"

    async def test_sections_and_notes_are_left_alone(self):
        order, line = await self._order(self.home_list)
        SaleOrderLine = get_model("SaleOrderLine")
        note = await SaleOrderLine.create(
            order=order.id,
            display_type="Note",
            description="Delivery within 5 working days",
            quantity=0.0,
            unit_price=0.0,
        )

        await order.update(pricelist=self.foreign_list.id)

        note = await self._reload(note[0])
        assert note.unit_price == 0.0, "a note carries no price to re-fetch"

    async def test_a_shipping_line_keeps_the_carriers_charge(self):
        """A shipping line borrows the delivery product; its price is the carrier's."""
        order, _line = await self._order(self.home_list)
        SaleOrderLine = get_model("SaleOrderLine")
        shipping = await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            is_shipping_line=True,
            description="Next Day — 12:00",
            product_variant=self.variant.id,
            quantity=1.0,
            unit_price=9.5,
        )

        await order.update(pricelist=self.foreign_list.id)

        shipping = await self._reload(shipping[0])
        assert shipping.unit_price == 9.5, (
            f"the carrier's quoted charge was replaced by a list price ({shipping.unit_price})"
        )

    async def test_resaving_the_same_pricelist_does_not_touch_a_hand_set_price(self):
        """The form re-submits `pricelist` on every save; only a real move reprices."""
        order, line = await self._order(self.home_list)
        await line.update(unit_price=42.0)

        await order.update(pricelist=self.home_list.id, terms_conditions="unrelated edit")

        line = await self._reload(line)
        assert line.unit_price == 42.0, (
            f"a salesperson's override was overwritten by an unchanged pricelist ({line.unit_price})"
        )

    async def test_an_invoiced_line_is_left_for_a_credit_note(self):
        """Settled terms are corrected by a credit note, not by a re-price.

        Reached here through an elevated write, which is the only way a pricelist moves on
        a settled order — `_controlled_edits` freezes the field from Confirmed onward and
        the test harness runs elevated. That is exactly the case the guard is for: without
        it the line write would be refused, and it would take the whole save with it.
        """
        order, line = await self._order(self.home_list)
        await order.update(invoice_policy="Ordered Quantities")
        await order.action_confirm()

        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        wizard = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        await wizard.action_create_invoice()
        # qty_invoiced counts POSTED invoice lines — a draft has not invoiced anything.
        await line.fetch_related("invoice_lines", "invoice_lines__financial_document")
        for il in line.invoice_lines or []:
            doc = il.financial_document
            if doc and doc.state == "Draft":
                await doc.post()
        line = await self._reload(line)
        assert (line.qty_invoiced or 0.0) > 0, "the fixture must actually invoice the line"

        await order.update(pricelist=self.foreign_list.id)

        line = await self._reload(line)
        assert line.unit_price == 100.0, (
            f"an invoiced line's price must not move ({line.unit_price})"
        )


class RepriceUiEffectTest(PricelistRepriceTestBase):
    """The form path, built the way `/api/ui-effect` builds it — `SaleOrder.new(vals)` over
    the values the browser submitted, lines included.

    Picking a pricelist moves the currency and reprices the lines the form is holding, and
    everything derived from those prices follows in the same response — the effect assigns
    the prices, and the assignment re-runs what depends on it.
    """

    async def _form(self, pricelist, order, lines):
        """The in-flight record `/api/ui-effect` would build for this order."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        return await SaleOrder.new(
            {
                "id": order.id,
                "contact": self.contact,
                "pricelist": pricelist,
                "date": order.date,
                "lines": [
                    await SaleOrderLine.new(
                        {
                            "id": l.id,
                            "display_type": l.display_type,
                            "description": l.description,
                            "product_variant": self.variant,
                            "quantity": l.quantity,
                            "unit_price": l.unit_price,
                            "price_unit_original": l.price_unit_original,
                            "subtotal": l.subtotal,
                        },
                        init_mode=False,
                    )
                    for l in lines
                ],
            },
            init_mode=False,
        )

    async def test_the_pricelist_effect_reprices_the_in_flight_lines(self):
        order, line = await self._order(self.home_list)
        form = await self._form(self.foreign_list, order, [line])

        form, changed = await form.trigger_ui_effects("pricelist")

        assert "currency" in changed, "the currency follows the pricelist"
        assert form.lines[0].unit_price == 200.0, (
            f"the line should carry the foreign-list price, got {form.lines[0].unit_price}"
        )

    async def test_the_effect_refreshes_the_derived_amounts_without_orphaning_a_line(self):
        """Live in the form: prices, line subtotals and the order totals all move together.

        The parent assertion is not incidental. The response goes back to a form that then
        SAVES these rows, so a line whose `order` came back empty is submitted with its
        parent cleared and the save is refused with "Sales Order is required".
        """
        SaleOrderLine = get_model("SaleOrderLine")
        order, line = await self._order(self.home_list, quantity=10.0)
        extra = [
            (
                await SaleOrderLine.create(
                    order=order.id,
                    display_type="Product",
                    description="Reprice Test Product",
                    product_variant=self.variant.id,
                    quantity=qty,
                    unit_price=100.0,
                    price_unit_original=100.0,
                )
            )[0]
            for qty in (5.0, 2.0)
        ]
        form = await self._form(self.foreign_list, order, [line] + extra)

        form, _changed = await form.trigger_ui_effects("pricelist")

        assert [l.unit_price for l in form.lines] == [200.0, 200.0, 200.0]
        assert [l.subtotal for l in form.lines] == [2000.0, 1000.0, 400.0], (
            f"line subtotals should follow their prices, got {[l.subtotal for l in form.lines]}"
        )
        assert form.subtotal == 3400.0, f"order subtotal, got {form.subtotal}"
        assert form.total == 3400.0, f"order total, got {form.total}"
        for l in form.lines:
            assert l.order is not None and l.order.id == order.id, (
                "the effect left a line without its parent, so the next save would clear it"
            )

    async def test_the_derived_amounts_land_on_the_save(self):
        """The subtotal, total and tax breakdown follow the price through the WRITE too —
        the path every caller without a form takes."""
        SaleOrderLine = get_model("SaleOrderLine")
        order, line = await self._order(self.home_list, quantity=10.0)
        extra = [
            (
                await SaleOrderLine.create(
                    order=order.id,
                    display_type="Product",
                    description="Reprice Test Product",
                    product_variant=self.variant.id,
                    quantity=qty,
                    unit_price=100.0,
                    price_unit_original=100.0,
                )
            )[0]
            for qty in (5.0, 2.0)
        ]

        await order.update(pricelist=self.foreign_list.id)

        reloaded = await get_model("SaleOrder").filter(id=order.id).first()
        await reloaded.fetch_related("lines")
        by_id = {l.id: l for l in reloaded.lines}
        assert [by_id[l.id].unit_price for l in [line] + extra] == [200.0, 200.0, 200.0]
        assert [by_id[l.id].subtotal for l in [line] + extra] == [2000.0, 1000.0, 400.0], (
            "each line subtotal should follow its price"
        )
        assert reloaded.subtotal == 3400.0, (
            f"the order subtotal should follow its lines, got {reloaded.subtotal}"
        )
        assert reloaded.total == 3400.0, (
            f"the order total should follow its lines, got {reloaded.total}"
        )

    async def test_a_save_that_moves_the_date_prices_against_the_NEW_date(self):
        """One save, two changes: the date and the pricelist. The date being saved wins.

        A rule is chosen by the date it is valid on, so a quote re-dated to today must be
        priced by the rules in force today — not by the date the record is being moved off.
        This is what the reprice running AFTER the write buys: read the date before it, and
        every input is the value being replaced.
        """
        PricelistItem = get_model("PricelistItem")
        old_date = date(2020, 1, 1)
        order, line = await self._order(self.home_list)
        await order.update(date=old_date)

        # Valid only from today, so it is invisible to the date the order still carries.
        await PricelistItem.create(
            pricelist=self.foreign_list.id,
            applied_on="Variant",
            product_variant=self.variant.id,
            rule_type="Fixed Price",
            fixed_price=42.0,
            date_start=date.today(),
        )

        await order.update(pricelist=self.foreign_list.id, date=date.today())

        line = await self._reload(line)
        assert line.unit_price == 42.0, (
            f"a rule valid from today should price a quote re-dated to today, got "
            f"{line.unit_price} — that is the answer for {old_date}"
        )

    async def _trade_list(self):
        """A second list in the HOME currency: 20% off."""
        trade_list = await get_model("Pricelist").create(
            name="Reprice Home Trade", currency=self.home_currency.id
        )
        await get_model("PricelistItem").create(
            pricelist=trade_list.id,
            applied_on="Variant",
            product_variant=self.variant.id,
            rule_type="Discount",
            discount_pct=20.0,
        )
        return trade_list[0]

    async def test_a_same_currency_switch_reaches_the_form(self):
        """Two lists in ONE currency: the lines are repriced and REPORTED, with their totals.

        Used to be repriced in memory and never sent. A collection was reported by structure
        alone — rows added, removed or swapped — so a new price on a line the form already
        held went nowhere, the order total moved without it, and the save sent the old price
        back. (A cross-currency switch was carried by accident: syncing the lines' related
        currency put `lines` in the reported set.)
        """
        trade_list = await self._trade_list()
        order, line = await self._order(self.home_list, quantity=2.0)
        form = await self._form(trade_list, order, [line])

        form, changed = await form.trigger_ui_effects("pricelist")

        self.assertIn("lines", changed)
        self.assertEqual(form.lines[0].unit_price, 80.0)
        self.assertEqual(form.lines[0].subtotal, 160.0)
        self.assertEqual(form.total, 160.0)

    async def test_the_response_carries_the_new_line_price(self):
        """What the browser receives from `/api/ui-effect` — not just the record in memory."""
        from fullfinity.engine.api.api import _apply_ui_effect

        trade_list = await self._trade_list()
        order, line = await self._order(self.home_list, quantity=2.0)
        vals = {
            "contact": self.contact.id,
            "pricelist": trade_list.id,
            "date": order.date,
            "lines": [
                {
                    "id": line.id,
                    "display_type": "Product",
                    "description": line.description,
                    "product_variant": self.variant.id,
                    "quantity": 2.0,
                    "unit_price": 100.0,
                    "price_unit_original": 100.0,
                    "subtotal": 200.0,
                }
            ],
        }
        view_fields = [
            "contact", "pricelist", "currency", "date", "subtotal", "total",
            "lines", "lines__unit_price", "lines__subtotal", "lines__quantity",
        ]
        response = await _apply_ui_effect(
            get_model("SaleOrder"), vals, order.id, "pricelist", False, {}, view_fields,
            lambda *_: None,
        )

        self.assertIn("lines", response, "the repriced lines never reached the browser")
        sent = response["lines"][0]
        self.assertEqual((sent["id"], sent["unit_price"], sent["subtotal"]), (line.id, 80.0, 160.0))
        self.assertEqual(response["total"], 160.0)
