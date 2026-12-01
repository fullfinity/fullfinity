# SPDX-License-Identifier: Apache-2.0
"""What a rental line derives holds however it was raised — not only on the form.

A form effect runs only when a person changes a field on a screen. A line raised through the
REST API, an import, an assistant or a bridge never runs one. Rental had a partial copy in
`create` (rate, deposit, taxes — no description, so such a line was refused), and that copy
re-derived a rate or deposit GIVEN as 0, so an item deliberately rented free was charged.
Each value is an editable stored compute now; these drive the API path (create with the
trigger only), the caller's own value standing, a later write of the trigger deriving again,
the form path, and what a page of lines costs.

Run with:
    ./fullfinity-server -c config.yaml test --module rental -k test_derives_on_every_path
"""

import uuid

from fullfinity.engine.base import get_model

from fullfinity.modules.rental.tests.test_rental_lifecycle import RentalTestBase


class RentalLineDerivesFromProductTest(RentalTestBase):

    async def setUp(self):
        await super().setUp()
        self.tag = uuid.uuid4().hex[:6]
        self.tax = (await get_model("Tax").create(name=f"Rental Derive VAT {self.tag}", rate=20.0))[0]
        self.variant = await self._rentable(name=f"Rental Derive {self.tag}", daily=50.0, deposit=120.0)
        await self.variant.fetch_related("product")
        await self.variant.product.update(sale_taxes=[["set", [self.tax.id]]])
        await self.variant.product.fetch_related("uom")
        self.order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id,
            rental_start=self.start, rental_end=self.end,
        ))[0]

    async def _reread(self, line):
        return await self.RentalOrderLine.filter(id=line.id).prefetch_related("taxes").first()

    async def test_an_api_line_carries_what_the_product_decides(self):
        line = (await self.RentalOrderLine.create(
            order=self.order.id, product_variant=self.variant.id,
        ))[0]
        line = await self._reread(line)
        self.assertEqual(line.description, self.variant.display_name)
        self.assertEqual(line.uom_id, self.variant.product.uom.id)
        self.assertEqual(line.unit_price, 150.0, "a 3-day window at 50 a day")
        self.assertEqual(line.deposit_unit, 120.0)
        self.assertEqual([t.id for t in line.taxes], [self.tax.id])

    async def test_what_the_caller_gives_stands_even_zero(self):
        line = (await self.RentalOrderLine.create(
            order=self.order.id, product_variant=self.variant.id,
            description="Loan unit", unit_price=0.0, deposit_unit=0.0, taxes=[["set", []]],
        ))[0]
        line = await self._reread(line)
        self.assertEqual(line.description, "Loan unit")
        self.assertEqual(line.unit_price, 0.0, "rented free on purpose — not a gap to fill")
        self.assertEqual(line.deposit_unit, 0.0)
        self.assertEqual(list(line.taxes or []), [])

        await line.update(quantity=3.0)
        line = await self._reread(line)
        self.assertEqual(line.unit_price, 0.0, "a quantity write is not a product change")

    async def test_changing_the_product_derives_again(self):
        other = await self._rentable(name=f"Rental Derive Other {self.tag}", daily=10.0, deposit=5.0)
        line = (await self.RentalOrderLine.create(
            order=self.order.id, product_variant=other.id, unit_price=99.0,
        ))[0]
        await line.update(product_variant=self.variant.id)
        line = await self._reread(line)
        self.assertEqual(line.unit_price, 150.0)
        self.assertEqual(line.deposit_unit, 120.0)
        self.assertEqual(line.description, self.variant.display_name)

    async def test_the_form_derives_the_same_line(self):
        on_form = await self.RentalOrderLine.new(
            {"order": self.order.id, "product_variant": self.variant.id}, False
        )
        on_form, changed = await on_form.trigger_ui_effects("product_variant")
        self.assertEqual(on_form.unit_price, 150.0)
        self.assertEqual(on_form.deposit_unit, 120.0)
        self.assertEqual(on_form.description, self.variant.display_name)
        for field in ("unit_price", "deposit_unit", "description", "uom", "taxes"):
            self.assertIn(field, changed, f"{field} derived but never reported to the browser")

    async def test_clearing_the_product_on_the_form_clears_what_it_derived(self):
        line = (await self.RentalOrderLine.create(
            order=self.order.id, product_variant=self.variant.id,
        ))[0]
        on_form = await self.RentalOrderLine.new({"id": line.id, "product_variant": None}, False)
        on_form, _changed = await on_form.trigger_ui_effects("product_variant")
        self.assertEqual(on_form.unit_price, 0.0)
        self.assertEqual(on_form.deposit_unit, 0.0)
        self.assertFalse(on_form.description)

    async def test_a_page_of_lines_costs_about_what_one_does(self):
        variants = [
            await self._rentable(name=f"Rental Page {self.tag} {index}", daily=10.0 + index, quantity=500.0)
            for index in range(6)
        ]

        async def raise_order(count):
            commands = [
                ["create", {"product_variant": variants[i % len(variants)].id, "quantity": 1}]
                for i in range(count)
            ]
            async with self.count_queries() as statements:
                await self.RentalOrder.create(
                    contact=self.contact.id, currency=self.currency.id,
                    rental_start=self.start, rental_end=self.end, lines=commands,
                )
                await self.RentalOrder.flush()
            return statements

        one = await raise_order(1)
        thirty = await raise_order(30)
        # A ceiling with headroom (see TestCase.count_queries): a rate, deposit or tax
        # lookup per line coming back blows straight through it.
        self.assertLessEqual(len(thirty) - len(one), 60, "\n".join(thirty))
