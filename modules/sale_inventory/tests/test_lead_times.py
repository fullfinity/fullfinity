# SPDX-License-Identifier: Apache-2.0
"""Customer lead time driving the Commitment Date on a sale order.

The date is the order's own derivation (`SaleOrder.compute_commitment_date`), so it follows
the lines on every path: the form a salesperson edits, and an order created by an
import/API/portal. Confirmation then settles a date that time has overtaken.

Run with:
    ./fullfinity-server -c config.yaml test --module sale_inventory -k lead_time
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, RecordList
from datetime import date, datetime, timedelta


class LeadTimeTestBase(TestCase):
    async def _variant(self, name, lead_days):
        Product = get_model("Product")
        product = await Product.create(name=name, track_inventory=True)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        await variant.update(customer_lead_time=lead_days)
        return variant

    async def _order(self, variants, commitment_date=None, one_call=False):
        """An order for `variants`. Its lines are added one create at a time, as a client
        adding them to a saved quote does — unless `one_call`, which creates the order WITH
        its lines, the way an API client posting a whole order does."""
        SaleOrder = get_model("SaleOrder")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=await Currency.filter().first())

        contact = await Contact.create(name="Lead Time Customer")
        vals = {"contact": contact.id, "pricelist": pricelist.id}
        if commitment_date is not None:
            vals["commitment_date"] = commitment_date
        if one_call:
            vals["lines"] = [["create", self._line_vals(variant)] for variant in variants]
            return (await SaleOrder.create(**vals))[0]
        order = (await SaleOrder.create(**vals))[0]
        await self._add_lines(order, variants)
        return order

    def _line_vals(self, variant):
        return {
            "display_type": "Product",
            "description": "Lead Time Line",
            "product_variant": variant.id,
            "quantity": 1.0,
            "unit_price": 10.0,
        }

    async def _add_lines(self, order, variants):
        for variant in variants:
            await get_model("SaleOrderLine").create(order=order.id, **self._line_vals(variant))

    async def _reread(self, order):
        return await get_model("SaleOrder").filter(id=order.id).first()


class TestCommitmentDateFromLeadTime(LeadTimeTestBase):
    """The promised date is derived from the products actually on the order."""

    async def test_longest_line_sets_the_date(self):
        """An order ships as one promise, so the slowest product decides it."""
        fast = await self._variant("Lead Fast", 2)
        slow = await self._variant("Lead Slow", 10)

        order = await self._reread(await self._order([fast, slow]))

        self.assertEqual(order.commitment_date, date.today() + timedelta(days=10))

    async def test_no_lead_time_promises_today(self):
        """Products that ship from stock keep the same-day promise."""
        stocked = await self._variant("Lead Stocked", 0)

        order = await self._reread(await self._order([stocked]))

        self.assertEqual(order.commitment_date, date.today())

    async def test_a_later_promise_is_never_walked_back(self):
        """A date already promised further out is a real commitment, not a default."""
        fast = await self._variant("Lead Fast Two", 2)
        promised = date.today() + timedelta(days=30)

        order = await self._reread(await self._order([fast], commitment_date=promised))

        self.assertEqual(order.commitment_date, promised)

    async def test_delivery_buffer_is_added_on_top(self):
        """The company-wide buffer pads every promise without touching products."""
        CompanyConfig = get_model("CompanyConfig")
        variant = await self._variant("Lead Buffered", 5)
        order = await self._order([])

        await CompanyConfig.set_value("sales_delivery_buffer_days", 3, order.company_id)
        await self._add_lines(order, [variant])
        order = await self._reread(order)

        self.assertEqual(order.commitment_date, date.today() + timedelta(days=8))


class TestHeadlessOrderGetsAnHonestDate(LeadTimeTestBase):
    """An order that never saw the form must not confirm promising same-day stock."""

    async def test_an_order_posted_with_its_lines_is_dated_by_them(self):
        """No date given: the order promises what its lines allow, in the same call."""
        variant = await self._variant("Lead Posted", 6)
        order = await self._reread(await self._order([variant], one_call=True))

        self.assertEqual(order.commitment_date, date.today() + timedelta(days=6))

    async def test_confirm_settles_an_untouched_date(self):
        variant = await self._variant("Lead Headless", 14)
        order = await self._order([variant], commitment_date=date.today())

        await order.action_confirm()

        fresh = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(fresh.commitment_date, date.today() + timedelta(days=14))

    async def test_confirm_leaves_a_deliberate_future_date_alone(self):
        """A date set once the lines are in is a decision — it stands until the lines change,
        and confirming does not second-guess a future one."""
        variant = await self._variant("Lead Headless Two", 14)
        agreed = date.today() + timedelta(days=3)
        order = await self._order([variant])
        await order.update(commitment_date=agreed)

        await order.action_confirm()

        fresh = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(fresh.commitment_date, agreed)

    async def test_the_delivery_inherits_the_settled_date(self):
        """The whole point: the warehouse is told when the goods are actually due."""
        Transfer = get_model("Transfer")
        variant = await self._variant("Lead Headless Three", 7)
        order = await self._order([variant], commitment_date=date.today())

        await order.action_confirm()

        transfer = await Transfer.filter(origin=order.name).first()
        self.assertIsNotNone(transfer, "confirming should have created a delivery")
        scheduled = transfer.scheduled_date
        # scheduled_date is a Datetime column fed a date; accept either shape.
        if isinstance(scheduled, datetime):
            scheduled = scheduled.date()
        self.assertEqual(scheduled, date.today() + timedelta(days=7))


class TestTheLeadTimeIsSetOnTheProductAndOverriddenPerVariant(LeadTimeTestBase):
    """The setting belongs to the product; a variant overrides it only when it differs.

    It used to exist ONLY on the variant, with `default=0`. So there was nowhere to state a
    product-wide promise, it had to be repeated on every variant, and — the part that bit —
    an untouched variant was indistinguishable from one deliberately set to zero, so a
    product whose variants nobody opened promised same-day delivery. Blank now means
    inherit, and the resolution lives in one place (`effective_customer_lead_time`) so no
    consumer can restate it differently.
    """

    async def _product_with_variant(self, name, product_lead=None, variant_lead=None):
        vals = {"name": name, "track_inventory": True}
        if product_lead is not None:
            vals["customer_lead_time"] = product_lead
        product = await get_model("Product").create(**vals)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if variant_lead is not None:
            await variant.update(customer_lead_time=variant_lead)
        return product, variant

    async def _effective(self, variant):
        fresh = await get_model("ProductVariant").filter(id=variant.id).bypass_cache().first()
        await RecordList([fresh]).hydrate_calculated_fields(
            only_fields={"effective_customer_lead_time"}
        )
        return fresh.effective_customer_lead_time

    async def test_a_blank_variant_inherits_the_products_lead_time(self):
        _p, variant = await self._product_with_variant("Lead Inherit", product_lead=9)

        self.assertEqual(await self._effective(variant), 9)

    async def test_a_variant_nobody_seeded_inherits_too(self):
        """A variant created on its own — as attribute generation creates them — gets no copy
        of the template's values, so what it stores when nobody answers IS the rule. A number
        there reads 0 unless declared `nullable=True`, and 0 is an override: same-day delivery."""
        product, _variant = await self._product_with_variant("Lead Unseeded", product_lead=9)
        second = (
            await get_model("ProductVariant").create(product=product.id, ctx={"skip_variant_merge": True})
        )[0]

        self.assertIsNone(second.customer_lead_time)
        self.assertEqual(await self._effective(second), 9)

    async def test_a_variant_override_wins_over_the_product(self):
        _p, variant = await self._product_with_variant(
            "Lead Override", product_lead=9, variant_lead=3
        )

        self.assertEqual(await self._effective(variant), 3)

    async def test_a_variant_can_deliberately_promise_zero(self):
        """The distinction the old `default=0` destroyed: an explicit 0 is not 'unset'."""
        _p, variant = await self._product_with_variant(
            "Lead Explicit Zero", product_lead=9, variant_lead=0
        )

        self.assertEqual(await self._effective(variant), 0)

    async def test_the_order_promises_the_products_lead_time_through_a_blank_variant(self):
        """The regression, end to end: nobody opened the variant, and the order still waits."""
        _p, variant = await self._product_with_variant("Lead Order Inherit", product_lead=11)

        order = await self._reread(await self._order([variant]))

        self.assertEqual(order.commitment_date, date.today() + timedelta(days=11))


class TestConfirmedOrderKeepsItsPromise(LeadTimeTestBase):
    """Editing a line on a CONFIRMED order must not silently re-promise the customer.

    The commitment date is frozen once the order is confirmed (`SaleOrder._controlled_edits`),
    so an effect that pushes it out produces a value the save can only reject — the reported
    bug was a quantity edit failing with "'Commitment Date' is locked".
    """

    async def _edit_a_line_like_the_form_does(self, order, commitment_date=None):
        """Drive the same path the client does: rebuild the record from the form's values
        (with an edited line quantity) and fire the `lines` effect. `commitment_date` is a
        date typed on the form before the edit."""
        await order.fetch_related("lines")
        line = order.lines[0]
        vals = {
            "id": order.id,
            "state": order.state,
            "contact": order.contact_id,
            "date": order.date,
            "validity_date": order.validity_date,
            "commitment_date": commitment_date or order.commitment_date,
            "lines": [
                {
                    "id": line.id,
                    "display_type": line.display_type,
                    "product_variant": line.product_variant_id,
                    "quantity": 5.0,
                    "unit_price": line.unit_price,
                }
            ],
        }
        instance = await get_model("SaleOrder").new(vals, False)
        return await instance.trigger_ui_effects("lines")

    async def test_a_line_edit_does_not_move_a_confirmed_orders_commitment_date(self):
        variant = await self._variant("Lead Confirmed", 10)
        agreed = date.today() + timedelta(days=3)
        order = await self._order([variant])
        await order.update(commitment_date=agreed)
        await order.action_confirm()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(order.commitment_date, agreed, "the agreed date survives confirmation")

        instance, changed = await self._edit_a_line_like_the_form_does(order)

        self.assertNotIn(
            "commitment_date",
            changed,
            "a frozen field must never come back from a ui_effect as changed",
        )
        self.assertEqual(instance.commitment_date, agreed)

    async def test_a_quote_still_gets_its_date_pushed_out(self):
        """The form keeps pushing the date where the order is still editable: a date typed
        earlier than the lines allow moves out as a line is edited."""
        variant = await self._variant("Lead Quote", 10)
        order = await self._order([variant], commitment_date=date.today())

        instance, changed = await self._edit_a_line_like_the_form_does(
            order, commitment_date=date.today()
        )

        self.assertIn("commitment_date", changed)
        self.assertEqual(instance.commitment_date, date.today() + timedelta(days=10))
